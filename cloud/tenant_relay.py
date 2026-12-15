"""Bounded tenant relay. Only identifiers, fingerprints and outcomes cross the DB boundary."""
import json
import uuid

import anyio

from cloud import tenant_pairing as pairing, tenant_schedule as schedule
from cloud.tenant_preflight import Throttled
from cloud.feishu import DeliveryError
from cloud.store import StoreError
from cloud.tenant_access import digest
from w2f_protocol.relay import fingerprint, PART_BYTES, LIFETIME
from w2f_protocol.relay_media import LABEL, TTL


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
    from cloud import tenant_media
    with store.connection() as db:
        tenant_media.cleanup(db)
        db.execute("DELETE FROM access_budgets WHERE refilled_at<=clock_timestamp()")
        db.execute("DELETE FROM access_cooldowns WHERE resume_at<=clock_timestamp()")
        db.execute("""UPDATE access_relay SET state='expired',retry_at=NULL
            WHERE state IN ('received','retry') AND expires<=extract(epoch FROM clock_timestamp())""")
        db.execute("""UPDATE access_relay SET alias=NULL WHERE alias IS NOT NULL
            AND created_at<=clock_timestamp()-interval '10 minutes'""")
        db.execute("""DELETE FROM access_relay
            WHERE created_at<=clock_timestamp()-interval '24 hours'""")


def authorization(db, token, item, *, sending=False):
    # Shared resource locks at the actual write fence conflict with revocation
    # but allow unrelated sends on the same device/application.
    hashed = digest(token)
    owner = db.execute("""SELECT t.id FROM access_tenants t JOIN access_devices d ON d.tenant_id=t.id
        WHERE d.token_hash=%s""", (hashed,)).fetchone()
    if not owner:
        raise StoreError("device_unauthorized", 401)
    row = db.execute("""SELECT a.*,b.chat_id,extract(epoch FROM clock_timestamp()) AS now
        FROM access_devices d JOIN access_bindings b ON b.tenant_id=d.tenant_id AND b.device_id=d.id
        JOIN access_apps a ON a.tenant_id=b.tenant_id AND a.id=b.application_id
        WHERE d.tenant_id=%s AND d.token_hash=%s AND d.account_ref=%s AND d.enabled AND a.enabled
        AND d.expires_at>clock_timestamp() AND b.enabled AND NOT b.paused AND b.expires_at>clock_timestamp()
        AND b.id=%s AND b.source_ref=%s AND b.source_ref=ANY(d.sources)"""
        + (" FOR SHARE OF d,a,b NOWAIT" if sending else ""),
        (owner["id"], hashed, item["account_ref"], item["binding_id"], item["source_ref"])).fetchone()
    if not row:
        raise StoreError("binding_unauthorized", 403)
    lifetime = TTL if "media_slot" in item else LIFETIME
    if item.get("expires", 0) > row["now"] + lifetime + 30:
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
    if not item["part"]:
        # Reject overtaking the live head, even from another CLI instance.
        if db.execute("""SELECT 1 FROM access_relay r WHERE tenant_id=%s AND binding_id=%s
            AND expires>extract(epoch FROM clock_timestamp()) AND (state<>'delivered' OR
            (part<total-1 AND NOT EXISTS (SELECT 1 FROM access_relay tail
             WHERE (tail.tenant_id,tail.binding_id,tail.event)=(r.tenant_id,r.binding_id,r.event)
             AND tail.part=r.total-1 AND tail.state='delivered'))) LIMIT 1""", key[:2]).fetchone():
            raise StoreError("relay_order", 409)
    else:
        prior = db.execute("""SELECT total,expires,alias,state FROM access_relay
            WHERE tenant_id=%s AND binding_id=%s AND event=%s AND part=%s""",
            (*key[:3], item["part"]-1)).fetchone()
        if not prior or prior["state"] != "delivered" or any(
                prior[k] != item[k] for k in ("total", "expires", "alias")):
            raise StoreError("relay_order", 409)
    return receipt(item, "absent", retryable=True)


def envelope(db, app, item, key, text):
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
    return payload


def defer(item, seconds):
    result = receipt(item, "retry") if "event" in item else {"state": "retry"}
    result["retry_after"] = max(1, min(LIFETIME, seconds))
    return result


