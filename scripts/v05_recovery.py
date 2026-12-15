"""Offline v0.4 text restore. Requires a frozen final ledger outside S0 and retained local copies."""
import json
import re

from client.collector import Collector, outbox_event
from cloud.store import Store
from scripts.v05_snapshot import connect, identity, inventory, require, validate
from w2f_protocol.ingest import digest


def snapshot(settings):
    require(settings.environment == "v040-ci")
    with connect(settings, "postgres", autocommit=True) as db:
        db.execute("CREATE DATABASE s0 TEMPLATE w2f")


def restore(settings):
    """All writers stopped. Rename retains the *actual final* jobs, not an earlier periodic export."""
    with connect(settings, "s0", readonly=True) as base, connect(settings, readonly=True) as current:
        require(settings.environment == "v040-ci" and base.execute("SELECT id FROM w2f_generation").fetchone()
                == current.execute("SELECT id FROM w2f_generation").fetchone(), "wrong_generation")
    with connect(settings, "postgres", autocommit=True) as db:
        db.execute("ALTER DATABASE w2f RENAME TO witness")
        db.execute("CREATE DATABASE w2f TEMPLATE s0")
    return Store(settings).new_generation()["generation"]


def ledger(db, binding):
    rows = db.execute("""SELECT m.*,j.state,j.binding_id AS job_binding FROM w2f_messages m
        LEFT JOIN w2f_delivery_jobs j USING(event_id) ORDER BY sequence""").fetchall()
    previous = 0
    for row in rows:
        require(row["binding_id"] == row["job_binding"] == binding["id"]
                and row["stream_id"] == binding["stream_id"] and row["local_id"] > previous)
        previous = row["local_id"]
        parts = db.execute("SELECT * FROM w2f_delivery_parts WHERE event_id=%s ORDER BY part",
                           (row["event_id"],)).fetchall()
        # No approximation from a high water mark or from an intake ACK.
        require((row["state"] == "sent" and parts and all(
            p["part"] == i and p["state"] == "sent" and p["attempts"] > 0
            and re.fullmatch("om_[a-zA-Z0-9_-]+", p["message_id"] or "")
            and p["payload"]["receive_id"] == binding["target_chat_id"]
            and p["payload"]["uuid"] == str(p["request_id"]) for i, p in enumerate(parts)))
            or (row["state"] == "pending" and not parts), "receipt_uncertain")
        row["parts"] = parts
    require(rows and (rows[-1]["sequence"], previous) == (binding["last_sequence"], binding["last_local_id"]))
    return rows


def reconcile(settings):
    """Single binding, text only. Refuse any configuration drift or partial local history."""
    root = validate(settings.database_host, settings.database_port)
    device = root / "legacy"
    require(not device.is_symlink() and device.is_dir() and settings.environment == "v040-ci")
    with Collector(device).database() as local:
        local.execute("BEGIN IMMEDIATE")
        meta = dict(local.execute("SELECT key,value FROM metadata"))
        require(meta.get("recovery_required") == "1")
        copies = local.execute("SELECT * FROM outbox ORDER BY sequence").fetchall()
        with connect(settings, "witness", readonly=True) as latest, connect(settings) as db:
            require(identity(latest) != identity(db))
            generation = str(db.execute("SELECT id FROM w2f_generation").fetchone()["id"])
            require(meta["cloud_generation"] == str(latest.execute("SELECT id FROM w2f_generation").fetchone()["id"])
                    and generation != meta["cloud_generation"])
            before, after = inventory(db), inventory(latest)
            for name in ("w2f_users", "w2f_devices", "w2f_applications", "w2f_schema", "w2f_delivery_schema"):
                require(before[name] == after[name])
            require(not after["w2f_media_attachments"][0] and not before["w2f_media_attachments"][0])
            restored, = db.execute("SELECT * FROM w2f_bindings").fetchall()
            final, = latest.execute("SELECT * FROM w2f_bindings").fetchall()
            require(not restored["delivery_enabled"] and final["delivery_enabled"] and not final["pause_reason"]
                    and str(final["device_id"]) == meta["device_id"])
            require(restored | {k: final[k] for k in ("last_sequence","last_local_id","delivery_enabled")} == final)
            prefix, rows = ledger(db, restored), ledger(latest, final)
            require(rows[:len(prefix)] == prefix and len(copies) == len(rows))
            for copy, row in zip(copies, rows):
                event = outbox_event(copy)
                envelope = json.loads(copy["receipt"])
                ack = envelope["receipt"]
                require(envelope["generation"] == meta["cloud_generation"])
                require(copy["quarantined"] and copy["acknowledged_at"] and ack["state"] == "stored"
                        and event["event_id"] == str(row["event_id"]) == ack["event_id"]
                        and event["message"] == row["message"] and event["sequence"] == row["sequence"]
                        and event["stream_id"] == str(row["stream_id"]) and ack["binding_id"] == str(final["id"])
                        and digest(event) == row["payload_hash"] == ack["payload_hash"])
            delta = [r["event_id"] for r in rows[len(prefix):]]
            for table in ("w2f_messages", "w2f_delivery_jobs", "w2f_delivery_parts", "w2f_message_refs"):
                for record in latest.execute(f"SELECT to_jsonb(t)::text AS data FROM {table} t WHERE event_id=ANY(%s)",
                                             (delta,)):
                    db.execute(f"INSERT INTO {table} SELECT * FROM jsonb_populate_record(NULL::{table},%s)",
                               (record["data"],))
            db.execute("""UPDATE w2f_bindings b SET (last_sequence,last_local_id)=
                (SELECT sequence,local_id FROM w2f_messages WHERE binding_id=b.id ORDER BY sequence DESC LIMIT 1)""")
            updated, = db.execute("SELECT * FROM w2f_bindings").fetchall()
            require(ledger(db, updated) == rows)
            checked = inventory(db)
            for name in ("w2f_messages", "w2f_delivery_jobs", "w2f_delivery_parts", "w2f_message_refs"):
                require(checked[name] == after[name])
        # PostgreSQL has committed with delivery still OFF. On interruption the client stays fenced.
        local.execute("UPDATE metadata SET value=? WHERE key='cloud_generation'", (generation,))
        local.execute("DELETE FROM metadata WHERE key='recovery_required'")
        local.execute("UPDATE outbox SET quarantined=0")
    return sum(r["state"] == "pending" for r in rows)
