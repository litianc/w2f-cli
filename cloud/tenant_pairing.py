"""Pairing and white-listed groups only. All mutations take A's tenant lock first."""
import re
import secrets
import uuid

from cloud.feishu import DeliveryError
from cloud.store import StoreError
from cloud.tenant_access import digest, password_hash, required
from cloud.tenant_keys import Keyring
from cloud.tenant_preflight import ProbeTransport


MIGRATION = """
CREATE TABLE access_pairings(
    id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES access_tenants(id),
    issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp()+interval '5 minutes',
    code_hash bytea, attempts int NOT NULL DEFAULT 0, consumed boolean NOT NULL DEFAULT false,
    UNIQUE(tenant_id,id));
CREATE INDEX pairing_owner ON access_pairings(tenant_id,issued_at);
ALTER TABLE access_devices
    ADD COLUMN pairing_id uuid UNIQUE,
    ADD COLUMN token_hash bytea UNIQUE,
    ADD COLUMN account_ref text,
    ADD COLUMN sources text[] NOT NULL DEFAULT '{}',
    ADD COLUMN expires_at timestamptz,
    ADD FOREIGN KEY(tenant_id,pairing_id) REFERENCES access_pairings(tenant_id,id);
UPDATE access_devices SET enabled=false;
ALTER TABLE access_devices ALTER COLUMN enabled SET DEFAULT false;
CREATE TABLE access_targets(chat_id text PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES access_tenants(id),
    UNIQUE(tenant_id,chat_id));
ALTER TABLE access_bindings
    ADD COLUMN source_ref text,
    ADD COLUMN chat_id text,
    ADD COLUMN expires_at timestamptz,
    ADD FOREIGN KEY(tenant_id,chat_id) REFERENCES access_targets(tenant_id,chat_id);
UPDATE access_bindings SET enabled=false;
CREATE UNIQUE INDEX one_active_binding ON access_bindings(device_id,source_ref) WHERE enabled;
UPDATE access_schema SET version=2;
"""


def expire(db, owner):
    db.execute("""UPDATE access_devices SET enabled=false WHERE tenant_id=%s AND enabled
                  AND expires_at<=clock_timestamp()""", (owner,))
    db.execute("""UPDATE access_bindings b SET enabled=false FROM access_devices d
                  WHERE b.tenant_id=%s AND b.enabled AND b.device_id=d.id AND b.tenant_id=d.tenant_id
                  AND (NOT d.enabled OR b.expires_at<=clock_timestamp())""", (owner,))


def issue(tenant):
    db = tenant.db
    count = db.execute("""SELECT count(*) AS n FROM access_pairings WHERE tenant_id=%s
        AND issued_at>clock_timestamp()-interval '1 minute'""", (tenant.id,)).fetchone()["n"]
    if count >= 5:
        raise StoreError("pairing_rate_limit", 429)
    item, code = uuid.uuid4(), f"{secrets.randbelow(1000000):06d}"
    row = db.execute("""INSERT INTO access_pairings(id,tenant_id,code_hash)
        VALUES(%s,%s,%s) RETURNING id,expires_at""",
        (item, tenant.id, password_hash(code, item.bytes))).fetchone()
    return dict(row, code=code)


def cancel(tenant, item):
    return required(tenant.db.execute("""UPDATE access_pairings SET code_hash=NULL
        WHERE tenant_id=%s AND id=%s AND NOT consumed RETURNING id""", (tenant.id, item)).fetchone())


