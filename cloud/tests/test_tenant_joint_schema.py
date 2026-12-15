"""Both independent schema histories must converge before serving clients."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

from fastapi.testclient import TestClient

from cloud import tenant_access, tenant_media, tenant_pairing, tenant_relay, tenant_schedule
from cloud.app import Settings, create_app
from cloud.tests._feishu_mock import FeishuMockServer
from cloud.tests._isolated_postgres import start_cluster
from cloud.tests.test_tenant_access import ADMIN, ROOT, key
from w2f_protocol.relay import HEADER, PROTOCOL
from w2f_protocol.relay_media import PATH


class Schema(unittest.TestCase):
    def test_empty(self):
        self.upgrade("empty")

    def test_original_v4(self):
        self.upgrade("v4")

    def test_console_v4(self):
        self.upgrade("P1")

    def test_media_v5(self):
        self.upgrade("E")

    def upgrade(self, origin):
        root, port = start_cluster(self)
        mock = FeishuMockServer().start()
        self.addCleanup(mock.stop)
        keys = root / "keys.json"
        keys.write_text(json.dumps(dict(active="v1", keys=dict(v1=key()))))
        settings = Settings("v050-ci", "fixture", root, *ADMIN, "synthetic-database-password",
                            str(root), port, master_key_file=keys, feishu_base_url=mock.base_url)
        store = tenant_access.TenantAccessStore(settings)
        client = TestClient(create_app(settings))
        self.addCleanup(client.close)
        if origin != "empty":
            with store.connection() as db:
                for ddl in (tenant_access.SCHEMA, tenant_pairing.MIGRATION, tenant_relay.MIGRATION,
                            tenant_schedule.MIGRATION):
                    db.execute(ddl)
                invite, owner, app, device, binding = (uuid.uuid4() for _ in range(5))
                db.execute("INSERT INTO access_invitations(id,code_hash,expires_at) VALUES(%s,'fixture',now())", (invite,))
                db.execute("""INSERT INTO access_tenants(id,invitation_id,login_hash,salt,password_hash)
                    VALUES(%s,%s,'fixture','fixture','fixture')""", (owner, invite))
                db.execute("""INSERT INTO access_apps(id,tenant_id,app_hash,masked_app_id,secret_cipher)
                    VALUES(%s,%s,'fixture','masked','fixture')""", (app, owner))
                db.execute("""INSERT INTO access_devices(id,tenant_id,enabled,expires_at)
                    VALUES(%s,%s,true,now()+interval '1 day')""", (device, owner))
                expiry = db.execute("""INSERT INTO access_bindings
                    (id,tenant_id,device_id,application_id,enabled,expires_at)
                    VALUES(%s,%s,%s,%s,true,now()+interval '1 minute') RETURNING expires_at""",
                    (binding, owner, device, app)).fetchone()["expires_at"]
                if origin == "P1":
                    db.execute("ALTER TABLE access_devices ADD COLUMN last_seen_at timestamptz")
                    db.execute("ALTER TABLE access_bindings ADD COLUMN paused boolean NOT NULL DEFAULT false")
                    db.execute("UPDATE access_bindings SET paused=true")
                    db.execute("UPDATE access_devices SET last_seen_at=%s", (expiry,))
                if origin == "E":
                    db.execute(tenant_media.MIGRATION)
                    db.execute("""INSERT INTO access_relay_media
                        (tenant_id,binding_id,event,media_kind,target_hash,expires,state,message_id)
                        VALUES(%s,%s,'fixture','image','fixture',0,'delivered','om_synthetic')""", (owner, binding))
        self.assertEqual(client.get("/health/ready").status_code, 503)
        for _ in range(2):
            store.migrate()
            with store.connection() as db:
                self.assertEqual(db.execute("SELECT version FROM access_schema").fetchall(), [dict(version=5)])
                self.assertEqual(db.execute("SELECT message_id FROM access_relay_media").fetchall(),
                                 [dict(message_id="om_synthetic")] if origin == "E" else [])
                if origin != "empty":
                    row, = db.execute("""SELECT b.id,b.enabled,b.paused,b.expires_at,d.last_seen_at FROM
                        access_bindings b JOIN access_devices d ON b.device_id=d.id""").fetchall()
                    self.assertEqual(row, dict(id=binding, enabled=True, paused=origin == "P1", expires_at=expiry,
                                               last_seen_at=expiry if origin == "P1" else None))
            response = client.get("/health/ready")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), dict(status="ok", api=ROOT, protocol=PROTOCOL))
            self.assertEqual(response.headers[HEADER], PROTOCOL)
        for route in ("/console", "/console/admin", "/console/console.js", "/console/console.css"):
            self.assertEqual(client.get(route).status_code, 200)
        self.assertEqual(client.get(ROOT+"/delivery").status_code, 401)
        self.assertEqual(client.post(PATH, json={}).status_code, 415)
        self.assertEqual(client.post(PATH, content=b"x"*9000,
                                     headers={"Content-Type":"application/octet-stream"}).status_code, 401)
        self.assertEqual(client.post(PATH+"/status", json={"x":"x"*9000}).status_code, 413)


class Package(unittest.TestCase):
    def test_cloud_copy_manifest_and_imports_without_checkout(self):
        # Static context and Python import proof, independent of Docker daemon availability.
        repo = Path(__file__).resolve().parents[2]
        docker = (repo/"cloud/Dockerfile").read_text().splitlines()
        rules = (repo/".dockerignore").read_text().splitlines()
        self.assertEqual(rules[0], "**")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for package in ("cloud", "w2f_protocol"):
                self.assertIn(f"!{package}/*.py", rules)
                self.assertIn(f"COPY {package}/*.py /app/{package}/", docker)
                (root/package).mkdir()
                for path in (repo/package).glob("*.py"):
                    shutil.copyfile(path, root/package/path.name)
            self.assertIn("COPY cloud/console/ /app/cloud/console/", docker)
            (root/"cloud/console").mkdir()
            for name in ("index.html", "console.js", "console.css"):
                asset = "cloud/console/" + name
                self.assertIn("!" + asset, rules)
                shutil.copyfile(repo/asset, root/asset)
            subprocess.run([sys.executable, "-I", "-c", """
import sys, pathlib
sys.path.insert(0, '.')
from cloud import server, tenant_api, tenant_console, tenant_media
from w2f_protocol import relay_media
for module in (tenant_api, tenant_console, tenant_media, relay_media):
    assert pathlib.Path(module.__file__).resolve().is_relative_to(pathlib.Path.cwd())
"""], cwd=root, check=True, timeout=20)
