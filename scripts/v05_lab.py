"""Ephemeral, socket-only PostgreSQL, synthetic ordered reader and private TLS processes."""
from contextlib import contextmanager, ExitStack
import io
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
import tarfile
import time
import uuid

import httpx

from client import pairing
from client.upload import prepare_endpoint
from cloud.app import Settings
from cloud.applications import Applications
from cloud.delivery import Delivery
from cloud.runtime import certificate_files, write_private
from cloud.store import LEGACY_READY, Store
from cloud.tests._feishu_mock import FeishuMockServer
from cloud.tests._isolated_postgres import start_cluster
from cloud.tests.test_tenant_access import key
from cloud.tests.test_tenant_relay import READER
from scripts.v05_snapshot import connect, device_material, inventory, require, upgrade

ROOT = Path(__file__).resolve().parents[1]
LEGACY = "9a8b6b6f58eaa976d869f388b692ff5e7ab7372a"

# Only relocate the historical container-global heartbeat into the private HOME.
SENDER = """
from cloud import sender
from pathlib import Path
sender.HEARTBEAT = Path.home() / "heartbeat"
raise SystemExit(sender.main())
"""
SERVER = """
import os, socket, sys, uvicorn
from cloud.app import create_app
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pathlib import Path
sock = socket.socket(fileno=int(sys.argv[1]))
tls = Path.home() / 'tls'
mode = sys.argv[2]
app = create_app() if mode == 'api' else FastAPI()
if mode != 'api':
    @app.get('/health/ready')
    def wrong():
        if mode == 'missing':
            return JSONResponse({}, status_code=404)
        protocol = 'relay-v1/snapshot-check-v1'
        body = dict(status='ok', api='/api/v05', protocol=protocol)
        if mode == 'version':
            body['protocol'] = 'incompatible'
        return JSONResponse(body, headers={} if mode == 'header' else {'X-W2F-Relay': protocol})
@app.middleware("http")
async def observe(request, call_next):
    with (Path.home() / 'paths').open('a') as sink:
        print(request.method, request.url.path, int('authorization' in request.headers), file=sink)
    return await call_next(request)
uvicorn.Server(uvicorn.Config(app, ssl_keyfile=str(tls/'server.key'), ssl_certfile=str(tls/'server.crt'),
    access_log=False, proxy_headers=False, log_level='warning', timeout_graceful_shutdown=2)).run(sockets=[sock])
"""


def uid():
    return str(uuid.uuid4())


def legacy_gate(settings):
    with connect(settings, readonly=True) as db:
        require(not db.execute("SELECT to_regclass('public.access_schema') AS t").fetchone()["t"]
                and db.execute(LEGACY_READY).fetchone(), "incompatible_database")