def redeem(store, token, item, code, account):
    with store.connection() as db:
        row = db.execute("""SELECT t.id FROM access_tenants t JOIN access_pairings p ON p.tenant_id=t.id
            WHERE p.id=%s FOR UPDATE OF t""", (item,)).fetchone()
        if not row:
            raise StoreError("invalid_pairing")
        ticket = db.execute("""SELECT code_hash,attempts FROM access_pairings WHERE id=%s
            AND code_hash IS NOT NULL AND expires_at>clock_timestamp()""", (item,)).fetchone()
        if not ticket:
            raise StoreError("invalid_pairing")
        if ticket["attempts"] >= 5:
            raise StoreError("pairing_rate_limit", 429)
        if secrets.compare_digest(ticket["code_hash"], password_hash(code, item.bytes)):
            if not db.execute("""UPDATE access_pairings SET code_hash=NULL,consumed=true
                WHERE id=%s AND code_hash IS NOT NULL AND expires_at>clock_timestamp() RETURNING id""",
                (item,)).fetchone():
                raise StoreError("invalid_pairing")
            device = db.execute("""INSERT INTO access_devices
                (id,tenant_id,pairing_id,token_hash,account_ref,enabled,expires_at,last_seen_at)
                VALUES(%s,%s,%s,%s,%s,true,clock_timestamp()+interval '30 days',clock_timestamp())
                ON CONFLICT DO NOTHING RETURNING id AS device_id,pairing_id,expires_at""",
                (uuid.uuid4(), row["id"], item, digest(token), account)).fetchone()
            if not device:
                raise StoreError("device_conflict", 409)
            return dict(device, bindings=[])
        db.execute("UPDATE access_pairings SET attempts=attempts+1 WHERE id=%s", (item,))
    # A failed guess must commit its attempt before returning the error.
    raise StoreError("invalid_pairing")


def disable(db, owner, item):
    row = required(db.execute("""UPDATE access_devices SET enabled=false,sources='{}'
        WHERE tenant_id=%s AND id=%s RETURNING id,enabled""", (owner, item)).fetchone())
    db.execute("UPDATE access_bindings SET enabled=false WHERE tenant_id=%s AND device_id=%s", (owner, item))
    return row


def sources(tenant, item):
    return required(tenant.db.execute("""SELECT sources FROM access_devices
        WHERE tenant_id=%s AND id=%s AND enabled""", (tenant.id, item)).fetchone())["sources"]


def transport_for(settings, row):
    app, secret = Keyring(settings).open(row)
    owner = str(row["tenant_id"])

    def credentials(requested, user):
        if requested != app or user != owner:
            raise DeliveryError("wrong_app")
        return dict(user_id=owner, app_secret=secret)

    transport = ProbeTransport(settings.environment, None, settings.feishu_base_url,
                               credentials_provider=credentials)

    return transport, transport.token(app, owner)


def checked_transport(settings, row, chat):
    def read(path, field="data"):
        status, body, _ = transport._request(path, None, token, send=False)
        if (status != 200 or type(body.get("code")) is not int or body["code"] != 0
                or not isinstance(body.get(field), dict)):
            raise DeliveryError("target_unconfirmed", "retry" if status >= 500 else "failed")
        return body[field]

    transport, token = transport_for(settings, row)
    bot = read("/open-apis/bot/v3/info", "bot")
    if (type(bot.get("activate_status")) is not int or bot["activate_status"] != 2
            or not re.fullmatch(r"ou_[A-Za-z0-9_-]{1,128}", bot.get("open_id", ""))):
        return None
    path = "/open-apis/im/v1/chats/" + chat
    info = read(path)
    # Some chat detail responses identify the target solely via the request path.
    valid = (info.get("chat_id", chat) == chat and info.get("chat_status") == "normal"
            and info.get("external") is False and info.get("chat_mode") == "group"
            and read(path + "/members/is_in_chat").get("is_in_chat") is True)
    return (transport, token) if valid else None


def verify_target(settings, row, chat):
    try:
        return bool(checked_transport(settings, row, chat))
    except (DeliveryError, ValueError, TypeError, RecursionError):
        return False


def binding_deadline(tenant, device):
    """Shared by creation and explicit tenant operations only, never by relay traffic."""
    return required(tenant.db.execute("""SELECT least(expires_at,
            clock_timestamp()+make_interval(mins=>%s)) AS deadline
        FROM access_devices WHERE tenant_id=%s AND id=%s AND enabled AND expires_at>clock_timestamp()""",
        (tenant.settings.binding_minutes, tenant.id, device)).fetchone())["deadline"]


