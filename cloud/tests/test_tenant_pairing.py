"""Public HTTPS, an actual client process, a private Postgres and loopback Feishu."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
import unittest
import uuid

import httpx
import uvicorn

from cloud.app import Settings, create_app
from cloud.runtime import certificate_files
from cloud.tenant_access import TenantAccessStore
from cloud.tests._feishu_mock import FeishuMockServer
from cloud.tests._isolated_postgres import start_cluster
from cloud.tests.test_tenant_access import ADMIN, PASSWORD, ROOT, key


class Wire:
    """Test-only wire observations in memory. Lose one committed receipt."""
    def __init__(self, app):
        self.app = app
        self.lose_next = False
        self.sensitive = []
        self.leaked = False
        self.fail_revoke = False
        self.paths = []

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        self.paths.append(path)
        if path == ROOT + "/device" and self.fail_revoke:
            await send(dict(type="http.response.start", status=503, headers=[]))
            await send(dict(type="http.response.body", body=b""))
            return

        payload = bytearray()

        async def observe():
            message = await receive()
            if path in (ROOT + "/pair", ROOT + "/device/status", ROOT + "/device/sources"):
                payload.extend(message.get("body", b""))
                if not message.get("more_body"):
                    self.leaked |= any(value.encode() in payload for value in self.sensitive)
            return message

        lost = False

        async def reply(message):
            nonlocal lost
            if (path == ROOT + "/pair" and self.lose_next
                    and message["type"] == "http.response.start" and message["status"] == 200):
                self.lose_next, lost = False, True
                await send(dict(type="http.response.start", status=200, headers=[]))
                await send(dict(type="http.response.body", body=b""))
            if not lost:
                await send(message)
        await self.app(scope, observe, reply)


class HTTPSFixture(unittest.TestCase):
    @classmethod
    def configure(cls, settings):
        return settings

    @classmethod
    def setUpClass(cls):
        cls.root, port = start_cluster(cls)
        cls.mock = FeishuMockServer().start()
        cls.addClassCleanup(cls.mock.stop)
        keys = cls.root / "keys.json"
        keys.write_text(json.dumps(dict(active="v1", keys=dict(v1=key()))))
        settings = Settings("v050-ci", "fixture", cls.root, *ADMIN, "synthetic-database-password",
                            str(cls.root), port, master_key_file=keys, feishu_base_url=cls.mock.base_url)
        settings = cls.configure(settings)
        cls.store = TenantAccessStore(settings)
        cls.store.migrate()
        cls.store.migrate()
        cls.wire = Wire(create_app(settings))
        certificate_files(cls.root, "127.0.0.1")
        cls.ca = cls.root / "pki/ca.crt"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.addClassCleanup(sock.close)
        cls.url = f"https://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(
            cls.wire, ssl_keyfile=str(cls.root / "tls/server.key"), ssl_certfile=str(cls.root / "tls/server.crt"),
            access_log=False, proxy_headers=False, log_config=None))
        thread = threading.Thread(target=server.run, kwargs=dict(sockets=[sock]), daemon=True)
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(5)
            if thread.is_alive():
                raise RuntimeError("fixture still running")
        cls.addClassCleanup(stop)
        cls.http = httpx.Client(base_url=cls.url + ROOT, trust_env=False, timeout=15,
                                verify=ssl.create_default_context(cafile=str(cls.ca)))
        cls.addClassCleanup(cls.http.close)
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("TLS server unavailable")
            time.sleep(.01)

    def query(self, sql, *params):
        with self.store.connection() as db:
            cur = db.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def call(self, method, path, auth=None, status=200, **body):
        headers = {"Authorization": auth} if auth else {}
        response = self.http.request(method, path, headers=headers, json=body if method in ("POST", "PUT") else None)
        self.assertEqual(response.status_code, status, path)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    def tenant(self):
        invite = self.http.post("/admin/invitations", auth=ADMIN, headers={"X-W2F-Admin": "1"}, json={}).json()
        login = dict(login=uuid.uuid4().hex, password=PASSWORD)
        self.call("POST", "/redeem", code=invite["code"], **login)
        return "Bearer " + self.call("POST", "/login", **login)["token"]

    def app(self, owner):
        app, secret, chat = "cli_verify_" + uuid.uuid4().hex, "synthetic-" + uuid.uuid4().hex, "oc_" + uuid.uuid4().hex
        self.mock.apps[app] = secret
        self.mock.chats[app] = {chat: dict(chat_id=chat, name="private-target")}
        item = self.call("POST", "/apps", owner, app_id=app, app_secret=secret)["id"]
        self.assertEqual(self.call("POST", f"/apps/{item}/preflight", owner)["token"], "verified")
        return dict(application_id=item, revision=1, chat_id=chat, confirmed=True), app

    def ticket(self, owner):
        result = self.call("POST", "/pairings", owner)
        self.assertRegex(result["code"], r"^[0-9]{6}$")
        return dict(pairing_id=result["id"], code=result["code"])

    def pair(self, owner):
        auth = "Device " + secrets.token_urlsafe(32)
        account = secrets.token_hex(32)
        result = self.call("POST", "/pair", auth, account_ref=account, **self.ticket(owner))
        self.assertEqual(result["bindings"], [])
        return result["device_id"], auth, account


class Pairing(HTTPSFixture):
    def test_invitation_over_https_has_one_winner(self):
        invitation = self.http.post("/admin/invitations", auth=ADMIN, headers={"X-W2F-Admin": "1"}, json={}).json()
        gate = threading.Barrier(10)

        def redeem(_):
            gate.wait(10)
            return self.http.post("/redeem", json=dict(code=invitation["code"], login=uuid.uuid4().hex,
                                                       password=PASSWORD)).status_code

        with ThreadPoolExecutor(10) as pool:
            self.assertEqual(sorted(pool.map(redeem, range(10))), [200] + [403]*9)
        self.assertEqual(len(self.query("SELECT id FROM access_tenants WHERE invitation_id=%s", invitation["id"])), 1)

    def test_atomic_pair_and_independent_credentials(self):
        owner, other = self.tenant(), self.tenant()
        self.call("POST", "/pairings", status=401)
        ticket = self.ticket(owner)
        gate = threading.Barrier(10)

        def compete(_):
            auth = "Device " + secrets.token_urlsafe(32)
            gate.wait(10)
            response = self.http.post("/pair", headers={"Authorization": auth},
                                      json=dict(ticket, account_ref="a"*64))
            return response.status_code, auth
        with ThreadPoolExecutor(10) as pool:
            results = list(pool.map(compete, range(10)))
        self.assertEqual(sorted(s for s, _ in results), [200] + [403]*9)
        auth, = [a for s, a in results if s == 200]
        device, = self.call("GET", "/devices", owner)
        self.assertEqual(len(self.query("SELECT id FROM access_devices WHERE pairing_id=%s", ticket["pairing_id"])), 1)
        self.assertEqual(self.query("""SELECT expires_at-issued_at BETWEEN interval '299 seconds'
            AND interval '301 seconds' AS short FROM access_pairings WHERE id=%s""", ticket["pairing_id"]),
            [{"short": True}])
        self.assertEqual(self.query("SELECT code_hash FROM access_pairings WHERE id=%s", ticket["pairing_id"]),
                         [{"code_hash": None}])
        self.assertEqual(self.call("GET", "/devices", other), [])
        self.assertFalse(auth[7:] in str(self.query("SELECT * FROM access_devices")))
        self.call("GET", "/session", auth, 401)
        self.call("POST", "/device/status", owner, 401, account_ref="a"*64)
        self.call("POST", "/pair", auth, 403, **ticket, account_ref="a"*64)
        self.call("POST", "/device/status", auth, 422, account_ref="a"*64, nickname="private")
        second, independent, account = self.pair(owner)
        path = "/devices/" + device["id"]
        self.call("DELETE", path, other, 404)
        self.call("DELETE", path, owner)
        self.call("POST", "/device/status", auth, 401, account_ref="a"*64)
        self.assertEqual(self.call("POST", "/device/status", independent, account_ref=account)["device_id"], second)
        self.query("UPDATE access_devices SET expires_at=now() WHERE id=%s", second)
        self.call("POST", "/device/status", independent, 401, account_ref=account)

    def test_pairing_limits_and_expiry(self):
        owner, other = self.tenant(), self.tenant()
        auth = "Device " + secrets.token_urlsafe(32)
        ticket = self.ticket(owner)
        path = "/pairings/" + ticket["pairing_id"]
        self.call("DELETE", path, other, 404)
        self.call("DELETE", path, owner)
        self.call("POST", "/pair", auth, 403, **ticket, account_ref="a"*64)
        expired = self.ticket(owner)
        self.query("UPDATE access_pairings SET expires_at=now() WHERE id=%s", expired["pairing_id"])
        self.call("POST", "/pair", auth, 403, **expired, account_ref="a"*64)
        ticket = self.ticket(owner)
        wrong = dict(ticket, code=f"{(int(ticket['code']) + 1) % 1000000:06d}")
        for _ in range(5):
            self.call("POST", "/pair", auth, 403, **wrong, account_ref="a"*64)
        self.call("POST", "/pair", auth, 429, **ticket, account_ref="a"*64)
        self.ticket(owner)
        self.ticket(owner)
        self.call("POST", "/pairings", owner, 429)
        self.assertEqual(self.call("GET", "/devices", owner), [])
        self.pair(other)

    def test_target_ownership_confirmation_and_invalidation(self):
        owner, other = self.tenant(), self.tenant()
        target, app = self.app(owner)
        foreign, _ = self.app(other)
        device, auth, account = self.pair(owner)
        source = secrets.token_hex(32)
        spec = dict(target, device_id=device, source_ref=source)

        def bind(status, **changes):
            return self.call("POST", "/bindings", owner, status, **(spec | changes))
        bind(409)
        self.call("PUT", "/device/sources", auth, account_ref=account, sources=[source])
        bind(422, confirmed=False)
        bind(422, stream_id=str(uuid.uuid4()))
        bind(404, application_id=foreign["application_id"])
        bind(409, chat_id=foreign["chat_id"])
        bind(409, revision=2)
        self.call("POST", "/bindings", other, 404, **(spec | foreign))
        self.call("GET", f"/devices/{device}/sources", other, 404)
        chat = self.mock.chats[app][target["chat_id"]]
        for attr, value in (("bot_in_chat", False), ("chat_status", "closed"), ("external", True),
                            ("chat_mode", "p2p"), ("chat_id", foreign["chat_id"])):
            old = chat.get(attr)
            chat[attr] = value
            bind(409)
            if old is None:
                del chat[attr]
            else:
                chat[attr] = old
        for mode in ("auth_rejected", "no_bot", "bot_inactive", "bot_missing_id", "permission_chats"):
            self.mock.app_modes[app] = mode
            bind(409)
        self.mock.app_modes[app] = "success"
        first = bind(200)
        bind(409)
        path = "/bindings/" + first["id"]
        self.call("DELETE", path, other, 404)
        self.assertEqual(self.call("GET", "/bindings", other), [])
        self.call("DELETE", path, owner)
        second = bind(200)
        self.assertNotEqual(first["stream_id"], second["stream_id"])
        self.assertFalse(self.call("GET", path, owner)["enabled"])

        def stopped():
            self.assertEqual(self.call("POST", "/device/status", auth, account_ref=account)["bindings"], [])
        chat["bot_in_chat"] = False
        stopped()
        chat["bot_in_chat"] = True
        stopped()
        binding = bind(200)
        self.query("UPDATE access_bindings SET expires_at=now() WHERE id=%s", binding["id"])
        stopped()
        bind(200)
        self.call("POST", "/apps/" + target["application_id"] + "/state", owner, revision=1, enabled=False)
        stopped()
        bind(409, revision=2)
        self.assertFalse(self.mock.sent_messages)

    def test_target_claim_rotation_expired_device_and_switch(self):
        one, two = self.tenant(), self.tenant()
        spec, app = self.app(one)
        alt, second_app = self.app(two)
        chat = spec["chat_id"]
        self.mock.chats[second_app][chat] = self.mock.chats[app][chat]

        def select(owner):
            device, auth, account = self.pair(owner)
            ref = secrets.token_hex(32)
            self.call("PUT", "/device/sources", auth, account_ref=account, sources=[ref])
            return dict(device_id=device, source_ref=ref), auth, account

        source, auth, account = select(one)
        foreign, other_auth, other_account = select(two)
        self.call("POST", "/bindings", one, **spec, **source)
        self.call("POST", "/bindings", two, 409, **(alt | dict(chat_id=chat)), **foreign)
        self.call("POST", "/bindings", two, **alt, **foreign)
        rotated = "synthetic-" + uuid.uuid4().hex
        self.call("POST", "/apps/" + spec["application_id"] + "/credentials", one,
                  revision=1, app_secret=rotated)
        self.mock.apps[app] = rotated
        self.assertFalse(self.call("GET", "/bindings", one)[0]["enabled"])
        spec["revision"] = 2
        self.call("POST", "/bindings", one, **spec, **source)
        self.query("UPDATE access_devices SET expires_at=now() WHERE id=%s", source["device_id"])
        self.call("POST", "/device/status", auth, 401, account_ref=account)
        self.assertFalse(any(b["enabled"] for b in self.call("GET", "/bindings", one)))
        self.assertTrue(self.call("GET", "/bindings", two)[0]["enabled"])
        self.call("POST", "/device/status", other_auth, 401, account_ref=secrets.token_hex(32))
        self.call("POST", "/device/status", other_auth, 401, account_ref=other_account)
        self.assertFalse(self.call("GET", "/bindings", two)[0]["enabled"])

    def test_two_actual_clients_lost_receipt_consent_switch_and_privacy(self):
        # These strings may occur only in private fixture input.
        group = "private-group@chatroom"
        hidden = "unselected@chatroom"
        forbidden = [group, hidden, "private-account", "private-nickname", "private-name", "private-history",
                     "private-target", "mock-token-", PASSWORD, ADMIN[1]]
        cli_logs = []
        self.wire.sensitive = forbidden.copy()
        start = len(self.wire.paths)

        def cli(root, *args, fail=False):
            result = subprocess.run([sys.executable, "-m", "client", "--state-dir", root / "state", *args],
                                    env=dict(HOME=str(root), PATH=os.defpath), capture_output=True,
                                    text=True, timeout=20)
            cli_logs.extend([result.stdout, result.stderr])
            self.assertEqual(result.returncode, int(fail), args[0])
            return json.loads(result.stdout)

        def context(root, account):
            (root / "context").write_text(json.dumps(dict(ok=True, data=dict(account=account,
                groups=[group, hidden], nickname="private-nickname", name="private-name", history="private-history"))))

        def configure(index):
            root = self.root / uuid.uuid4().hex
            root.mkdir(mode=0o700)
            context(root, f"private-account-{index}")
            reader = root / "reader"
            reader.write_text(f"""#!{sys.executable}
