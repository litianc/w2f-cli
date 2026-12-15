"""One original per authorized placeholder. Never spool, archive or share a blob."""
import asyncio
import hmac
import json
import uuid

import anyio
from fastapi.responses import JSONResponse

from cloud import tenant_pairing, tenant_relay, tenant_schedule as schedule
from cloud.feishu import DeliveryError
from cloud.store import StoreError
from cloud.tenant_keys import Keyring
from cloud.tenant_preflight import Throttled
from w2f_protocol.relay_media import TTL, LIMIT, META, image_type, mac

MIGRATION = """
CREATE TABLE access_relay_media(
    tenant_id uuid NOT NULL, binding_id uuid NOT NULL, event text NOT NULL,
    media_slot text NOT NULL DEFAULT 'original' CHECK(media_slot='original'),
    media_kind text NOT NULL CHECK(media_kind IN ('file','image')),
    target_hash text NOT NULL, expires bigint NOT NULL, digest text,
    state text NOT NULL DEFAULT 'waiting' CHECK(state IN
        ('waiting','retryable','unknown','delivered','terminal_rejected','expired')),
    message_id text, error_code text, retry_at timestamptz, resource_cipher text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(tenant_id,binding_id,event,media_slot),
    FOREIGN KEY(tenant_id,binding_id) REFERENCES access_bindings(tenant_id,id) ON DELETE CASCADE,
    CHECK ((state='delivered')=(message_id IS NOT NULL)),
    CHECK (state='retryable' OR resource_cipher IS NULL));
CREATE INDEX relay_media_retention ON access_relay_media(created_at);
UPDATE access_schema SET version=5;
"""


def register(db, app, item):
    # Same transaction as receiving the ordered, fixed-label placeholder.
    if item["media_expires"] > app["now"] + TTL:
        raise StoreError("invalid_deadline", 422)
    scope = schedule.Scope.of(app, item)
    db.execute("""INSERT INTO access_relay_media(tenant_id,binding_id,event,media_kind,target_hash,expires)
        VALUES (%s,%s,%s,%s,%s,%s)""",
        (scope.tenant, scope.binding, item["event"], item["media_kind"], scope.chat, item["media_expires"]))


def cleanup(db):
    db.execute("""UPDATE access_relay_media SET state='expired',resource_cipher=NULL,retry_at=NULL
        WHERE state IN ('waiting','retryable') AND expires<=extract(epoch FROM clock_timestamp())""")
    db.execute("DELETE FROM access_relay_media WHERE created_at<=clock_timestamp()-interval '24 hours'")


def purge(tenant, *, application=None):
    """Call in the authenticated tenant teardown transaction before deleting bindings."""
    if application is not None:
        return tenant.db.execute("""DELETE FROM access_relay_media m USING access_bindings b
            WHERE (m.tenant_id,m.binding_id)=(b.tenant_id,b.id)
              AND b.tenant_id=%s AND b.application_id=%s""", (tenant.id, application)).rowcount
    return tenant.db.execute("DELETE FROM access_relay_media WHERE tenant_id=%s", (tenant.id,)).rowcount


def summary(tenant):
    # Never project arbitrary stored strings, even from an older deployment.
    codes = ["media_oversize", "media_corrupt", "target_unavailable", "authorization_changed",
             "media_retry", "media_rejected", "media_unknown"]
    return tenant.db.execute("""WITH recent AS (
        SELECT binding_id, CASE WHEN error_code=ANY(%s) THEN error_code END AS error_code,
            CASE WHEN state IN ('waiting','retryable') AND expires<=extract(epoch FROM clock_timestamp())
                THEN 'expired' ELSE state END AS state
        FROM access_relay_media WHERE tenant_id=%s AND created_at>clock_timestamp()-interval '24 hours')
        SELECT binding_id,
        count(*) FILTER (WHERE state='delivered') AS delivered,
        count(*) FILTER (WHERE state IN ('waiting','retryable')) AS pending,
        count(*) FILTER (WHERE state='unknown') AS unknown,
        count(*) FILTER (WHERE state IN ('terminal_rejected','expired')) AS failed,
        max(error_code) AS error_code,
        coalesce(array_agg(DISTINCT error_code ORDER BY error_code)
            FILTER (WHERE error_code IS NOT NULL), '{}'::text[]) AS error_codes
        FROM recent GROUP BY binding_id ORDER BY binding_id""", (codes, tenant.id)).fetchall()


def receipt(item, state, message_id=None, delay=0, error=None):
    return dict(item, state=state, message_id=message_id, retry_after=min(TTL, delay), error_code=error)


