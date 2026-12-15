"""Synchronous tenant relay. Only identifiers, fingerprints and outcomes cross the DB boundary."""
import json
import uuid

from cloud import tenant_pairing as pairing
from cloud.feishu import DeliveryError
from cloud.store import StoreError
from cloud.tenant_access import digest
from w2f_protocol.relay import fingerprint, PART_BYTES, LIFETIME


MIGRATION = """
ALTER TABLE access_bindings ADD UNIQUE(tenant_id,id);
CREATE TABLE access_relay(
    tenant_id uuid NOT NULL, binding_id uuid NOT NULL,
    event text NOT NULL, part integer NOT NULL, total integer NOT NULL,
    alias text, digest text NOT NULL, expires bigint NOT NULL,
    state text NOT NULL CHECK(state IN ('received','unknown','retry','failed','expired','delivered')),
    message_id text, retry_at timestamptz, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(tenant_id,binding_id,event,part),
    FOREIGN KEY(tenant_id,binding_id) REFERENCES access_bindings(tenant_id,id),
    CHECK ((state='delivered')=(message_id IS NOT NULL)));
CREATE INDEX relay_retention ON access_relay(created_at);
CREATE UNIQUE INDEX relay_parent ON access_relay(tenant_id,binding_id,alias) WHERE part=0;
UPDATE access_schema SET version=3;
"""


def cleanup(store):
    with store.connection() as db:
        db.execute("""UPDATE access_relay SET alias=NULL WHERE alias IS NOT NULL
            AND created_at<=clock_timestamp()-interval '10 minutes'""")
        db.execute("""DELETE FROM access_relay
            WHERE created_at<=clock_timestamp()-interval '24 hours'""")


def authorization(db, token, item):
    # Same tenant lock as B, recheck all mutable conditions after lock acquisition.
    hashed = digest(token)
    owner = db.execute("""SELECT t.id FROM access_tenants t JOIN access_devices d ON d.tenant_id=t.id
        WHERE d.token_hash=%s FOR UPDATE OF t""", (hashed,)).fetchone()
    if not owner:
        raise StoreError("device_unauthorized", 401)
    row = db.execute("""SELECT a.*,b.chat_id,extract(epoch FROM clock_timestamp()) AS now
        FROM access_devices d JOIN access_bindings b ON b.tenant_id=d.tenant_id AND b.device_id=d.id
        JOIN access_apps a ON a.tenant_id=b.tenant_id AND a.id=b.application_id
        WHERE d.tenant_id=%s AND d.token_hash=%s AND d.account_ref=%s AND d.enabled AND a.enabled
        AND d.expires_at>clock_timestamp() AND b.enabled AND b.expires_at>clock_timestamp()
        AND b.id=%s AND b.source_ref=%s AND b.source_ref=ANY(d.sources)""",
        (owner["id"], hashed, item["account_ref"], item["binding_id"], item["source_ref"])).fetchone()
    if not row:
        raise StoreError("binding_unauthorized", 403)
    if item["expires"] > row["now"] + LIFETIME + 30:
        raise StoreError("invalid_deadline", 422)
    return row


def receipt(item, state, message_id=None, retryable=False):
    return dict(item, state=state, message_id=message_id, retryable=retryable)


def inspect(db, app, item, key):
    row = db.execute("""SELECT digest,total,expires,state,message_id,retry_at<=clock_timestamp() AS due
        FROM access_relay WHERE tenant_id=%s AND binding_id=%s AND event=%s AND part=%s""", key).fetchone()
    if row:
        if any(row[k] != item[k] for k in ("digest", "total", "expires")):
            raise StoreError("relay_conflict", 409)
        if row["state"] in ("delivered", "failed", "unknown", "expired"):
            return receipt(item, row["state"], row["message_id"])
    if item["expires"] <= app["now"]:
        return receipt(item, "expired")
    if row:
        return receipt(item, row["state"], retryable=row["state"] == "received" or bool(row["due"]))
    if item["part"]:
        prior = db.execute("""SELECT total,expires,alias,state FROM access_relay
            WHERE tenant_id=%s AND binding_id=%s AND event=%s AND part=%s""",
            (*key[:3], item["part"]-1)).fetchone()
        if not prior or prior["state"] != "delivered" or any(
                prior[k] != item[k] for k in ("total", "expires", "alias")):
            raise StoreError("relay_order", 409)
    return receipt(item, "absent", retryable=True)