def bind(tenant, device, source, application, revision, chat):
    db = tenant.db
    if source not in sources(tenant, device):
        raise StoreError("source_not_allowed", 409)
    app = tenant._app(application)
    if not app["enabled"] or app["revision"] != revision:
        raise StoreError("application_unavailable", 409)
    if not verify_target(tenant.settings, app, chat):
        raise StoreError("target_unconfirmed", 409)
    db.execute("INSERT INTO access_targets(chat_id,tenant_id) VALUES(%s,%s) ON CONFLICT DO NOTHING",
               (chat, tenant.id))
    if not db.execute("SELECT 1 FROM access_targets WHERE chat_id=%s AND tenant_id=%s",
                      (chat, tenant.id)).fetchone():
        raise StoreError("target_unconfirmed", 409)
    # One immutable server-issued identity per authorization. No in-place retarget.
    result = db.execute("""INSERT INTO access_bindings
        (id,tenant_id,device_id,source_ref,application_id,chat_id,enabled,expires_at)
        SELECT %s,tenant_id,id,%s,%s,%s,true,%s
        FROM access_devices WHERE tenant_id=%s AND id=%s AND enabled AND expires_at>clock_timestamp()
        ON CONFLICT DO NOTHING RETURNING id""",
        (uuid.uuid4(), source, application, chat, binding_deadline(tenant, device), tenant.id, device)).fetchone()
    if not result:
        raise StoreError("binding_conflict", 409)
    return tenant.resources("bindings", result["id"])


def unbind(tenant, item):
    # Close the lease on permanent revocation. A temporary pause that
    # changes only enabled must not authorize destruction of pending media.
    return required(tenant.db.execute("""UPDATE access_bindings
        SET enabled=false,expires_at=least(expires_at,clock_timestamp())
        WHERE tenant_id=%s AND id=%s RETURNING id,enabled""", (tenant.id, item)).fetchone())


def snapshot(db, settings, owner, device, selection):
    item = device["id"]
    if selection is not None:
        db.execute("UPDATE access_devices SET sources=%s WHERE tenant_id=%s AND id=%s",
                   (selection, owner, item))
        db.execute("""UPDATE access_bindings SET enabled=false,expires_at=least(expires_at,clock_timestamp())
            WHERE tenant_id=%s AND device_id=%s
            AND NOT (source_ref=ANY(%s))""", (owner, item, selection))
    active = db.execute("""SELECT a.*,b.id AS binding_id,b.chat_id FROM access_bindings b
        JOIN access_apps a ON a.id=b.application_id AND a.tenant_id=b.tenant_id
        WHERE b.tenant_id=%s AND b.device_id=%s AND b.enabled AND NOT b.paused""", (owner, item)).fetchall()
    unavailable = set()
    for row in active:
        try:
            valid = row["enabled"] and checked_transport(settings, row, row["chat_id"])
        except DeliveryError as exc:
            if exc.outcome != "failed":
                # Do not roll back a deselection because another target is
                # offline. Omit that target without ending its authorization.
                unavailable.add(row["binding_id"])
                continue
            valid = False
        if not valid:
            db.execute("""UPDATE access_bindings SET enabled=false,expires_at=least(expires_at,clock_timestamp())
                WHERE tenant_id=%s AND id=%s""", (owner, row["binding_id"]))
    expire(db, owner)
    if not db.execute("SELECT 1 FROM access_devices WHERE id=%s AND tenant_id=%s AND enabled",
                      (item, owner)).fetchone():
        return None
    bindings = db.execute("""SELECT id AS binding_id,id AS stream_id,source_ref,expires_at
        FROM access_bindings WHERE tenant_id=%s AND device_id=%s AND enabled AND NOT paused
        AND expires_at>clock_timestamp() ORDER BY id""", (owner, item)).fetchall()
    return dict(device_id=item, pairing_id=device["pairing_id"], expires_at=device["expires_at"],
                bindings=[row for row in bindings if row["binding_id"] not in unavailable])


