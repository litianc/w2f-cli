"""C acceptance. Only synthetic sources, Unix-socket PostgreSQL and loopback recipients."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from unittest.mock import patch
import uuid

from cloud.tests.test_tenant_pairing import HTTPSFixture, ROOT, ADMIN, PASSWORD

RELAY = ROOT + "/device/relay"
READER = """
import json, pathlib, sys
root = pathlib.Path(__file__).parent
source = json.loads((root/'input').read_text())
def arg(key, default=0):
    return sys.argv[sys.argv.index(key)+1] if key in sys.argv else default
if sys.argv[1:] == ['pairing-context']:
    data = dict(account=source['account'], groups=source['groups'])
else:
    assert sys.argv[1] == 'sync-page'
    group = arg('--talker')
    assert group in source['groups'][:source.get('allowed', 1)]
    rows = source['rows']
    high = int(arg('--through-local-id', len(rows)))
    after = int(arg('--page-after-local-id', arg('--after-local-id')))
    rows = rows[after:high]
    limit = int(arg('--limit'))
    page = [dict(row, talker=group, sender=source['nickname'], name=source['name']) for row in rows[:limit]]
    data = dict(contract='ordered_sync_v1', through_local_id=high, messages=page, has_more=len(rows)>limit,
                next=dict(time=page[-1]['create_time'], local_id=page[-1]['local_id']) if len(rows)>limit else None)
    with (root/'pages').open('a') as out:
        print(after, file=out)
    if (root/'switch').exists():
        source['account'] += '-changed'
        (root/'input').write_text(json.dumps(source))