def key(scope, item):
    return scope.tenant, scope.binding, item["event"], item["media_slot"]


WHERE = " WHERE tenant_id=%s AND binding_id=%s AND event=%s AND media_slot=%s"


def inspect(db, scope, item, *, lock=False):
    row = db.execute("""SELECT *, expires<=extract(epoch FROM clock_timestamp()) AS expired,
        ceil(extract(epoch FROM retry_at-clock_timestamp()))::bigint AS delay
        FROM access_relay_media""" + WHERE + (" FOR UPDATE" if lock else ""), key(scope, item)).fetchone()
    if not row or row["target_hash"] != scope.chat:
        raise StoreError("media_unavailable", 403)
    if (row["media_kind"] != item["media_kind"] or row["expires"] != item["expires"]
            or row["digest"] and row["digest"] != item["digest"]):
        raise StoreError("media_conflict", 409)
    state = row["state"]
    if state == "delivered":
        return row, receipt(item, "already_delivered", row["message_id"])
    if state in ("unknown", "terminal_rejected"):
        return row, receipt(item, state, error=row["error_code"])
    if row["expired"] or state == "expired":
        return row, receipt(item, "expired")
    # A malicious or out-of-order original must never overtake its anchor.
    if db.execute("""SELECT 1 FROM access_relay WHERE tenant_id=%s AND binding_id=%s
            AND event=%s AND part=0 AND state<>'delivered'""", key(scope, item)[:3]).fetchone():
        raise StoreError("relay_order", 409)
    delay = max(row["delay"] or 0, schedule.remaining(db, scope))
    return row, receipt(item, "retryable", delay=delay) if delay else None


def status(store, token, item, submit=False):
    reason = item.pop("reason", None)
    with store.connection() as db:
        app = tenant_relay.authorization(db, token, item, sending=bool(reason))
        scope = schedule.Scope.of(app, item)
        _, observed = inspect(db, scope, item, lock=bool(reason))
        if observed:
            return observed
        if reason:
            db.execute("""UPDATE access_relay_media SET state='terminal_rejected',error_code=%s,
                resource_cipher=NULL,retry_at=NULL""" + WHERE, (reason, *key(scope, item)))
            return receipt(item, "terminal_rejected", error=reason)
        return scope if submit else receipt(item, "retryable")


def envelope(db, scope, item, parent, app):
    payload = dict(receive_id=app["chat_id"], msg_type=item["media_kind"],
                   uuid=str(uuid.uuid5(uuid.UUID(scope.binding), item["event"] + ":original")))
    # An alias identifies a *different* source event for text quotes. Here
    # we know the exact source event. Never look up the supplied ID globally.
    if parent and db.execute("""SELECT 1 FROM access_relay WHERE tenant_id=%s AND binding_id=%s
            AND event=%s AND part=0 AND total=1 AND state='delivered' AND message_id=%s""",
            (scope.tenant, scope.binding, item["event"], parent)).fetchone():
        payload["reply_to_message_id"] = parent
    return payload


def fence(db, token, item, scope):
    # Teardown takes the tenant row exclusively. Never start a write with
    # a previously probed credential after a revoke/rotation or teardown.
    if not db.execute("SELECT id FROM access_tenants WHERE id=%s FOR SHARE NOWAIT", (scope.tenant,)).fetchone():
        raise StoreError("device_unauthorized", 401)
    app = tenant_relay.authorization(db, token, item, sending=True)
    if schedule.Scope.of(app, item) != scope:
        raise StoreError("binding_unauthorized", 403)
    return app