def sync(store, token, account, selection=None):
    token_hash = digest(token)
    with store.connection() as db:
        owner = db.execute("""SELECT t.id FROM access_tenants t JOIN access_devices d ON d.tenant_id=t.id
            WHERE d.token_hash=%s FOR UPDATE OF t""", (token_hash,)).fetchone()
        if not owner:
            raise StoreError("device_unauthorized", 401)
        owner = owner["id"]
        expire(db, owner)
        device = db.execute("""SELECT * FROM access_devices WHERE tenant_id=%s AND token_hash=%s
            AND enabled AND expires_at>clock_timestamp()""", (owner, token_hash)).fetchone()
        if device:
            if account is None:
                return disable(db, owner, device["id"])
            if device["account_ref"] != account:
                disable(db, owner, device["id"])
            else:
                heartbeat(db, device["id"])
                result = snapshot(db, store.settings, owner, device, selection)
                if result:
                    return result
    # Commit expiry or account-switch revocation even on the rejection path.
    raise StoreError("device_unauthorized", 401)


def heartbeat(db, device):
    # Avoid waiting for a slow send holding a shared lock on the device.
    db.execute("""UPDATE access_devices SET last_seen_at=clock_timestamp() WHERE id IN
        (SELECT id FROM access_devices WHERE id=%s AND enabled
         AND (last_seen_at IS NULL OR last_seen_at<clock_timestamp()-interval '30 seconds')
         FOR UPDATE SKIP LOCKED)""", (device,))


def relay_snapshot(store, token, account):
    # Local authorization and a bounded heartbeat. No tenant write lock or network
    # probe here. The relay separately checks each target before read and send.
    with store.connection() as db:
        rows = db.execute("""SELECT d.id AS device_id, d.pairing_id, d.expires_at, d.account_ref,
            b.id AS binding_id, b.source_ref, b.expires_at AS deadline
            FROM access_devices d LEFT JOIN access_bindings b
            ON b.tenant_id=d.tenant_id AND b.device_id=d.id AND b.enabled AND NOT b.paused
            AND b.expires_at>clock_timestamp() AND b.source_ref=ANY(d.sources)
            WHERE d.token_hash=%s AND d.enabled AND d.expires_at>clock_timestamp() ORDER BY b.id""",
            (digest(token),)).fetchall()
        if rows and rows[0]["account_ref"] == account:
            heartbeat(db, rows[0]["device_id"])
    if not rows:
        raise StoreError("device_unauthorized", 401)
    device = rows[0]
    if device["account_ref"] != account:
        return sync(store, token, account)  # Commit account-switch revocation.
    bindings = [dict(binding_id=r["binding_id"], stream_id=r["binding_id"], source_ref=r["source_ref"],
                     expires_at=r["deadline"]) for r in rows if r["binding_id"]]
    return dict(device_id=device["device_id"], pairing_id=device["pairing_id"],
                expires_at=device["expires_at"], bindings=bindings)


def retired(store, token, account, bindings):
    """Only publish positive, device-scoped evidence of permanent retirement."""
    with store.connection() as db:
        device = db.execute("""SELECT id,tenant_id,pairing_id,account_ref FROM access_devices
            WHERE token_hash=%s AND enabled AND expires_at>clock_timestamp()""", (digest(token),)).fetchone()
        if not device:
            raise StoreError("device_unauthorized", 401)
        if device["account_ref"] != account:
            raise StoreError("binding_unauthorized", 403)
        rows = db.execute("""SELECT b.id FROM access_bindings b JOIN access_devices d
              ON (d.tenant_id,d.id)=(b.tenant_id,b.device_id)
            WHERE b.tenant_id=%s AND b.device_id=%s AND b.id=ANY(%s::uuid[])
              AND (b.expires_at<=clock_timestamp() OR NOT (b.source_ref=ANY(d.sources))
                OR EXISTS (SELECT 1 FROM access_bindings newer
                    WHERE (newer.tenant_id,newer.device_id,newer.source_ref)=(b.tenant_id,b.device_id,b.source_ref)
                      AND newer.id<>b.id AND newer.enabled AND newer.expires_at>clock_timestamp()))""",
            (device["tenant_id"], device["id"], bindings)).fetchall()
        return dict(device_id=device["id"], pairing_id=device["pairing_id"], retired=[r["id"] for r in rows])