print(json.dumps(dict(ok=True, data=data)))
"""


class Faults:
    def __init__(self, app):
        self.app = app
        self.requests = []
        self.corrupt = None
        self.offline = False
        self.drop_once = False
        self.before_submit = None
        self.committed = threading.Event()
        self.release = threading.Event()

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (self.offline or self.drop_once) and path.startswith(ROOT + "/device"):
            self.drop_once = False
            await send(dict(type="http.response.start", status=503, headers=[]))
            return await send(dict(type="http.response.body", body=b""))
        if path == RELAY + "/status" and self.before_submit:
            self.before_submit()
            self.before_submit = None
        if path != RELAY:
            return await self.app(scope, receive, send)
        payload = bytearray()
        reply = bytearray()

        async def observe():
            message = await receive()
            payload.extend(message.get("body", b""))
            if message["type"] == "http.request" and not message.get("more_body"):
                self.requests.append(json.loads(payload))
            return message

        async def intercept(message):
            if not self.corrupt:
                return await send(message)
            if message["type"] == "http.response.start":
                message["headers"] = [(k, v) for k, v in message["headers"] if k != b"content-length"]
                return await send(message)
            reply.extend(message.get("body", b""))
            if message.get("more_body"):
                return
            mode, self.corrupt = self.corrupt, None
            if mode == "hold":
                self.committed.set()
                await asyncio.to_thread(self.release.wait, 10)
                message["body"] = b""
            else:
                message["body"] = json.dumps(json.loads(reply) | mode).encode()
            await send(message)
        await self.app(scope, observe, intercept)


class RelayFixture(HTTPSFixture):
    def setUp(self):
        self.faults = Faults(self.wire.app)
        self.wire.app = self.faults
        self.addCleanup(setattr, self.wire, "app", self.faults.app)
        self.logs = []
        self.mark = secrets.token_hex(16)
        self.group = self.mark + "@chatroom"
        self.history = "history-" + self.mark
        self.inputs = {}

    def client_entry(self):
        return ["-m", "client"]

    def cli(self, root, *args, fail=False, background=False):
        cmd = [sys.executable, *self.client_entry(), "--state-dir", root/"state", *(args or ["relay"])]
        env = dict(HOME=str(root), TMPDIR=str(root/"temp"), PATH=os.defpath)
        if background:
            return subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        result = subprocess.run(cmd, env=env, capture_output=True, timeout=35)
        self.logs.extend([result.stdout, result.stderr])
        self.assertEqual(result.returncode, int(fail), args[:1])
        return [json.loads(line) for line in result.stdout.splitlines()][-1]

    def append(self, root, text, **fields):
        source = self.inputs[root]
        i = len(source["rows"]) + 1
        source["rows"].append(dict(local_id=i, server_id=str(100+i), create_time=i, local_type=1,
                                   kind_name="text", text=text) | fields)
        (root/"input").write_text(json.dumps(source))

    def setup_device(self):
        root = self.root / uuid.uuid4().hex
        root.mkdir(mode=0o700)
        (root/"temp").mkdir()
        reader = root/"reader"
        reader.write_text(f"#!{sys.executable}\n" + READER)
        reader.chmod(0o700)
        self.inputs[root] = dict(account="acct-" + self.mark, nickname="nick-" + self.mark,
                                 name="name-" + self.mark, groups=[self.group, "hidden@chatroom"], rows=[])
        self.append(root, self.history)
        owner = self.tenant()
        spec, app = self.app(owner)
        ticket = root/"ticket"
        ticket.write_text(json.dumps(self.ticket(owner)))
        ticket.chmod(0o600)
        device = self.cli(root, "pair", "--reader", reader, "--code-file", ticket,
                          "--url", self.url, "--ca-file", self.ca)["device_id"]
        ticket.unlink()
        consent = root/"allow"
        consent.write_text(json.dumps([self.group]))
        consent.chmod(0o600)
        ref, = self.cli(root, "pair-sources", "--consent-file", consent)["sources"]
        consent.unlink()
        spec.update(device_id=device, source_ref=ref)
        binding = self.call("POST", "/bindings", owner, **spec)["id"]
        self.assertEqual(self.cli(root)["initialized"], 1)
        return root, owner, app, spec, binding

    def local(self, root, sql):
        db = sqlite3.connect(root/"state/relay.sqlite3")
        try:
            with db:
                return db.execute(sql).fetchall()
        finally:
            db.close()

    def pending(self, root):
        return self.local(root, "SELECT count(*) FROM pending WHERE ciphertext IS NOT NULL")[0][0]

    def messages(self, app):
        return [r for r in self.mock.sent_messages if r["app_id"] == app]

    def scan(self, markers, devices):
        from client.pairing import load
        forbidden = [*markers, self.mark, PASSWORD, ADMIN[1], "mock-token-"]
        exclude = set()
        for root, owner, app, _, _ in devices:
            state = load(root/"state/pairing.json")
            forbidden.extend([owner.split()[1], self.mock.apps[app], state["token"], state["local_key"]])
            exclude.add(root/"input")
        pg_dump = shutil.which("pg_dump")
        if not pg_dump:
            import pgserver
            pg_dump = Path(pgserver.__file__).parent/"pginstall/bin/pg_dump"
        self.logs.append(subprocess.check_output([pg_dump, "-h", self.root, "-p",
            str(self.store.settings.database_port), "-U", "w2f", "w2f"], timeout=20))
        def check(data):
            self.assertFalse(any(value.encode() in data for value in forbidden))
        for output in self.logs:
            check(output)
        for file in self.root.rglob("*"):
            if file.is_file() and file not in exclude:
                check(file.read_bytes())

    def cloud_launcher(self, marker):
        import socket
        import ssl
        import httpx
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.url = "https://127.0.0.1:" + str(listener.getsockname()[1])
        script = """
import socket, sys, uvicorn
from pathlib import Path
from cloud.app import Settings, create_app
from cloud.tenant_access import TenantAccessStore
fd, path, port, url = sys.argv[1:]
root = Path(path)
s = Settings("v050-ci", "fixture", root, "fixture", "synthetic-test", "synthetic-test",
             path, int(port), master_key_file=root/"keys.json", feishu_base_url=url)
TenantAccessStore(s).migrate()
config = uvicorn.Config(create_app(s), ssl_keyfile=str(root/"tls/server.key"),
                        ssl_certfile=str(root/"tls/server.crt"), access_log=False, proxy_headers=False)