def deliver(db, settings, app, item, key, text):
    # Never trust a Feishu target, reply ID or app identity supplied by a device.
    if not pairing.verify_target(settings, app, app["chat_id"]):
        db.execute("UPDATE access_bindings SET enabled=false WHERE tenant_id=%s AND id=%s", key[:2])
        return "failed", None, None
    payload = dict(receive_id=app["chat_id"], msg_type="text",
                   content=json.dumps(dict(text=text), ensure_ascii=False),
                   uuid=str(uuid.uuid5(uuid.UUID(item["binding_id"]), f"{item['event']}:{item['part']}")))
    if item["parent"] and not item["part"]:
        parent = db.execute("""SELECT r.message_id FROM access_relay r JOIN access_relay last
            USING (tenant_id,binding_id,event) WHERE r.tenant_id=%s AND r.binding_id=%s
            AND (r.event=%s OR r.alias=%s) AND r.part=0 AND last.part=r.total-1
            AND last.state='delivered' AND r.created_at>clock_timestamp()-interval '10 minutes'""",
            (*key[:2], item["parent"], item["parent"])).fetchone()
        if parent:
            payload["reply_to_message_id"] = parent["message_id"]
    try:
        transport, token = pairing.transport_for(settings, app)
        # Revocation takes this same lock. Recheck the clock after external probes.
        if not db.execute("""SELECT 1 FROM access_bindings b JOIN access_devices d ON b.device_id=d.id
            WHERE b.tenant_id=%s AND b.id=%s AND least(d.expires_at,b.expires_at)>clock_timestamp()
            AND extract(epoch FROM clock_timestamp())<%s""", (*key[:2], item["expires"])).fetchone():
            return "expired", None, None
        return "delivered", transport.send(payload, token), None
    except DeliveryError as error:
        if error.code == "rate_limited":
            return "retry", None, error.retry_after
        return ("failed" if error.outcome == "failed" else "unknown"), None, None


def process(store, token, item):
    text = item.pop("text", None)
    if item["part"] >= item["total"] or (text is not None and (
            len(text.encode()) > PART_BYTES or fingerprint(
                token, {k: v for k, v in item.items() if k != "digest"}, text) != item["digest"])):
        raise StoreError("invalid_fragment", 422)
    with store.connection() as db:
        app = authorization(db, token, item)
        key = (app["tenant_id"], item["binding_id"], item["event"], item["part"])
        observed = inspect(db, app, item, key)
        if text is None or not observed["retryable"]:
            return observed
        if observed["state"] == "absent":
            db.execute("""INSERT INTO access_relay(tenant_id,binding_id,event,part,total,alias,digest,expires,state)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'received')""",
                (*key, item["total"], item["alias"], item["digest"], item["expires"]))
    # A crash before this commit leaves a safe received intent. Afterwards even
    # a lost database connection during send must never authorize another send.
    with store.connection() as db:
        app = authorization(db, token, item)
        observed = inspect(db, app, item, key)
        if not observed["retryable"]:
            return observed
        db.execute("""UPDATE access_relay SET state='unknown',retry_at=NULL
            WHERE tenant_id=%s AND binding_id=%s AND event=%s AND part=%s""", key)
    with store.connection() as db:
        app = authorization(db, token, item)
        state, message, delay = deliver(db, store.settings, app, item, key, text)
        db.execute("""UPDATE access_relay SET state=%s,message_id=%s,retry_at=clock_timestamp()+%s*interval '1 second'
            WHERE tenant_id=%s AND binding_id=%s AND event=%s AND part=%s""", (state, message, delay, *key))
        return receipt(item, state, message)
