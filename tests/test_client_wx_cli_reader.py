"""Exercise the installed adapter boundary with the collector and device CLI."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from client import pairing
from client.__main__ import main
from client.collector import Collector
from client.device_state import atomic_write, locked
from integrations import readerd_client as rpc
from tests.client_fixture import make_reader
from tests.test_client_device_https import tls
from tests.test_wx_cli_reader import FAKE, GROUP, ROOT, SECRET, isolated_env, message, pairing_fixture
from w2f_protocol.relay import API_PREFIX, PROTOCOL


class WxCliPairing(unittest.TestCase):
    def test_pair_blocks_incomplete_proofs_then_sends_only_digests(self):
        tmp = tempfile.TemporaryDirectory(prefix="wx pair ")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        inputs, state = root / "inputs", root / "state"
        fake = root / "offline wechat-cli.py"
        fake.write_text(FAKE, encoding="utf-8")
        env = isolated_env(root, fake)
        if os.name == "nt":
            entry, extra = make_reader(root, f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                                      "from integrations.wx_cli_reader import main\nsys.exit(main())")
            env["CLIENT_TEST_PYTHON"] = extra["CLIENT_TEST_PYTHON"]
        else:
            entry = root / "wx_cli_reader.sh"
            subprocess.run([sys.executable, str(ROOT / "scripts" / "install_wx_cli_reader.py"),
                            "--output", str(entry)], env=env, capture_output=True, check=True)
        ticket = dict(pairing_id=str(uuid.uuid4()), code="000042")
        with locked(inputs, create=True):
            tls(inputs)
            atomic_write(inputs / "ticket", json.dumps(ticket).encode())
            atomic_write(inputs / "consent", json.dumps([GROUP]).encode())
        origin = "https://tenant.invalid"
        received = []
        device = dict(device_id=str(uuid.uuid4()), pairing_id=ticket["pairing_id"], bindings=[],
                      expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat())

        def exchange(ca, req):
            self.assertEqual(ca, (inputs / "cert.pem").read_bytes())
            if req.full_url == origin + "/health/ready":
                self.assertIsNone(req.data)
                self.assertFalse(req.has_header("Authorization"))
                return dict(status="ok", api=API_PREFIX, protocol=PROTOCOL)
            received.append((req.method, req.full_url, json.loads(req.data)))
            return device

        def cli(fixture, *args, rc=0):
            (root / "fixture").write_text(json.dumps(fixture), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            argv = ["client", "--state-dir", str(state), *map(str, args)]
            with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", argv), \
                    patch.object(pairing, "exchange", exchange), redirect_stdout(out), redirect_stderr(err):
                result = main()
            self.assertEqual(result, rc, out.getvalue())
            self.assertFalse(err.getvalue())
            for value in (SECRET, "synthetic-account", GROUP, "private-contact", "chat-body", str(root)):
                self.assertNotIn(value, out.getvalue() + repr(received))
            return json.loads(out.getvalue())

        args = ("pair", "--reader", entry, "--url", origin, "--ca-file", inputs / "cert.pem",
                "--code-file", inputs / "ticket")
        stock = pairing_fixture()
        del stock["status"]["w2f_pairing_v1"]
        truncated = dict(pairing_fixture(), mutate="contacts", remove=["total"])
        for fixture in (stock, truncated):
            self.assertEqual(cli(fixture, *args, rc=1)["error"]["code"], "reader_unavailable")
            self.assertFalse(received)
            self.assertFalse((state / "pairing.json").exists())
            self.assertFalse((state / "device.key").exists())
        good = pairing_fixture(500)
        self.assertEqual(cli(good, *args)["device_id"], device["device_id"])
        saved = pairing.load(state / "pairing.json")
        account = pairing.reference(saved, "account", "synthetic-account")
        self.assertEqual(received, [("POST", origin + API_PREFIX + "/pair", dict(ticket, account_ref=account))])
        source = pairing.reference(saved, "group", GROUP)
        consent = ("pair-sources", "--consent-file", inputs / "consent")
        self.assertEqual(cli(good, *consent)["sources"], [source])
        self.assertEqual(received[-1], ("PUT", origin + API_PREFIX + "/device/sources",
                                        dict(account_ref=account, sources=[source])))
        self.assertEqual(cli(truncated, "pair-status", rc=1)["error"]["code"], "reader_unavailable")
        self.assertEqual(len(received), 2)
        self.assertEqual(pairing.load(state / "pairing.json")["sources"], [source])


class WxCliCollection(unittest.TestCase):
    def test_macos_reader_selection_never_redirects_wx_cli(self):
        with tempfile.TemporaryDirectory(prefix="reader routing ") as directory:
            root = Path(directory).resolve()
            runtime = root / "other-account"
            runtime.mkdir()
            with patch.dict(os.environ, HOME=str(root), PATH=str(root), XDG_CONFIG_HOME=str(root),
                            XDG_CACHE_HOME=str(root), WX_CLI_BIN=str(root / "disabled"),
                            W2F_READERD_RUNTIME=str(runtime)), patch.object(rpc, "sys", platform="darwin"):
                custom = root / "custom reader.exe"
                subprocess.run([sys.executable, str(ROOT / "scripts" / "install_wx_cli_reader.py"),
                                "--output", str(custom)], capture_output=True, check=True)
                standard = root / "reader.sh"
                standard.write_bytes(b"#!/bin/sh\nexit 1\n")
                standard.chmod(0o700)
                binary = root / "binary"
                binary.write_bytes(b"\xff\x00\nother\n# w2f wx-cli reader\n")
                binary.chmod(0o700)
                self.assertEqual(rpc.native(binary).path, runtime / "reader.sock")
                for value in (str(runtime), ""):
                    os.environ["W2F_READERD_RUNTIME"] = value
                    for choice in ("wx_cli_reader.sh", "WX-CLI", "wechat-cli", "other-WeChat-CLI.sh",
                                   "prefix_WX_CLI_READER", "wda-reader", custom, custom.name):
                        with self.subTest(choice=choice, runtime=bool(value)):
                            self.assertIsNone(rpc.native(choice))
                    for reader in ("rion-wechat-cli", standard):
                        self.assertIsInstance(rpc.native(reader), rpc.Client)
                    previous = Path.cwd()
                    try:
                        os.chdir(runtime)
                        self.assertIsNone(rpc.native(Path("..") / custom.name))
                    finally:
                        os.chdir(previous)
                # Even a name which normally permits the default daemon must
                # respect the shim's explicit marker without an override.
                custom.replace(standard)
                self.assertIsNone(rpc.native(standard))

    def test_macos_marker_probe_only_reads_executable_regular_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            known = root / "renamed"
            known.write_bytes(b"# w2f wx-cli reader\n\xff")
            known.chmod(0o700)
            with patch.dict(os.environ, PATH=str(root), HOME=str(root), W2F_READERD_RUNTIME=str(root)), \
                    patch.object(rpc, "sys", platform="darwin"), patch("subprocess.Popen") as launch:
                with patch("os.read", wraps=os.read) as read:
                    self.assertIsNone(rpc.native(known))
                    self.assertLessEqual(read.call_args.args[1], 4096)
                if hasattr(os, "mkfifo"):
                    known.chmod(0o600)
                    pipe = root / "pipe"
                    os.mkfifo(pipe, 0o700)
                    with patch("os.open", side_effect=AssertionError("not an executable regular file")):
                        self.assertIsInstance(rpc.native(known), rpc.Client)
                        self.assertIsInstance(rpc.native(pipe), rpc.Client)
                launch.assert_not_called()

    def test_source_gap_freezes_queue_and_recovery_keeps_chronological_order(self):
        with tempfile.TemporaryDirectory(prefix="wx collector ") as directory:
            root = Path(directory).resolve()
            fake = root / "offline wechat-cli.py"
            fake.write_text(FAKE, encoding="utf-8")
            fixture = root / "fixture"

            def source(*rows):
                fixture.write_text(json.dumps({"rows": rows}), encoding="utf-8")

            # Keep every CLI invocation inside this fixture, including lookups
            # after a restart and in environments with an existing daemon.
            runtime = root / "other-account"
            runtime.mkdir()
            with patch.dict(os.environ, HOME=str(root), PATH=str(root), W2F_READERD_RUNTIME=str(runtime),
                            XDG_CONFIG_HOME=str(root), XDG_CACHE_HOME=str(root), WX_CLI_BIN=str(fake)), \
                    patch.object(rpc, "sys", platform="darwin"), \
                    patch.object(rpc.Client, "connect", side_effect=rpc.Unavailable) as connect:
                if os.name == "nt":
                    entry, env = make_reader(root, f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                                            "from integrations.wx_cli_reader import main\nsys.exit(main())")
                    os.environ["CLIENT_TEST_PYTHON"] = env["CLIENT_TEST_PYTHON"]
                    entry = entry.rename(root / "wx_cli_reader.cmd")
                else:
                    entry = root / "reader shim"
                    subprocess.run([sys.executable, str(ROOT / "scripts" / "install_wx_cli_reader.py"),
                                    "--output", str(entry)], capture_output=True, check=True)
                state = root / "client"
                client = Collector(state)
                client.initialize(entry, "synthetic-account", page_size=1)
                source(message(1))
                self.assertEqual(client.enable(GROUP)["read_cursor"], 1)

                new = [message(10, 30), message(11, 20), message(12, 30)]
                source(*new)
                blocked = client.collect()["streams"][0]
                self.assertEqual(blocked["error_code"], "source_gap")
                self.assertEqual((blocked["read_cursor"], blocked["captured_cursor"]), (1, 1))
                self.assertEqual(client.pending()["events"], [])

                source(message(1), *new)
                client = Collector(state)
                recovered = client.collect()["streams"][0]
                self.assertIsNone(recovered["error_code"])
                self.assertEqual((recovered["read_cursor"], recovered["captured_cursor"]), (12, 12))
                events = client.pending()["events"]
                self.assertEqual([e["message"]["local_id"] for e in events], [11, 10, 12])
                restarted = Collector(state)
                restarted.collect()
                self.assertEqual(restarted.pending()["events"], events)
                calls = [json.loads(line)[0] for line in (root / "calls").read_text().splitlines()]
                self.assertIn("history", calls)
                self.assertIn("timeline", calls)
                connect.assert_not_called()
                self.assertIsNone(rpc.native(entry))