def execute(store, scope, token, item, parent, data):
    with store.connection() as db:
        if not schedule.permits(db, scope):
            return receipt(item, "retryable", delay=1)
        app = tenant_relay.authorization(db, token, item)
        _, observed = inspect(db, scope, item)
        if observed:
            return observed
        if not schedule.charge(db, scope):
            return receipt(item, "retryable", delay=1)
        db.commit()
        try:
            verified = tenant_pairing.checked_transport(store.settings, app, app["chat_id"])
        except Throttled as exc:
            fence(db, token, item, scope)
            schedule.pause(db, scope, exc.scope, exc.retry_after)
            return receipt(item, "retryable", delay=exc.retry_after)
        except DeliveryError as exc:
            if exc.outcome == "retry":
                return receipt(item, "retryable", delay=exc.retry_after)
            verified = None
        fresh = fence(db, token, item, scope)
        row, observed = inspect(db, scope, item, lock=True)
        if observed:
            return observed
        if fresh["revision"] != app["revision"]:
            return receipt(item, "retryable", delay=1)
        if not verified:
            db.execute("""UPDATE access_relay_media SET state='terminal_rejected',error_code='target_unavailable',
                resource_cipher=NULL,retry_at=NULL""" + WHERE, key(scope, item))
            return receipt(item, "terminal_rejected", error="target_unavailable")
        db.execute("""UPDATE access_relay_media SET state='unknown',digest=%s,resource_cipher=NULL,
            retry_at=NULL,error_code=NULL""" + WHERE, (item["digest"], *key(scope, item)))
        db.commit()  # includes upload: losing either response must stop automatic replay
        transport, access = verified
        resource = None
        delay = 0
        error = message = cipher = None
        # On an explicit send throttle retain only an encrypted, slot-bound
        # resource handle until retry, never a file, path, name or token.
        context = dict(tenant_id=scope.tenant, id="media/" + scope.binding + "/" + item["event"],
                       app_hash=bytes.fromhex(item["digest"]))
        try:
            fresh = fence(db, token, item, scope)
            if item["expires"] <= fresh["now"] or fresh["revision"] != app["revision"]:
                raise StoreError("media_unavailable", 403)
            if row["resource_cipher"]:
                resource = Keyring(store.settings).open(dict(context, secret_cipher=row["resource_cipher"]))
            else:
                if item["media_kind"] == "image":
                    mime, suffix = image_type(data)
                    resource = transport.upload_image(access, data, "image" + suffix, mime)
                else:
                    resource = transport.upload_file(access, data, "attachment.bin")
                db.commit()  # release upload locks; a waiting revoke now wins
                fresh = fence(db, token, item, scope)
            if item["expires"] <= fresh["now"]:
                state = "expired"
            elif fresh["revision"] != app["revision"]:
                state, error = "terminal_rejected", "authorization_changed"
            else:
                payload = envelope(db, scope, item, parent, fresh)
                payload["content"] = json.dumps({item["media_kind"] + "_key": resource})
                message = transport.send(payload, access)
                state = "delivered"
        except Throttled as exc:
            state, delay, error = "retryable", exc.retry_after, "media_retry"
            schedule.pause(db, scope, exc.scope, delay)
            if resource:
                cipher = Keyring(store.settings).seal(context, resource)
        except DeliveryError as exc:
            state = "terminal_rejected" if exc.outcome == "failed" else "unknown"
            error = "media_rejected" if state == "terminal_rejected" else "media_unknown"
        db.execute("""UPDATE access_relay_media SET state=%s,message_id=%s,resource_cipher=%s,
            retry_at=clock_timestamp()+%s*interval '1 second',error_code=%s""" + WHERE,
            (state, message, cipher, delay or None, error, *key(scope, item)))
        return receipt(item, state, message, delay, error)


def rejected(reason, code):
    return JSONResponse(dict(state="terminal_rejected", error_code=reason), status_code=code)


async def consume(request, data, token, item):
    limit = LIMIT[item["media_kind"]]
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdigit() or len(length) > 10:
            raise StoreError("invalid_size", 422)
        if int(length) > limit:
            return rejected("media_oversize", 413)
    digest = mac(token, item)
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            return rejected("media_oversize", 413)
        digest.update(chunk)
        data.extend(chunk)
    if length is not None and len(data) != int(length):
        raise StoreError("invalid_size", 422)
    if not data or item["media_kind"] == "image" and not image_type(data):
        return rejected("media_corrupt", 422)
    if not hmac.compare_digest(digest.hexdigest(), item["digest"]):
        raise StoreError("media_digest", 422)


async def process(store, admission, token, request, model):
    raw = request.headers.get(META, "")
    try:
        if len(raw) > 2048:
            raise ValueError()
        item = model.model_validate_json(raw).model_dump(mode="json")
    except ValueError:
        raise StoreError("invalid_media", 422) from None
    parent = item.pop("parent_message_id")
    result = await admission.read(status, store, token, item, True)
    if not isinstance(result, schedule.Scope):
        return result
    # Bound concurrent buffers by D's admission limits *before* reading bytes.
    async with admission.slot(result) as admitted:
        if not admitted:
            return receipt(item, "retryable", delay=1)
        data = bytearray()
        try:
            async with asyncio.timeout(30):
                failure = await consume(request, data, token, dict(item, parent_message_id=parent))
            if failure is not None:
                return failure
            return await anyio.to_thread.run_sync(execute, store, result, token, item, parent, data)
        finally:
            data.clear()