import sys, pathlib
assert sys.argv[1:] == ["pairing-context"]
print(pathlib.Path(__file__).with_name("context").read_text())
""")
            reader.chmod(0o700)
            owner = self.tenant()
            target, app = self.app(owner)
            ticket = self.ticket(owner)
            code_file = root / "ticket.json"
            code_file.write_text(json.dumps(ticket if index == 0 else
                dict(id=ticket["pairing_id"], code=ticket["code"], expires_at="fixture")))
            code_file.chmod(0o600)
            args = ["pair", "--url", self.url, "--ca-file", self.ca, "--reader", reader, "--code-file", code_file]
            if index == 0:
                self.wire.lose_next = True
                cli(root, *args, fail=True)
                code_file.unlink()
                self.assertEqual(len(self.call("GET", "/devices", owner)), 1)
            pairing = cli(root, *args)
            self.assertEqual(pairing["bindings"], [])
            device = pairing["device_id"]
            path = f"/devices/{device}/sources"
            self.assertEqual(self.call("GET", path, owner), [])
            self.assertEqual(self.call("GET", "/bindings", owner), [])
            allow = root / "allow.json"
            allow.write_text(json.dumps([group]))
            allow.chmod(0o600)
            selection = cli(root, "pair-sources", "--consent-file", allow)
            self.assertEqual(len(selection["sources"]), 1)
            ref, = self.call("GET", path, owner)
            self.assertRegex(ref, r"^[a-f0-9]{64}$")
            result = self.call("POST", "/bindings", owner, device_id=device, source_ref=ref, **target)
            observed, = cli(root, "pair-status")["bindings"]
            self.assertEqual(result["id"], result["binding_id"])
            self.assertEqual(result["id"], result["stream_id"])
            self.assertEqual(observed["binding_id"], result["id"])
            self.assertEqual(observed["stream_id"], result["id"])
            file = root / "state/pairing.json"
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            from client.pairing import load
            state = load(file)
            self.assertFalse(state["token"] in file.read_text())
            self.assertFalse(state["local_key"] in file.read_text())
            self.assertEqual(state["bindings"], [observed])
            self.assertEqual(len(set(state["sources"])), 1)
            self.assertEqual(state["sources"], [ref])
            cli(root, "upload", fail=True)
            cli(root, "collect", fail=True)
            self.assertFalse((root / "state/collector.sqlite3").exists())
            self.assertFalse(any(value in file.read_text() for value in forbidden))
            forbidden.extend([owner.split()[1], app, self.mock.apps[app], state["token"], state["local_key"]])
            # A six-digit substring can occur by chance in a random UUID.
            forbidden.append('"' + ticket["code"] + '"')
            return root, owner, target, device, ref

        with self.assertLogs(level="INFO") as logs:
            a, owner, target, device, first = configure(0)
            b, other, _, other_device, second = configure(1)
            self.assertNotEqual(first, second)
            self.call("POST", "/bindings", owner, 404, device_id=other_device, source_ref=second, **target)
            self.call("GET", "/devices/" + device, other, 404)
            self.call("POST", "/bindings", owner, 409, device_id=device, source_ref=second, **target)
            allow = a / "allow.json"
            allow.write_text("[]")
            self.assertEqual(cli(a, "pair-sources", "--consent-file", allow)["bindings"], [])
            self.assertFalse(self.call("GET", "/bindings", owner)[0]["enabled"])
            self.wire.fail_revoke = True
            context(b, "private-account-switched")
            cli(b, "pair-status", fail=True)
            self.wire.fail_revoke = False
            self.assertTrue(self.call("GET", "/devices", other)[0]["enabled"])
            self.assertEqual(json.loads((b / "state/pairing.json").read_text())["bindings"], [])
            context(b, "private-account-1")
            cli(b, "pair-status", fail=True)
            self.assertFalse(self.call("GET", "/devices", other)[0]["enabled"])
            self.assertFalse(self.call("GET", "/bindings", other)[0]["enabled"])
            self.assertEqual(json.loads((b / "state/pairing.json").read_text())["bindings"], [])
        self.assertEqual(self.wire.paths[start:].count(ROOT + "/pair"), 2)
        self.assertFalse(self.wire.leaked)
        self.assertFalse(any(value in str(cli_logs + logs.output) for value in forbidden))
        self.assertFalse(any("/api/v1/" in path for path in self.wire.paths))
        self.assertFalse(self.mock.sent_messages)
        self.assertIsNone(self.query("SELECT to_regclass('w2f_messages') AS t")[0]["t"])
