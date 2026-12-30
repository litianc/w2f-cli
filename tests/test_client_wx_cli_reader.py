"""Exercise the installed adapter boundary and the client's durable cursor together."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from client.collector import Collector
from tests.client_fixture import make_reader
from tests.test_wx_cli_reader import FAKE, GROUP, ROOT, message


class WxCliCollection(unittest.TestCase):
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
            with patch.dict(os.environ, HOME=str(root), PATH=str(root), W2F_READERD_RUNTIME="",
                            XDG_CONFIG_HOME=str(root), XDG_CACHE_HOME=str(root), WX_CLI_BIN=str(fake)):
                if os.name == "nt":
                    entry, env = make_reader(root, f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                                            "from integrations.wx_cli_reader import main\nsys.exit(main())")
                    os.environ["CLIENT_TEST_PYTHON"] = env["CLIENT_TEST_PYTHON"]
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