class Lab(ExitStack):
    def addClassCleanup(self, fn, *args):
        self.callback(fn, *args)

    def setup(self, group):
        require(not any(k.startswith(("PG", "W2F_")) for k in os.environ if k != "W2F_CONSOLE_E2E"),
                "unsafe_environment")
        self.root, port = start_cluster(self)
        # Both service versions reject a data directory equal to HOME.
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.mock = FeishuMockServer().start()
        self.callback(self.mock.stop)
        self.logs = []
        self.mark = secrets.token_hex(20)
        self.private = [self.mark, "mock-token-"]
        self.old = self.settings(self.root, port)
        if group != "restore":
            self.new = self.settings(*start_cluster(self), tenant=True)
            self.password = secrets.token_urlsafe(32)
            self.private.append(self.password)
        self.history = self.root / "historical"
        self.history.mkdir()
        archive = subprocess.check_output(["git", "archive", LEGACY, "client", "cloud", "w2f_protocol"],
                                          cwd=ROOT, stderr=subprocess.PIPE,
                                          env=dict(self.env(), GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file"))
        with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
            tree.extractall(self.history, filter="data")
        require(not self.snapshot(self.old), "nonempty_fixture")
        self.command(self.history, "-c", "from cloud.app import Settings; from cloud.store import Store; "
                     "Store(Settings.from_env()).migrate()", settings=self.old)
        self.store = Store(self.old)
        certificate_files(self.home, "127.0.0.1")
        self.ca = self.home / "pki/ca.crt"
        self.listener = self.enter_context(socket.socket())
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.url = f"https://127.0.0.1:{self.listener.getsockname()[1]}"
        self.http = self.enter_context(httpx.Client(base_url=self.url, trust_env=False, timeout=10, headers={"Connection": "close"},
                                      verify=ssl.create_default_context(cafile=str(self.ca))))
        self.reader = self.root / "reader"
        self.reader.write_text(f"#!{sys.executable}\n" + READER)
        self.reader.chmod(0o700)
        self.source = dict(account="fixture", groups=["fixture@chatroom"], name="n", nickname="n", rows=[])
        self.append(0)
        self.legacy = self.root / "legacy"
        self.tenant = self.root / "tenant"
        self.seed(group)

    def settings(self, root, port, tenant=False):
        db, admin = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.private.extend([db, admin])
        for name, value in (("database", db), ("admin", admin)):
            write_private(root / name, value.encode())
        path = None
        if tenant:
            self.master = key()
            self.private.append(self.master)
            path = root / "ring"
            write_private(path, json.dumps(dict(active="v2", keys=dict(v2=self.master))).encode())
        return Settings("v050-ci" if tenant else "v040-ci", "drill", root, "admin", admin, db,
                        str(root), port, master_key_file=path, feishu_base_url=self.mock.base_url)

    def env(self, settings=None):
        env = dict(HOME=str(self.home), TMPDIR=str(self.root), PATH=os.defpath, PYTHONUTF8="1")
        if settings:
            path = settings.data_dir
            env.update(W2F_CLOUD_ENVIRONMENT=settings.environment, W2F_CLOUD_DATA_DIR=str(path),
                       W2F_ADMIN_PASSWORD_FILE=str(path / "admin"), W2F_DATABASE_PASSWORD_FILE=str(path / "database"),
                       W2F_DATABASE_HOST=str(path), W2F_DATABASE_PORT=str(settings.database_port),
                       W2F_FEISHU_BASE_URL=self.mock.base_url, W2F_RELEASE=LEGACY if settings is self.old else "slice-f")
            if settings.tenant_mode:
                env.update(W2F_MASTER_KEY_FILE=str(path / "ring"))
            else:
                env.update(W2F_FEISHU_CREDENTIALS_FILE=str(path / "absent"))
        return env

    def command(self, cwd, *args, settings=None, rc=0):
        if settings is self.old and SENDER in args:
            legacy_gate(settings)
        result = subprocess.run([sys.executable, *args], env=self.env(settings), cwd=cwd,
                                capture_output=True, timeout=30)
        self.logs.extend((result.stdout, result.stderr))
        require(result.returncode == rc, "child_failed")
        return result

    def cli(self, *args, modern=False, compat=False, rc=0, state=None):
        raw = self.command(ROOT if modern or compat else self.history, "-m", "client", "--state-dir",
                           state or (self.tenant if modern else self.legacy), *args, rc=rc)
        return json.loads(raw.stdout)

    @contextmanager
    def process(self, settings, *, sender=False, mode="api", expected=200):
        if settings is self.old:
            # Historical images know nothing about access_schema. Guard them externally.
            legacy_gate(settings)
        args = [SENDER] if sender else [SERVER, str(self.listener.fileno()), mode]
        with (self.root / "process.log").open("ab") as log:
            proc = subprocess.Popen([sys.executable, "-c", *args], stdout=log, stderr=log,
                                    env=self.env(settings), cwd=self.history if settings is self.old else ROOT,
                                    pass_fds=() if sender else (self.listener.fileno(),))
            try:
                if sender:
                    deadline = time.monotonic() + 10
                    while not (self.home / "heartbeat").exists():
                        require(proc.poll() is None and time.monotonic() < deadline, "sender_unavailable")
                        time.sleep(.05)
                else:
                    ready = self.http.get("/health/ready")
                    require(ready.status_code == (404 if mode == "missing" else expected), "not_ready")
                    (self.home / "paths").write_text("")
                yield
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    raise

    def append(self, n):
        rows = self.source["rows"]
        for i in range(len(rows)+1, n+1):
            rows.append(dict(local_id=i, server_id=str(i+100), create_time=i, local_type=1,
                             kind_name="text", text=f"{self.mark}/{i}"))
        (self.root / "input").write_text(json.dumps(self.source))

    def seed(self, group):
        device = self.cli("init", "--reader", self.reader, "--account", self.source["account"])["device_id"]
        talker = self.source["groups"][0]
        stream = self.cli("enable", "--talker", talker)["id"]
        self.owner, self.binding, self.app = uid(), uid(), uid()
        self.app_id, self.chat = "cli_verify_" + uuid.uuid4().hex, "oc_" + uuid.uuid4().hex
        self.secret = "synthetic-" + secrets.token_hex(24)
        self.private.append(self.secret)
        self.mock.apps[self.app_id] = self.secret
        self.mock.chats[self.app_id] = {self.chat: dict(chat_id=self.chat, name="drill")}
        self.device = uuid.UUID(device)
        credentials = self.store.provision(dict(user_id=self.owner, device_id=device,
            source_account=self.source["account"], bindings=[dict(id=self.binding, stream_id=stream, talker=talker)]))
        self.private.append(credentials["token"])
        write_private(self.root / "credentials", json.dumps(credentials).encode())
        self.cli("connect", "--credentials-file", self.root / "credentials", "--url", self.url, "--ca-file", self.ca)
        Applications(self.store).create(self.owner, self.app, self.app_id, self.secret, "drill", "fixture")
        self.delivery = Delivery(self.store)
        self.delivery.configure(self.binding, self.app_id, self.chat)
        self.delivery.resume(self.binding)
        self.material = {self.device: device_material()}
        if group == "upgrade":
            second = uid()
            self.store.provision(dict(user_id=self.owner, device_id=second, source_account="other",
                bindings=[dict(id=uid(), stream_id=uid(), talker="other@chatroom")]))
            self.store.disable("device", second)
            self.material[uuid.UUID(second)] = device_material()
            with self.store.connection() as db:
                db.execute("UPDATE w2f_bindings SET target_chat_id=%s,target_app_id=%s,enabled=false WHERE device_id=%s",
                           (self.chat, self.app_id, second))
        for data in self.material.values():
            self.private.extend((data["token"], data["local_key"]))

    def upload(self, n):
        self.append(n)
        self.cli("collect")
        require(self.cli("upload")["pending_count"] == 0, "upload_failed")

    def sender_health(self):
        return self.command(self.history, "-c", SENDER, "--health", settings=self.old).returncode

    def deliver(self, count):
        for _ in range(count):
            output = self.command(self.history, "-c", SENDER, "--once", settings=self.old)
            require(json.loads(output.stdout)["results"][0]["outcome"] == "sent", "send_failed")

    def migrate(self, **overrides):
        return upgrade(overrides.get("source", self.old), overrides.get("target", self.new),
                       "fixture", self.password, self.material)

    def install_device(self, reader=None):
        state = self.material[self.device]
        self.tenant.mkdir(mode=0o700)
        endpoint = prepare_endpoint(self.tenant, self.url, self.ca)
        pairing.save(self.tenant / "pairing.json", dict(state, **endpoint, reader=str(reader or self.reader),
            account_ref=pairing.reference(state, "account", self.source["account"]), device_id=str(self.device),
            sources=[pairing.reference(state, "group", self.source["groups"][0])], bindings=[], pending_sources=False))

    def snapshot(self, settings):
        with connect(settings, readonly=True) as db:
            return inventory(db)

    def verify_log(self, data):
        require(not any(v.encode() in data for v in self.private), "unsafe_output")

    def scan(self):
        paths = [self.root / "process.log", self.root / "postgres.log"]
        if hasattr(self, "new"):
            paths.append(self.new.data_dir / "postgres.log")
        for data in self.logs + [p.read_bytes() for p in paths if p.exists()]:
            self.verify_log(data)