uvicorn.Server(config).run(sockets=[socket.socket(fileno=int(fd))])
"""
        def launch():
            process = subprocess.Popen([sys.executable, "-c", script, str(listener.fileno()), self.root,
                str(self.store.settings.database_port), self.mock.base_url], pass_fds=(listener.fileno(),),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def cleanup():
                if process.poll() is None:
                    process.terminate()
                output = process.communicate(timeout=15)
                self.assertFalse(any(marker.encode() in stream for stream in output))
            self.addCleanup(cleanup)
            with httpx.Client(verify=ssl.create_default_context(cafile=str(self.ca)), trust_env=False) as http:
                self.assertEqual(http.get(self.url+"/health/ready", timeout=10).status_code, 200)
            return process

        return launch

class Relay(RelayFixture):
    def test_two_apps_incremental_split_reply_and_privacy(self):
        with self.assertLogs(level="INFO") as captured:
            one, two = self.setup_device(), self.setup_device()
            markers = [secrets.token_hex(18) for _ in range(2)]
            for (root, owner, app, spec, binding), marker in zip((one, two), markers):
                text = marker + "分片😀"*1800
                self.append(root, text)
                self.append(root, "media-" + self.mark, kind_name="image", local_type=3)
                self.append(root, marker, kind_name="quote", local_type=49,
                            reply=dict(reply_to_server_id="102", quoted_preview=self.history))
                self.cli(root, "relay", "--interval", "1", "--rounds", "2")
                rows = self.messages(app)
                self.assertGreater(len(rows), 2)
                self.assertTrue("".join(r["text"] for r in rows[:-2]) == text)
                self.assertEqual(rows[-2]["text"], "[图片]")
                self.assertTrue(rows[-1]["text"] == marker)
                self.assertEqual(rows[-1]["parent_message_id"], rows[0]["message_id"])
                self.assertTrue(all(r["receive_id"] == spec["chat_id"] for r in rows))
                self.assertEqual(self.pending(root), 0)
                self.logs.append(json.dumps(self.call("GET", "/diagnostics", owner)).encode())
                self.assertIsNone(self.query("SELECT to_regclass('w2f_messages') AS t")[0]["t"])
                self.assertEqual(len(self.query("SELECT * FROM access_relay WHERE binding_id=%s", binding)), len(rows))
            self.assertNotEqual(one[4], two[4])
            self.assertNotEqual(one[2], two[2])
            self.assertNotEqual(one[3]["chat_id"], two[3]["chat_id"])
            self.assertFalse(self.mark in str(self.faults.requests))
        self.logs.extend(line.encode() for line in captured.output)
        self.scan(markers, [one, two])

    def test_killed_client_lost_response_status_first_and_replay(self):
        root, _, app, spec, binding = self.setup_device()
        self.append(root, secrets.token_hex(16))
        self.faults.corrupt = "hold"
        proc = self.cli(root, background=True)
        try:
            self.assertTrue(self.faults.committed.wait(15))
            proc.kill()
        finally:
            self.faults.release.set()
            proc.communicate(timeout=10)
        self.assertEqual(self.pending(root), 1)
        self.cli(root)
        self.assertEqual(self.pending(root), 0)
        self.assertEqual(len(self.faults.requests), 1)
        from client.pairing import load
        auth = "Device " + load(root/"state/pairing.json")["token"]
        payload, = self.faults.requests
        self.assertEqual(self.call("POST", "/device/relay", auth, **payload)["state"], "delivered")
        self.call("POST", "/device/relay", auth, 422, **(payload | dict(text="different")))
        other = self.setup_device()
        other_auth = "Device " + load(other[0]/"state/pairing.json")["token"]
        status = {k:v for k,v in payload.items() if k != "text"}
        status["account_ref"] = load(other[0]/"state/pairing.json")["account_ref"]
        self.call("POST", "/device/relay/status", other_auth, 403, **status)
        self.assertEqual(len(self.messages(app)), 1)

    def test_receipt_mismatch_and_legacy_stored_never_release(self):
        root, _, app, _, _ = self.setup_device()
        for changes in (dict(binding_id=str(uuid.uuid4())), dict(digest="0"*64),
                        dict(message_id="invalid"), dict(state="stored"), dict(state="received"),
                        dict(state="expired", message_id=None)):
            self.append(root, secrets.token_hex(16))
            self.faults.corrupt = changes
            self.cli(root, fail=True)
            self.assertEqual(self.pending(root), 1)
            self.cli(root)
            self.assertEqual(self.pending(root), 0)
        self.assertEqual(len(self.faults.requests), 6)
        self.assertEqual(len(self.messages(app)), 6)

    def test_rate_pause_expiry_rebind_and_offline(self):
        root, owner, app, spec, binding = self.setup_device()
        self.mock.fail_once_modes[spec["chat_id"]] = "rate"
        self.append(root, "first")
        self.assertEqual(self.cli(root)["retry"], 1)
        self.assertEqual(self.pending(root), 1)
        self.faults.offline = True
        pages = (root/"pages").read_text()
        self.cli(root, fail=True)
        self.assertEqual((root/"pages").read_text(), pages)
        self.faults.offline = False
        time.sleep(1.05)
        self.cli(root)
        self.assertEqual(len(self.messages(app)), 1)
        self.mock.chat_modes[spec["chat_id"]] = "rate"
        self.append(root, "never")
        self.cli(root)
        self.call("DELETE", "/bindings/" + binding, owner)
        spec["chat_id"] = "oc_" + uuid.uuid4().hex
        self.mock.chats[app][spec["chat_id"]] = dict(chat_id=spec["chat_id"], name="fixture")
        self.call("POST", "/bindings", owner, **spec)
        self.assertEqual(self.cli(root)["initialized"], 1)
        self.append(root, "last")
        self.cli(root)
        self.assertEqual([m["text"] for m in self.messages(app)], ["first", "last"])
        self.local(root, "UPDATE pending SET expires=0")
        self.faults.offline = True
        self.cli(root, fail=True)
        self.assertEqual(self.pending(root), 0)

    def test_unknown_and_failure_are_not_replayed(self):
        for mode, expected in (("reject", "failed"), ("server_error", "unknown")):
            root, _, app, spec, _ = self.setup_device()
            self.mock.chat_modes[spec["chat_id"]] = mode
            self.append(root, secrets.token_hex(16))
            self.assertEqual(self.cli(root)[expected], 1)
            del self.mock.chat_modes[spec["chat_id"]]
            self.cli(root)
            self.assertFalse(self.messages(app))
            self.assertEqual(self.mock.count_requests("POST", "/open-apis/im/v1/messages", app), 1)

    def test_account_changes_between_read_and_commit(self):
        root, owner, app, _, _ = self.setup_device()
        self.append(root, "never")
        (root/"switch").touch()
        self.cli(root, fail=True)
        self.assertFalse(self.call("GET", "/devices", owner)[0]["enabled"])
        self.assertEqual(self.pending(root), 0)
        self.assertFalse(self.messages(app))

    def test_real_transport_timeout_and_malformed_platform_id(self):
        for mode in ("hold_receipt", "bad_receipt"):
            root, _, app, spec, _ = self.setup_device()
            self.mock.accepted.clear()
            self.mock.release.clear()
            self.mock.chat_modes[spec["chat_id"]] = mode
            self.append(root, secrets.token_hex(16))
            try:
                self.assertEqual(self.cli(root)["unknown"], 1)
            finally:
                self.mock.release.set()
            self.assertEqual(self.cli(root)["unknown"], 1)
            self.assertEqual(self.pending(root), 1)
            self.assertEqual(len(self.messages(app)), 1)
            self.assertEqual(self.mock.count_requests("POST", "/open-apis/im/v1/messages", app), 1)

    def test_cloud_process_killed_after_recipient_before_commit(self):
        marker = secrets.token_hex(18)
        launch = self.cloud_launcher(marker)
        first = launch()
        root, _, app, spec, binding = self.setup_device()
        self.mock.accepted.clear()
        self.mock.release.clear()
        self.mock.chat_modes[spec["chat_id"]] = "hold_receipt"
        self.append(root, marker)
        client = self.cli(root, background=True)
        try:
            self.assertTrue(self.mock.accepted.wait(15))
            first.kill()
            first.wait(10)
        finally:
            self.mock.release.set()
            self.logs.extend(client.communicate(timeout=20))
        self.assertNotEqual(client.returncode, 0)
        self.assertEqual(self.query("SELECT state FROM access_relay WHERE binding_id=%s", binding),
                         [dict(state="unknown")])
        launch()
        self.assertEqual(self.cli(root)["unknown"], 1)
        self.assertEqual(self.mock.count_requests("POST", "/open-apis/im/v1/messages", app), 1)
        self.assertEqual(self.pending(root), 1)
        self.assertFalse(any(marker.encode() in line for line in self.logs))

    def test_capacity_rolls_back_whole_page_and_status_recovery(self):
        from argparse import Namespace
        from client import pairing
        from client.collector import CollectionError
        root, _, app, _, binding = self.setup_device()
        self.append(root, secrets.token_hex(8))
        self.append(root, secrets.token_hex(8))
        with patch("client.relay.CAPACITY", 60):
            with self.assertRaises(CollectionError) as failure:
                pairing.run(Namespace(command="relay", state_dir=root/"state", cleanup_only=False))
        self.assertEqual(failure.exception.code, "queue_full")
        self.assertEqual(self.pending(root), 0)
        self.assertEqual(self.local(root, "SELECT cursor FROM streams"), [(1,)])
        from cloud import tenant_relay
        real = tenant_relay.authorization
        def fail_before_claim(*args):
            if self.query("SELECT 1 FROM access_relay WHERE binding_id=%s AND state='received'", binding):
                raise RuntimeError("private-" + self.mark)
            return real(*args)
        with patch.object(tenant_relay, "authorization", fail_before_claim):
            self.cli(root, fail=True)
        self.assertEqual(self.pending(root), 2)
        self.assertEqual(self.query("SELECT state FROM access_relay WHERE binding_id=%s", binding),
                         [dict(state="received")])
        self.assertFalse(self.messages(app))
        self.cli(root)
        self.assertEqual(len(self.messages(app)), 2)
        self.assertFalse(any(self.mark.encode() in output for output in self.logs))

    def test_reference_expiry_and_metadata_retention(self):
        root, _, app, spec, binding = self.setup_device()
        self.append(root, "parent")
        self.cli(root)
        self.query("UPDATE access_relay SET created_at=now()-interval '11 minutes' WHERE binding_id=%s", binding)
        self.append(root, "body", reply_to_local_id=2, quoted_preview=self.history)
        self.cli(root)
        self.assertEqual(self.messages(app)[1]["parent_message_id"], "")
        self.query("UPDATE access_relay SET created_at=now()-interval '25 hours' WHERE binding_id=%s", binding)
        from cloud.tenant_relay import cleanup
        cleanup(self.store)
        self.assertFalse(self.query("SELECT 1 FROM access_relay WHERE binding_id=%s", binding))

    def test_disconnect_then_source_revocation_before_resume(self):
        root, _, app, spec, _ = self.setup_device()
        self.mock.fail_once_modes[spec["chat_id"]] = "rate"
        self.append(root, self.mark)
        self.cli(root)
        self.assertEqual(self.pending(root), 1)
        self.faults.offline = True
        allow = root/"allow"
        allow.write_text("[]")
        allow.chmod(0o600)
        self.cli(root, "pair-sources", "--consent-file", allow, fail=True)
        self.faults.offline = False
        start = len(self.wire.paths)
        self.cli(root)
        self.assertEqual(self.wire.paths[start:], ["/health/ready", ROOT+"/device/sources"])
        self.assertEqual(self.pending(root), 1)
        self.assertFalse(self.messages(app))
        self.assertFalse(self.mark.encode() in (root/"state/relay.sqlite3").read_bytes())

    def test_offline_probe_preserves_local_deselection(self):
        from client.pairing import load
        root, owner, _, _, _ = self.setup_device()
        allow = root/"allow"
        allow.write_text("[]")
        allow.chmod(0o600)
        initial = self.wire.app

        async def unreachable(scope, receive, send):
            if scope.get("path") == "/health/ready":
                await send(dict(type="http.response.start", status=503, headers=[]))
                return await send(dict(type="http.response.body", body=b""))
            return await initial(scope, receive, send)

        self.wire.app = unreachable
        try:
            self.cli(root, "pair-sources", "--consent-file", allow, fail=True)
        finally:
            self.wire.app = initial
        state = load(root/"state/pairing.json")
        self.assertTrue(state["pending_sources"])
        self.assertEqual(state["sources"], [])
        self.assertEqual(state["bindings"], [])
        self.cli(root)
        self.assertFalse(self.call("GET", "/bindings", owner)[0]["enabled"])

    def test_offline_deselect_then_reselect_requires_new_binding(self):
        root, owner, _, _, _ = self.setup_device()
        allow = root/"allow"
        allow.write_text("[]")
        allow.chmod(0o600)
        self.faults.offline = True
        self.cli(root, "pair-sources", "--consent-file", allow, fail=True)
        self.faults.offline = False
        allow.write_text(json.dumps([self.group]))
        self.assertFalse(self.cli(root, "pair-sources", "--consent-file", allow)["bindings"])
        self.assertFalse(self.call("GET", "/bindings", owner)[0]["enabled"])

    def test_multi_page_restart_and_partial_delivery(self):
        root, _, app, _, _ = self.setup_device()
        text = "long" * 600
        self.append(root, text)
        for _ in range(15):
            self.append(root, "excluded", kind_name="video", local_type=43)
        self.append(root, "next")
        self.faults.corrupt = dict(part=2)
        self.cli(root, fail=True)
        self.assertEqual(len(self.messages(app)), 1)
        self.assertEqual(self.pending(root), 18)
        self.append(root, "later")
        self.cli(root)
        self.assertTrue("".join(m["text"] for m in self.messages(app)) == text + "[暂不支持的消息]"*15 + "next")
        self.cli(root)
        self.assertEqual(self.messages(app)[-1]["text"], "later")
        self.assertEqual(len(self.faults.requests), 20)

    def test_concurrent_duplicate_and_rejected_malformed_or_revoked(self):
        from concurrent.futures import ThreadPoolExecutor
        from client.pairing import load
        from client.relay import fragments
        root, owner, app, spec, binding = self.setup_device()
        self.append(root, "x"*2048)
        state = load(root/"state/pairing.json")
        auth = "Device " + state["token"]
        parts = [dict(item, text=text) for item, text in fragments(
            state, state["bindings"][0], self.inputs[root]["rows"][-1], int(time.time())+300)]
        self.call("POST", "/device/relay", auth, 409, **parts[1])
        self.call("POST", "/device/relay", owner, 401, **parts[0])
        self.call("POST", "/device/relay", auth, 422, **parts[0], preview=self.mark)
        start = threading.Barrier(4)

        def post(_):
            start.wait(10)
            return self.call("POST", "/device/relay", auth, **parts[0])["state"]

        with ThreadPoolExecutor(4) as pool:
            self.assertIn("delivered", list(pool.map(post, range(4))))
        self.assertEqual(self.mock.count_requests("POST", "/open-apis/im/v1/messages", app), 1)
        status = {k: v for k, v in parts[0].items() if k != "text"}
        self.call("POST", "/device/relay/status", auth, 409, **(status | dict(digest="0"*64)))
        self.call("POST", "/device/relay/status", auth, 409, **(status | dict(total=3)))
        self.call("POST", "/device/relay/status", auth, 403, **(status | dict(source_ref="0"*64)))
        self.call("DELETE", "/devices/" + spec["device_id"], owner)
        self.call("POST", "/device/relay", auth, 403, **parts[1])
        self.assertEqual(len(self.messages(app)), 1)

    def test_switch_after_queue_before_upload_and_offline_expiration(self):
        root, owner, app, _, binding = self.setup_device()
        self.query("UPDATE access_bindings SET expires_at=clock_timestamp()+interval '4 seconds' WHERE id=%s", binding)
        self.append(root, self.mark)

        def switch():
            source = self.inputs[root]
            source["account"] += "-new"
            (root/"input").write_text(json.dumps(source))

        self.faults.before_submit = switch
        self.cli(root, fail=True)
        self.assertEqual(self.pending(root), 1)
        self.assertFalse(self.call("GET", "/devices", owner)[0]["enabled"])
        self.assertFalse(self.faults.requests)
        self.assertFalse(self.messages(app))
        deadline, = self.local(root, "SELECT expires FROM pending")[0]
        self.assertLessEqual(deadline - time.time(), 4)
        time.sleep(max(0, deadline - time.time() + .05))
        before = len(self.wire.paths)
        self.assertEqual(self.cli(root, "relay", "--cleanup-only")["expired"], 1)
        self.assertEqual(self.pending(root), 0)
        self.assertEqual(len(self.wire.paths), before)

    def test_continuous_reconnect_and_upgrade_existing_pairing(self):
        from client.pairing import load
        root, _, app, _, _ = self.setup_device()
        path = root/"state/pairing.json"
        plain = load(path)
        path.write_text(json.dumps(plain))  # simulate a B installation in the private fixture
        (root/"state/device.key").unlink()
        self.append(root, self.mark)
        self.faults.drop_once = True
        self.cli(root, "relay", "--interval", "1", "--rounds", "2")
        self.assertEqual(len(self.messages(app)), 1)
        self.assertEqual((root/"pages").read_text().splitlines(), ["0", "1"])
        self.assertTrue(load(path)["token"] == plain["token"])
        self.assertFalse(plain["token"] in path.read_text())
        self.assertFalse(plain["local_key"] in path.read_text())