def prepare(store, token, item, submit):
    with store.connection() as db:
        app = authorization(db, token, item)
        scope = schedule.Scope.of(app, item)
        if "event" in item:
            key = (scope.tenant, scope.binding, item["event"], item["part"])
            if submit:
                # Short per-binding critical section. No external calls here.
                db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (scope.binding,))
            observed = inspect(db, app, item, key)
            if not observed["retryable"]:
                return observed
            if delay := schedule.remaining(db, scope):
                return defer(item, delay)
            if not submit:
                return observed
            if observed["state"] == "absent":
                if "media_kind" in item:
                    from cloud import tenant_media
                    tenant_media.register(db, app, item)
                db.execute("""INSERT INTO access_relay(tenant_id,binding_id,event,part,total,alias,digest,expires,state)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'received')""",
                    (*key, item["total"], item["alias"], item["digest"], item["expires"]))
        return scope


def execute(store, scope, token, item, text):
    key = (scope.tenant, scope.binding, item.get("event"), item.get("part"))
    with store.connection() as db:
        if not schedule.permits(db, scope):
            return defer(item, 1)
        app = authorization(db, token, item)
        if text is not None:
            observed = inspect(db, app, item, key)
            if not observed["retryable"]:
                return observed
        if delay := schedule.remaining(db, scope):
            return defer(item, delay)
        if not schedule.charge(db, scope):
            return defer(item, 1)
        db.commit()  # No transaction or row lock while checking the external target.
        try:
            verified = pairing.checked_transport(store.settings, app, app["chat_id"])
        except Throttled as error:
            schedule.pause(db, scope, error.scope, error.retry_after)
            return defer(item, error.retry_after)
        except DeliveryError as error:
            if error.outcome == "retry":
                schedule.pause(db, scope, "chat", error.retry_after)
                return defer(item, error.retry_after)
            verified = None
        if not verified:
            db.execute("""UPDATE access_bindings SET enabled=false,expires_at=least(expires_at,clock_timestamp())
                WHERE tenant_id=%s AND id=%s""", key[:2])
            if text is not None:
                db.execute("""UPDATE access_relay SET state='failed',retry_at=NULL
                    WHERE tenant_id=%s AND binding_id=%s AND event=%s AND part=%s""", key)
                return receipt(item, "failed")
            return {"state": "failed"}

        app = authorization(db, token, item)
        if delay := schedule.remaining(db, scope):
            return defer(item, delay)
        if text is None:
            return {"state": "ready"}
        observed = inspect(db, app, item, key)
        if not observed["retryable"]:
            return observed
        payload = envelope(db, app, item, key, text)
        db.execute("""UPDATE access_relay SET state='unknown',retry_at=NULL
            WHERE tenant_id=%s AND binding_id=%s AND event=%s AND part=%s""", key)
        db.commit()  # Any crash from this point on must suppress replay.
        app = authorization(db, token, item, sending=True)
        message = None
        delay = schedule.remaining(db, scope) or None
        if item["expires"] <= app["now"]:
            state, delay = "expired", None
        elif delay:
            state = "retry"
        else:
            transport, access = verified
            try:
                message = transport.send(payload, access)
                state = "delivered"
            except Throttled as error:
                state, delay = "retry", error.retry_after
                schedule.pause(db, scope, error.scope, delay)
            except DeliveryError as error:
                state = "failed" if error.outcome == "failed" else "unknown"
        db.execute("""UPDATE access_relay SET state=%s,message_id=%s,retry_at=clock_timestamp()+%s*interval '1 second'
            WHERE tenant_id=%s AND binding_id=%s AND event=%s AND part=%s""", (state, message, delay, *key))
        return defer(item, delay) if state == "retry" else receipt(item, state, message)


async def process(store, admission, token, item):
    text = item.pop("text", None)
    if "media_kind" in item or "media_expires" in item:
        if (item.get("media_kind") not in LABEL or not item.get("media_expires")
                or item["part"] != 0 or item["total"] != 1 or item["parent"] is not None
                or (text is not None and text != LABEL[item["media_kind"]])):
            raise StoreError("invalid_fragment", 422)
    if "event" in item and (item["part"] >= item["total"] or (text is not None and (
            len(text.encode()) > PART_BYTES or fingerprint(
                token, {k: v for k, v in item.items() if k != "digest"}, text) != item["digest"]))):
        raise StoreError("invalid_fragment", 422)
    result = await admission.read(prepare, store, token, item, text is not None)
    if not isinstance(result, schedule.Scope):
        return result
    async with admission.slot(result) as admitted:
        if not admitted:
            return defer(item, 1)
        return await anyio.to_thread.run_sync(execute, store, result, token, item, text)
