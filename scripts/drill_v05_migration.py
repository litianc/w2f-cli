#!/usr/bin/env python3
"""Execute Slice F in disposable clusters only. No user-provided endpoints, paths or secrets."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import traceback
import secrets
import sys
import time
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
import psycopg

from cloud.app import create_app
from cloud.media import MediaService
from cloud.runtime import write_private
from cloud.store import Store, StoreError
from cloud.tenant_access import TenantAccessStore
from cloud.tenant_keys import Keyring
from scripts.v05_lab import Lab, SENDER, legacy_gate, uid
from scripts.v05_snapshot import connect, require
from scripts import v05_recovery as recovery


def rejected(operation, code):
    try:
        operation()
    except StoreError as error:
        require(error.code == code, "unexpected_refusal")
        return error.status
    raise RuntimeError("expected_refusal")


def archive(lab):
    with lab.process(lab.old):
        lab.upload(1)
    lab.deliver(1)
    data = b"\x89PNG\r\n\x1a\n" + lab.mark.encode()
    sha = hashlib.sha256(data).hexdigest()
    attachment = dict(part_index=0, kind="image", filename=lab.mark+".png", content_type="image/png",
                      byte_size=len(data), sha256=sha, thumbnail_only=False, status="pending_upload", reason="")
    event = uid()
    credentials = json.loads((lab.root / "credentials").read_text())
    token = credentials.pop("token")
    stream = str(lab.store.show("binding", lab.binding)["stream_id"])
    msg = dict(talker=lab.source["groups"][0], local_id=2, server_id="102", sender="fixture",
               create_time=2, local_type=3, kind_name="image", text="[图片]", event_type="image",
               attachments=[attachment])
    lab.store.ingest(token, dict(credentials, events=[dict(sequence=2, event_id=event, stream_id=stream, message=msg)]))
    MediaService(lab.store).upload_attachment(token, event, 0, data, sha)
    for _ in range(4):
        if lab.store.message(event)["delivery_state"] == "sent":
            break
        lab.deliver(1)
    blob, = [p for p in (lab.root / "media").rglob("*") if p.is_file()]
    require(blob.read_bytes() == data)
    return blob, sha


def upgrade(lab):
    blob, sha = archive(lab)
    before = lab.snapshot(lab.old)
    require(before["w2f_messages"][0] == 2 and before["w2f_media_attachments"][0] == 1)
    rejected(lambda: lab.migrate(source=replace(lab.old, database_password=secrets.token_hex(20))),
             "credential_unavailable")
    # Corrupt a real Fernet token *in memory*, never in the source archive.
    from cloud.applications import Applications
    decrypt = Applications(lab.store).cipher.decrypt
    with patch("cloud.applications.Fernet.decrypt", side_effect=lambda token: decrypt(token[:-8])):
        rejected(lab.migrate, "credential_unavailable")
    path = lab.new.master_key_file
    good = path.read_bytes()
    path.unlink()
    rejected(lab.migrate, "master_key_unavailable")
    for value in ("bad", "A"*43+"="):
        write_private(path, json.dumps(dict(active="v2", keys=dict(v2=value))).encode())
        rejected(lab.migrate, "master_key_unavailable")
    write_private(path, good)
    require(not lab.snapshot(lab.new))
    imported = [lab.migrate()]
    after = lab.snapshot(lab.new)
    imported.append(lab.migrate())
    require(imported == [1, 0] and lab.snapshot(lab.new) == after and before == lab.snapshot(lab.old))
    require(hashlib.sha256(blob.read_bytes()).hexdigest() == sha)
    require(all(name.startswith("access_") for name in after))
    require([after[f"access_{t}"][0] for t in ("tenants","apps","devices","bindings")] == [1,1,2,2])
    (lab.root / "database").unlink()
    with connect(lab.new, readonly=True) as db:
        app, = db.execute("SELECT * FROM access_apps").fetchall()
        rows = db.execute("""SELECT d.enabled,b.enabled AS active,b.paused,b.id,b.device_id,b.chat_id
                          FROM access_bindings b JOIN access_devices d ON d.id=b.device_id ORDER BY d.enabled""").fetchall()
        require([(r["enabled"],r["active"],r["paused"]) for r in rows] ==
                [(False,False,True),(True,True,False)])
        require(str(rows[1]["id"]) == lab.binding and rows[1]["device_id"] == lab.device
                and rows[1]["chat_id"] == lab.chat)
    ring = Keyring(lab.new)
    require(app["secret_cipher"].startswith("v2.") and ring.open(app) == [lab.app_id, lab.secret])
    refusals = [rejected(lambda: ring.open(app | change), "credential_unavailable")
                for change in (dict(tenant_id=uuid.uuid4()), dict(app_hash=secrets.token_bytes(32)),
                               dict(id=uuid.uuid4()), dict(secret_cipher=app["secret_cipher"][:-8]))]
    require(refusals == [503]*4)
    lab.install_device()
    sent = len(lab.mock.sent_messages)
    with lab.process(lab.new):
        token = lab.http.post("/api/v05/login", json=dict(login="fixture", password=lab.password)).json()["token"]
        lab.private.append(token)
        check = lab.http.post(f"/api/v05/apps/{lab.app}/preflight", headers={"Authorization":"Bearer "+token},
                              json=dict(confirm_side_effects=False))
        lab.logs.append(check.content)
        require(check.json()["token"] == "verified")
        require(lab.cli("relay", modern=True)["initialized"] == 1)
        lab.append(2)
        require(lab.cli("relay", modern=True)["delivered"] == 1)
    delivered = len(lab.mock.sent_messages)-sent
    require(delivered == 1 and lab.mock.sent_messages[-1]["text"] == lab.mark+"/2"
            and lab.mock.sent_messages[-1]["receive_id"] == lab.chat)
    for file in (lab.new.data_dir/"data").rglob("*"):
        if file.is_file():
            lab.verify_log(file.read_bytes())
    return dict(imported=imported, archive_rows=before["w2f_messages"][0],
                media_rows=before["w2f_media_attachments"][0], source_unchanged=True, delivered=delivered,
                aad_rejected=len(refusals[:2]), credential_rejections=len(refusals))


def files(root):
    return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in root.iterdir() if p.is_file()}


def guards(lab):
    before = lab.snapshot(lab.old)
    same = replace(lab.new, data_dir=lab.old.data_dir, database_host=lab.old.database_host,
                   database_port=lab.old.database_port)
    with patch.object(TenantAccessStore, "migrate_in", side_effect=AssertionError):
        rejected(lambda: lab.migrate(target=same), "same_database")
        # A second spelling of the same owned socket. Never redirect to a network host.
        alias = lab.old.database_host + "/."
        rejected(lambda: lab.migrate(target=replace(same, database_host=alias)), "same_database")
    require(before == lab.snapshot(lab.old))
    lab.migrate()
    target = lab.snapshot(lab.new)
    rejected(lambda: legacy_gate(replace(lab.new, environment="v040-ci")), "incompatible_database")
    statuses = []
    for settings, repo, route in (
        (same, TenantAccessStore, "/api/v05/admin/invitations"),
        (replace(lab.old, database_host=lab.new.database_host, database_port=lab.new.database_port),
         Store, "/api/v1/session"),
    ):
        rejected(repo(settings).migrate, "incompatible_database")
        with TestClient(create_app(settings)) as api:
            statuses.append(api.get("/health/ready").status_code)
            if settings.tenant_mode:
                result = api.post(route, auth=(settings.admin_user,settings.admin_password),
                                  headers={"X-W2F-Admin":"1"}, json={})
            else:
                result = api.get(route, headers={"Authorization":"Bearer "+"a"*43})
            require(result.status_code == 503)
    require(statuses == [503,503] and before == lab.snapshot(lab.old) and target == lab.snapshot(lab.new))
    lab.install_device()
    with lab.process(lab.new):
        lab.cli("relay", modern=True)
        lab.mock.fail_once_modes[lab.chat] = "rate"
        lab.append(1)
        require(lab.cli("relay", modern=True)["pending"] == 1)
        lab.cli("collect")
        require(lab.cli("status")["pending_count"] == 1)
        baseline = files(lab.legacy)
        target = lab.snapshot(lab.new)
        calls = len(lab.mock.requests)
        (lab.home/"paths").write_text("")
        historical = lab.cli("upload", rc=1)["error"]["code"]
        require(historical == "cloud_rejected")
        compatibility = lab.cli("upload", compat=True, rc=1)["error"]["code"]
        require(compatibility == "protocol_mismatch")
        require((lab.home/"paths").read_text().splitlines() == ["GET /api/v1/session 1", "GET /health/ready 0"])
        require(files(lab.legacy) == baseline)
    ticket = lab.root / "ticket"
    write_private(ticket, json.dumps(dict(pairing_id=uid(),code="100123")).encode())
    queue = files(lab.tenant)
    for mode in ("api","missing","header","version"):
        with lab.process(lab.old, mode=mode):
            empty = lab.root/"unpaired"
            err = lab.cli("pair", "--reader", lab.reader, "--url", lab.url, "--ca-file", lab.ca,
                          "--code-file", ticket, modern=True, state=empty, rc=1)
            require(err["error"]["code"] == "protocol_mismatch" and not files(empty))
            require(lab.cli("relay", modern=True, rc=1)["error"]["code"] == "protocol_mismatch")
            require((lab.home/"paths").read_text().splitlines() == ["GET /health/ready 0"]*2)
            require(files(lab.tenant) == queue)
    with connect(lab.new) as db:
        db.execute("UPDATE access_schema SET version=99")
    invalid = lab.snapshot(lab.new)
    with lab.process(lab.new, expected=503):
        require(lab.cli("relay", modern=True, rc=1)["error"]["code"] == "protocol_mismatch")
        require((lab.home/"paths").read_text().splitlines() == ["GET /health/ready 0"])
        require(files(lab.tenant) == queue and lab.snapshot(lab.new) == invalid)
    with connect(lab.new) as db:
        db.execute("UPDATE access_schema SET version=5")
    require(not lab.mock.sent_messages and before == lab.snapshot(lab.old) and target == lab.snapshot(lab.new))
    outbound = len(lab.mock.requests)-calls
    require(outbound == 0)
    return dict(wrong_db=statuses, outbound=outbound, unchanged_queues=2, historical=historical,
                compatibility=compatibility)


def rollback(lab):
    before = lab.snapshot(lab.old)
    with patch.object(Keyring, "open", side_effect=InterruptedError):
        try:
            lab.migrate()
        except InterruptedError:
            pass
        else:
            raise RuntimeError("fault_not_reached")
    require(not lab.snapshot(lab.new) and lab.snapshot(lab.old) == before)
    require(lab.migrate() == 1)
    # The real source remains frozen. A synthetic canary never enters the archive reader.
    canary = lab.root / "canary"
    canary.mkdir()
    reader = canary / "reader"
    reader.write_bytes(lab.reader.read_bytes())
    reader.chmod(0o700)
    source = canary / "input"
    source.write_bytes((lab.root / "input").read_bytes())
    lab.install_device(reader)
    with lab.process(lab.new):
        lab.cli("relay", modern=True)
        item = dict(local_id=1, server_id="991", create_time=1, local_type=1,
                    kind_name="text", text=lab.mark+"/canary")
        source.write_text(json.dumps(dict(lab.source, rows=[item])))
        result = lab.cli("relay", modern=True)
        require(result["delivered"] == 1 and result["pending"] == result["media_pending"] == 0)
        # A real source increment arrives during the freeze. Only the old reader will see it.
        lab.append(1)
    with connect(lab.new, readonly=True) as db:
        canary, = db.execute("SELECT binding_id,state,message_id FROM access_relay").fetchall()
        require(canary["state"] == "delivered" and str(canary["binding_id"]) == lab.binding
                and canary["message_id"] == lab.mock.sent_messages[0]["message_id"])
    require(lab.snapshot(lab.old) == before and len(lab.mock.sent_messages) == 1)
    with lab.process(lab.old):
        with lab.process(lab.old, sender=True):
            health = lab.sender_health()
            lab.upload(1)
            deadline = time.monotonic()+12
            while len(lab.mock.sent_messages) < 2:
                require(time.monotonic() < deadline, "sender_timeout")
                time.sleep(.05)
    require(lab.mock.sent_messages[0]["text"] == lab.mark+"/canary"
            and lab.mock.sent_messages[1]["text"].endswith(lab.mark+"/1")
            and all(m["receive_id"] == lab.chat for m in lab.mock.sent_messages))
    require(lab.delivery.status(lab.binding)["jobs"][0]["state"] == "sent")
    return dict(health=health, delivered=len(lab.mock.sent_messages))


def attempts(lab):
    return [int(json.loads(r["body"]["content"])["text"].split(lab.mark+"/")[1])
            for r in lab.mock.requests if r["path"].startswith("/open-apis/im/v1/messages")]


def restore(lab, scenario="normal"):
    n = 10 if scenario == "normal" else 1
    with lab.process(lab.old):
        lab.upload(n)
    lab.deliver(n)
    recovery.snapshot(lab.old)
    with lab.process(lab.old):
        lab.upload(15 if n == 10 else 2)
    if scenario == "normal":
        lab.deliver(5)
    elif scenario == "unknown":
        lab.mock.fail_once_modes[lab.chat] = "bad_receipt"
        lab.command(lab.history, "-c", SENDER, "--once", settings=lab.old)
        require(len(attempts(lab)) == 2)
    previous = attempts(lab)
    recovery.restore(lab.old)
    require(lab.snapshot(lab.old)["w2f_messages"][0] == n)
    with lab.process(lab.old):
        require(lab.cli("upload", rc=1)["error"]["code"] == "recovery_required")
        require(lab.cli("status")["quarantined_count"] == (15 if n == 10 else 2))
    if scenario == "unknown":
        rejected(lambda: recovery.reconcile(lab.old), "receipt_uncertain")
        lab.command(lab.history, "-c", SENDER, "--once", settings=lab.old)
        require(not lab.store.show("binding",lab.binding)["delivery_enabled"] and attempts(lab) == previous)
        return len(attempts(lab))-len(previous)
    if scenario == "normal":
        with connect(lab.old,"postgres",autocommit=True) as db:
            db.execute("ALTER DATABASE witness RENAME TO absent")
            try:
                recovery.reconcile(lab.old)
            except psycopg.OperationalError:
                pass
            else:
                raise RuntimeError("missing_ledger_accepted")
            db.execute("ALTER DATABASE absent RENAME TO witness")
        require(not lab.store.show("binding",lab.binding)["delivery_enabled"])
    pending = recovery.reconcile(lab.old)
    require(not lab.store.show("binding",lab.binding)["delivery_enabled"])
    lab.delivery.resume(lab.binding)
    lab.command(lab.history, "-c", SENDER, "--once", settings=lab.old)
    if scenario == "pending":
        require(attempts(lab) == [1,2] and pending == 1)
        return pending
    require(attempts(lab) == previous and pending == 0)
    with lab.process(lab.old):
        lab.upload(18)
    lab.deliver(3)
    lab.command(lab.history, "-c", SENDER, "--once", settings=lab.old)
    require(attempts(lab) == list(range(1,19)) and len(lab.mock.sent_messages) == 18)
    return dict(attempts=attempts(lab), restored=n, repeated=0)


GROUPS = dict(upgrade=upgrade, guards=guards, rollback=rollback, restore=restore)


def execute(group, *args):
    with Lab() as lab, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        lab.setup(group)
        try:
            result = GROUPS[group](lab, *args)
        except Exception as error:
            lab.verify_log("".join(traceback.format_exception(error)).encode())
            raise
        finally:
            lab.logs.extend([out.getvalue().encode(),err.getvalue().encode()])
            lab.scan()
        return result


def run(group):
    result = execute(group)
    if group == "restore":
        result.update(pending_recovered=execute(group, "pending"), unknown_retried=execute(group, "unknown"))
    return dict(result, clean=True)


def main(argv):
    if argv not in ([],["all"]) and (len(argv) != 1 or argv[0] not in GROUPS):
        print("Usage: drill_v05_migration.py [all|upgrade|guards|rollback|restore]", file=sys.stderr)
        return 2
    for group in GROUPS if argv in ([],["all"]) else argv:
        try:
            report = run(group)
        except Exception:
            print(group, "stopped; check isolated prerequisites and run the acceptance tests", file=sys.stderr)
            return 1
        print(json.dumps(dict(group=group, **report)), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
