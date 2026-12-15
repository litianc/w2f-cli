"""Slice A. HTTP contract + independent PostgreSQL and loopback Feishu observations."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import secrets
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import psycopg

from cloud.app import Settings, create_app
from cloud.applications import Applications
from cloud.feishu import Feishu, DeliveryError
from cloud.store import Store, StoreError
from cloud.tests._feishu_mock import FeishuMockServer
from cloud.tests._isolated_postgres import start_cluster

ROOT = "/api/v05"
ADMIN = ("admin", "synthetic-admin-password-000")
PASSWORD = "synthetic-tenant-password"
EMAIL = "probe@example.invalid"


def key():
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()


class TenantAccess(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root, cls.port = start_cluster(cls)
        cls.mock = FeishuMockServer().start()
        cls.addClassCleanup(cls.mock.stop)

    def setUp(self):
        self.keys = self.root / "keys.json"
        self.v1 = key()
        self.keys.write_text(json.dumps(dict(active="v1", keys=dict(v1=self.v1))))
        self.settings = Settings("v050-ci", "fixture", self.root, *ADMIN, "synthetic-database-password",
                                 str(self.root), self.port, master_key_file=self.keys,
                                 feishu_base_url=self.mock.base_url)
        from cloud.tenant_access import TenantAccessStore
        self.store = TenantAccessStore(self.settings)
        self.store.migrate()
        self.query("TRUNCATE access_invitations CASCADE")
        self.client = TestClient(create_app(self.settings))
        self.addCleanup(self.client.close)
        self.admin = dict(auth=ADMIN, headers={"X-W2F-Admin": "1"})

    def query(self, sql, *params):
        with self.store.connection() as db:
            cur = db.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def invite(self):
        result = self.client.post(ROOT + "/admin/invitations", json={}, **self.admin)
        self.assertEqual(result.status_code, 200)
        return result.json()

    def redeem(self, code, login):
        return self.client.post(ROOT + "/redeem", json=dict(code=code, login=login, password=PASSWORD))

    def tenant(self):
        login = uuid.uuid4().hex
        response = self.redeem(self.invite()["code"], login)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        return login, data["tenant_id"], {"Authorization": "Bearer " + data["token"]}

    def register(self, headers):
        app_id = "cli_verify_" + uuid.uuid4().hex
        secret = "synthetic-" + uuid.uuid4().hex
        self.mock.apps[app_id] = secret
        self.mock.departments[app_id] = {"0": {"users": [dict(email=EMAIL, open_id="ou_probe")]}}
        response = self.client.post(ROOT + "/apps", headers=headers, json=dict(app_id=app_id, app_secret=secret))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(secret, response.text)
        self.assertNotIn(app_id, response.text)
        return ROOT + "/apps/" + response.json()["id"], app_id, secret

    def test_invitation_race_expiry_revocation_and_rollback(self):
        invitation = self.invite()
        with ThreadPoolExecutor(6) as workers:
            statuses = list(workers.map(lambda _: self.redeem(invitation["code"], uuid.uuid4().hex).status_code,
                                        range(6)))
        self.assertEqual(sorted(statuses), [200] + [403] * 5)
        self.assertEqual(len(self.query("SELECT id FROM access_tenants WHERE invitation_id=%s", invitation["id"])), 1)
        for revoked in (True, False):
            inv = self.invite()
            if revoked:
                result = self.client.delete(ROOT + "/admin/invitations/" + inv["id"], **self.admin)
                self.assertEqual(result.status_code, 200)
            else:
                self.query("UPDATE access_invitations SET expires_at=now() WHERE id=%s", inv["id"])
            self.assertEqual(self.redeem(inv["code"], uuid.uuid4().hex).status_code, 403)
        login, _, _ = self.tenant()
        inv = self.invite()
        self.assertEqual(self.redeem(inv["code"], login).status_code, 409)
        self.assertEqual(self.redeem(inv["code"], uuid.uuid4().hex).status_code, 200)
        self.assertNotIn(inv["code"], str(self.query("SELECT * FROM access_invitations")))
        self.assertNotIn(PASSWORD, str(self.query("SELECT * FROM access_tenants")))

    def test_sessions_expire_and_revoke_independently(self):
        login, tenant, first = self.tenant()
        _, _, other = self.tenant()
        self.assertEqual(self.client.post(ROOT + "/login", json=dict(login=login, password="wrong")).status_code, 401)
        data = self.client.post(ROOT + "/login", json=dict(login=login, password=PASSWORD)).json()
        self.assertEqual(data["tenant_id"], tenant)
        second = {"Authorization": "Bearer " + data["token"]}
        self.assertNotIn(data["token"], str(self.query("SELECT * FROM access_sessions")))
        self.assertEqual(self.client.delete(ROOT + "/session", headers=first).status_code, 200)
        self.assertEqual(self.client.get(ROOT + "/session", headers=first).status_code, 401)
        self.assertEqual(self.client.get(ROOT + "/session", headers=second).status_code, 200)
        self.assertEqual(self.client.delete(ROOT + "/sessions", headers=second).status_code, 200)
        self.assertEqual(self.client.get(ROOT + "/session", headers=second).status_code, 401)
        self.assertEqual(self.client.get(ROOT + "/session", headers=other).status_code, 200)
        self.query("UPDATE access_sessions SET expires_at=now()")
        self.assertEqual(self.client.get(ROOT + "/session", headers=other).status_code, 401)

    def test_owned_resources_and_admin_allowlist(self):
        login, tenant, owner = self.tenant()
        _, foreign, other = self.tenant()
        path, app_id, secret = self.register(owner)
        self.register(other)
        device, binding = uuid.uuid4(), uuid.uuid4()
        self.query("INSERT INTO access_devices(id,tenant_id) VALUES(%s,%s)", device, tenant)
        self.query("INSERT INTO access_bindings(id,tenant_id,device_id,application_id) VALUES(%s,%s,%s,%s)",
                   binding, tenant, device, path.split("/")[-1])
        for kind, rid in (("devices", device), ("bindings", binding), ("apps", path.split("/")[-1])):
            url = ROOT + "/" + kind
            self.assertIn(str(rid), self.client.get(url, headers=owner).text)
            self.assertNotIn(str(rid), self.client.get(url, headers=other).text)
            self.assertEqual(self.client.get(url + "/" + str(rid), headers=other).status_code, 404)
            self.assertEqual(self.client.get(url + "/" + str(rid), headers=owner).status_code, 200)
            self.assertEqual(self.client.get(url, auth=ADMIN).status_code, 401)
            self.assertEqual(self.client.get(url + "?tenant_id=" + tenant, headers=other).status_code, 422)
        self.assertNotIn(app_id, self.client.get(ROOT + "/apps", headers=other).text)
        for action, body in (("preflight", {}), ("credentials", dict(revision=1, app_secret=secret)),
                             ("state", dict(enabled=False, revision=1))):
            self.assertEqual(self.client.post(path + "/" + action, json=body, headers=other).status_code, 404)
        fake = dict(tenant_id=foreign, app_id="cli_verify_fake", app_secret=secret)
        response = self.client.post(ROOT + "/apps", json=fake, headers=owner)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(secret, response.text)
        self.assertEqual(self.client.get(ROOT + "/diagnostics", headers=other).json()["devices"], 0)
        self.assertEqual(self.client.get(ROOT + "/diagnostics", headers=owner).json()["bindings"], 1)
        self.assertEqual(self.client.get(ROOT + "/diagnostics", auth=ADMIN).status_code, 401)
        self.assertEqual(self.client.post(ROOT + "/admin/invitations", headers=owner, json={}).status_code, 401)
        self.assertEqual(self.client.post(ROOT + "/admin/invitations", auth=ADMIN, json={}).status_code, 403)
        for suffix in ("/health", "/invitations", "/quotas"):
            result = self.client.get(ROOT + "/admin" + suffix, **self.admin)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["cache-control"], "no-store")
            for value in (login, str(device), str(binding), app_id, secret, "mock-token-", PASSWORD):
                self.assertNotIn(value, result.text)
        for route in ("/", "/admin/overview", "/api/admin/users", "/api/status", "/api/v1/session",
                      "/api/v1/media/a/content", "/api/v1/messages/a", "/api/admin/diagnostics"):
            self.assertEqual(self.client.get(route, auth=ADMIN).status_code, 404)
        for route in ("/api/v1/events", "/api/v1/enrollments"):
            self.assertEqual(self.client.post(route, headers=owner, json={}).status_code, 404)
        self.assertEqual(self.client.put("/api/v1/events/a/media/1", headers=owner).status_code, 404)
        self.assertIsNone(self.query("SELECT to_regclass('w2f_messages') AS t")[0]["t"])
        self.assertEqual(self.client.post(ROOT + "/apps", headers=owner,
            json=dict(app_id="cli_verify_other", app_secret=secret)).status_code, 409)
        quotas = ROOT + "/admin/quotas/" + tenant
        self.assertEqual(self.client.put(quotas, json=dict(app_limit=2), **self.admin).status_code, 200)
        self.register(owner)
        with self.assertRaises(psycopg.IntegrityError):
            self.query("UPDATE access_bindings SET tenant_id=%s WHERE id=%s", foreign, binding)

    def test_rotation_disabled_wrong_key_and_no_legacy_fallback(self):
        _, _, one = self.tenant()
        _, _, two = self.tenant()
        path, app_id, secret = self.register(one)
        second, other_app, _ = self.register(two)
        first_id = path.split("/")[-1]
        def probe(url=path, headers=one):
            return self.client.post(url + "/preflight", json={}, headers=headers)
        def cipher():
            return self.query("SELECT secret_cipher FROM access_apps WHERE id=%s", first_id)[0]["secret_cipher"]
        stored = str(self.query("SELECT * FROM access_apps"))
        self.assertNotIn(secret, stored)
        self.assertNotIn(app_id, stored)
        self.assertNotIn(self.v1, stored)
        self.assertTrue(cipher().startswith("v1."))
        self.assertEqual(probe().json()["token"], "verified")
        self.assertEqual(probe(second, two).json()["token"], "verified")
        new_secret = "synthetic-rotated-secret"
        self.mock.apps[app_id] = new_secret
        response = self.client.post(path + "/credentials", headers=one,
                                    json=dict(revision=1, app_secret=new_secret))
        self.assertEqual(response.json()["revision"], 2)
        self.assertNotIn(new_secret, response.text)
        self.assertEqual(probe().json()["token"], "verified")
        self.assertEqual(self.mock.count_requests(path_prefix="/open-apis/auth", app_id=app_id), 2)
        self.assertEqual(self.mock.count_requests(path_prefix="/open-apis/auth", app_id=other_app), 1)
        self.assertEqual(self.client.post(path + "/state", headers=one,
                         json=dict(revision=1, enabled=False)).status_code, 409)
        self.assertEqual(self.client.post(path + "/state", headers=one,
                         json=dict(revision=2, enabled=False)).status_code, 200)
        with patch("pathlib.Path.read_text", side_effect=AssertionError("file fallback")):
            self.assertEqual(probe().status_code, 409)
        self.assertEqual(probe(second, two).json()["token"], "verified")
        self.assertEqual(self.client.post(path + "/state", headers=one,
                         json=dict(revision=3, enabled=True)).status_code, 200)
        self.keys.write_text(json.dumps(dict(active="v2", keys=dict(v2=key()))))
        with self.assertRaises(StoreError):
            self.store.rewrap()
        self.assertTrue(cipher().startswith("v1."))
        v2 = key()
        self.keys.write_text(json.dumps(dict(active="v2", keys=dict(v1=self.v1, v2=v2))))
        cmd = subprocess.run([sys.executable, "-m", "cloud.tenant_access", "rewrap"],
                             env=self.environment(), capture_output=True, text=True, timeout=15)
        self.assertEqual(cmd.returncode, 0)
        self.assertEqual(cmd.stdout.strip(), "rewrapped")
        self.assertNotIn(v2, cmd.stdout + cmd.stderr)
        self.assertTrue(cipher().startswith("v2."))
        self.keys.write_text(json.dumps(dict(active="v2", keys=dict(v2=v2))))
        self.assertEqual(probe().json()["token"], "verified")
        self.query("UPDATE access_apps SET secret_cipher=%s WHERE id=%s", cipher(), second.split("/")[-1])
        self.assertEqual(probe(second, two).status_code, 503)
        self.keys.unlink()
        self.assertEqual(probe().status_code, 503)
        with self.assertRaises(StoreError):
            create_app(self.settings)

    def test_five_probes_require_explicit_writes_and_valid_receipts(self):
        _, _, headers = self.tenant()
        path, app_id, secret = self.register(headers)
        def check(mode, write=True, **kw):
            self.mock.app_modes[app_id] = mode
            result = self.client.post(path + "/preflight", headers=headers,
                                      json=dict(email=EMAIL, confirm_side_effects=write, **kw))
            self.assertEqual(result.status_code, 200)
            for value in (EMAIL, "ou_probe", "mock-token-", secret, "oc_verify", "om_verify"):
                self.assertNotIn(value, result.text)
            return result.json()
        safe = check("success", False)
        self.assertEqual(safe, dict(token="verified", create_chat="requires_side_effects",
                                    add_member="requires_side_effects", message_and_resource="requires_side_effects",
                                    lookup_id="verified"))
        self.assertEqual(self.mock.count_requests(path_prefix="/open-apis/im", app_id=app_id), 0)
        self.assertEqual(set(check("success").values()), {"verified"})
        for route in ("images", "files", "messages", "chats/"):
            self.assertGreater(self.mock.count_requests(path_prefix="/open-apis/im/v1/" + route, app_id=app_id), 0)
        for mode, field in (("permission_batch_id", "lookup_id"), ("permission_create", "create_chat"),
                            ("permission_members", "add_member"), ("permission_media", "message_and_resource")):
            self.assertEqual(check(mode)[field], "permission_denied")
        self.assertEqual(check("auth_rejected")["token"], "rejected")
        self.assertEqual(check("auth_unavailable")["token"], "unavailable")
        self.mock.invalid_open_ids.add("ou_probe")
        self.addCleanup(self.mock.invalid_open_ids.clear)
        self.assertNotEqual(check("success")["add_member"], "verified")
        with patch("cloud.feishu.Feishu._request", side_effect=ValueError(secret)):
            result = self.client.post(path + "/preflight", headers=headers, json={})
            self.assertNotIn(secret, result.text)
            self.assertNotEqual(result.json().get("token"), "verified")

    def environment(self):
        (self.root / "admin").write_text(self.settings.admin_password)
        (self.root / "db").write_text(self.settings.database_password)
        return dict(W2F_CLOUD_ENVIRONMENT="v050-ci", W2F_CLOUD_DATA_DIR=str(self.root),
                    W2F_DATABASE_PASSWORD_FILE=str(self.root / "db"), W2F_DATABASE_HOST=str(self.root),
                    W2F_DATABASE_PORT=str(self.port), W2F_ADMIN_PASSWORD_FILE=str(self.root / "admin"),
                    W2F_MASTER_KEY_FILE=str(self.keys), W2F_FEISHU_BASE_URL=self.mock.base_url)

    def test_file_fallback_and_config(self):
        with patch.dict(os.environ, self.environment(), clear=True):
            self.assertEqual(Settings.from_env().binding_minutes, 1440)
            for value in ("0", "-1", "1441", "60.0", " 15", "none"):
                with patch.dict(os.environ, W2F_BINDING_MINUTES=value), self.assertRaises(ValueError):
                    Settings.from_env()
            with patch.dict(os.environ, W2F_BINDING_MINUTES="15"):
                self.assertEqual(Settings.from_env().binding_minutes, 15)
            with TestClient(create_app()) as client:
                self.assertEqual(client.get("/health/ready").status_code, 200)
            os.environ.pop("W2F_MASTER_KEY_FILE")
            with self.assertRaises((ValueError, StoreError)):
                create_app()
        with self.assertRaises(ValueError):
            create_app(replace(self.settings, feishu_base_url="https://open.feishu.cn"))
        with self.assertRaises(ValueError):
            create_app(replace(self.settings, environment="v050-selfhost"))
        for invalid in ("{}", "not-json", '{"active":"v1","keys":{"v1":"short"}}'):
            self.keys.write_text(invalid)
            with self.assertRaises(StoreError):
                create_app(self.settings)
        file = self.root / "synthetic-legacy"
        file.write_text(json.dumps(dict(cli_verify_old=dict(user_id="legacy", app_secret="synthetic-old-password"))))
        self.mock.apps["cli_verify_old"] = "synthetic-old-password"
        provider = lambda app, user: None
        old = Feishu("v040-ci", file, self.mock.base_url, credentials_provider=provider)
        self.assertTrue(old.token("cli_verify_old", "legacy"))
        new = Feishu("v050-ci", file, self.mock.base_url, credentials_provider=provider)
        with self.assertRaises(DeliveryError):
            new.token("cli_verify_old", "legacy")

    def test_ambiguous_receipts_and_logging(self):
        _, _, owner = self.tenant()
        path, app_id, secret = self.register(owner)
        def run():
            return self.client.post(path + "/preflight", headers=owner,
                                    json=dict(email=EMAIL, confirm_side_effects=True))
        self.mock.app_modes[app_id] = "create_missing_id"
        self.assertEqual(run().json()["create_chat"], "unconfirmed")
        self.mock.app_modes[app_id] = "success"
        original = Feishu._request
        for suffix, response, field, verdict in (
            ("/members?", dict(code=0), "add_member", "unconfirmed"),
            ("/messages?", dict(code=99991672, msg=secret), "message_and_resource", "permission_denied"),
            ("/messages?", dict(code=0, data={}), "message_and_resource", "unconfirmed"),
            ("/batch_get_id", dict(code=0, data=dict(user_list=[])), "lookup_id", "unconfirmed"),
            ("/internal", dict(code=0, tenant_access_token=" ", expire=300), "token", "unavailable"),
        ):
            def intercept(self, path, *args, **kwargs):
                if suffix in path:
                    return 200, response, {}
                return original(self, path, *args, **kwargs)
            with patch.object(Feishu, "_request", intercept), self.assertNoLogs(level="WARNING"):
                result = run()
                self.assertEqual(result.json()[field], verdict)
                self.assertNotIn(secret, result.text)
        with patch.object(Feishu, "_request", side_effect=RuntimeError(secret)), self.assertNoLogs(level="WARNING"):
            result = run()
            self.assertEqual(result.status_code, 503)
            self.assertNotIn(secret, result.text)

    def test_concurrent_quota_and_cross_tenant_app_claim(self):
        _, _, one = self.tenant()
        _, _, two = self.tenant()
        def create(index):
            return self.client.post(ROOT + "/apps", headers=one,
                json=dict(app_id=f"cli_verify_race_{index}", app_secret="synthetic-password")).status_code
        with ThreadPoolExecutor(4) as workers:
            statuses = list(workers.map(create, range(4)))
            self.assertEqual(sorted(statuses), [200, 409, 409, 409])
        self.assertEqual(len(self.query("SELECT id FROM access_apps")), 1)
        winner = "cli_verify_race_" + str(statuses.index(200))
        result = self.client.post(ROOT + "/apps", headers=two,
            json=dict(app_id=winner, app_secret="synthetic-password"))
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.client.get(ROOT + "/apps", headers=two).json(), [])

    def test_disable_waits_for_probe_without_blocking_other_tenants(self):
        _, _, one = self.tenant()
        _, _, two = self.tenant()
        path, app, _ = self.register(one)
        other_path, _, _ = self.register(two)
        original = Feishu._request
        entered, release = threading.Event(), threading.Event()

        def hold(transport, route, payload, *args, **kwargs):
            if payload and payload.get("app_id") == app:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError()
            return original(transport, route, payload, *args, **kwargs)

        def probe():
            return self.client.post(path + "/preflight", headers=one, json={})

        with patch.object(Feishu, "_request", hold), ThreadPoolExecutor(2) as workers:
            first = workers.submit(probe)
            try:
                self.assertTrue(entered.wait(3))
                change = workers.submit(self.client.post, path + "/state", headers=one,
                                        json=dict(enabled=False, revision=1))
                second = self.client.post(other_path + "/preflight", headers=two, json={})
                self.assertEqual(second.json()["token"], "verified")
                self.assertFalse(change.done())
            finally:
                release.set()
            self.assertEqual(first.result().json()["token"], "verified")
            self.assertFalse(change.result().json()["enabled"])
        self.assertEqual(probe().status_code, 409)
        self.assertEqual(self.mock.count_requests(path_prefix="/open-apis/auth", app_id=app), 1)

    def test_tenant_ready_identifies_relay_protocol(self):
        response = self.client.get("/health/ready")
        self.assertEqual(response.json(), dict(status="ok", api="/api/v05", protocol="relay-v1/snapshot-check-v1"))
        self.assertEqual(response.headers["X-W2F-Relay"], response.json()["protocol"])

    def test_mode_fences_and_legacy_cipher(self):
        self.assertEqual(self.client.get("/health/ready").status_code, 200)
        legacy = replace(self.settings, environment="v040-ci", master_key_file=None)
        with self.assertRaises(StoreError):
            Store(legacy).migrate()
        self.assertIsNone(self.query("SELECT to_regclass('w2f_schema') AS t")[0]["t"])
        cipher = Applications(Store(legacy)).cipher
        sample = cipher.encrypt(b"synthetic-v040-secret")
        self.assertEqual(Applications(Store(legacy)).cipher.decrypt(sample), b"synthetic-v040-secret")
        with self.assertRaises(StoreError):
            Store(self.settings).migrate()
        with patch.dict(os.environ, {"W2F_CLOUD_ENVIRONMENT": "v050-selfhost"}, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env(role="sender")


class LegacyCompatibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root, cls.port = start_cluster(cls)

    def test_legacy_database_not_migrated_or_read_by_new_mode(self):
        from cloud.tenant_access import TenantAccessStore
        legacy = Settings("v040-ci", "fixture", self.root, *ADMIN, "synthetic-database-password",
                          str(self.root), self.port)
        store = Store(legacy)
        store.migrate()
        owner = str(uuid.uuid4())
        with store.connection() as db:
            db.execute("INSERT INTO w2f_users(id) VALUES(%s)", (owner,))
        app_id = "cli_verify_legacy"
        secret = "synthetic-preserved-legacy"
        Applications(store).create(owner, str(uuid.uuid4()), app_id, secret, "fixture", "fixture")
        keys = self.root / "keys.json"
        keys.write_text(json.dumps(dict(active="v1", keys=dict(v1=key()))))
        new = replace(legacy, environment="v050-ci", master_key_file=keys)
        with self.assertRaises(StoreError):
            TenantAccessStore(new).migrate()
        with store.connection() as db:
            self.assertIsNone(db.execute("SELECT to_regclass('access_schema') AS t").fetchone()["t"])
        store.migrate()
        self.assertEqual(Applications(store).credential(app_id, owner)["app_secret"], secret)
        with self.assertRaises(DeliveryError):
            Applications(store).credential(app_id, str(uuid.uuid4()))
