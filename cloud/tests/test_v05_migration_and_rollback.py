"""Slice F. All external processes and databases belong to these tests."""
from contextlib import redirect_stdout, redirect_stderr
import io
import secrets
from unittest.mock import patch
import unittest

from fastapi.testclient import TestClient
from cloud.app import Settings, create_app
from cloud.store import Store, StoreError
from cloud.tests._isolated_postgres import start_cluster


class Offline(unittest.TestCase):
    def test_sf07_failures_never_echo_untrusted_details(self):
        from scripts.drill_v05_migration import main
        from scripts.v05_lab import Lab
        sentinel = secrets.token_hex(32)
        output = io.StringIO()
        with patch("scripts.drill_v05_migration.run", side_effect=ValueError(sentinel)), \
                redirect_stdout(output), redirect_stderr(output):
            self.assertEqual(main(["upgrade"]), 1)
            self.assertEqual(main([sentinel]), 2)
        self.assertFalse(sentinel in output.getvalue())
        lab = Lab()
        lab.private = [sentinel]
        with self.assertRaisesRegex(StoreError, "unsafe_output"):
            lab.verify_log(sentinel.encode())

    def test_sf08_forbidden_input_no_connections(self):
        from scripts.v05_snapshot import validate
        from scripts.drill_v05_migration import main
        with patch("psycopg.connect") as pg, patch("socket.socket.connect") as sock:
            for value in ("120.133.41.177", "/tmp/.v040-live", "/tmp/w2f-pg-synthetic/../.v040-live",
                          "localhost", "postgresql://example.invalid", "/tmp", "/"):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(main([value]), 2)
                with self.assertRaises(ValueError):
                    validate(value, 30000)
            pg.assert_not_called()
            sock.assert_not_called()

    def test_sf03_mismatched_version_blocks_health_and_business(self):
        root, port = start_cluster(self)
        settings = Settings("v040-ci", "test", root, "admin", "dummy", "dummy", str(root), port)
        store = Store(settings)
        store.migrate()
        with store.connection() as db:
            db.execute("UPDATE w2f_schema SET version=99")
        with TestClient(create_app(settings)) as http:
            self.assertEqual(http.get("/health/ready").status_code, 503)
            self.assertEqual(http.get("/api/v1/session", headers={"Authorization":"Bearer "+"a"*43}).status_code, 503)


class Acceptance(unittest.TestCase):
    def run_group(self, group):
        from scripts.drill_v05_migration import run
        report = run(group)
        self.assertTrue(report["clean"])
        return report

    def test_sf01_sf02_upgrade(self):
        # Exercise Linux-style canonical paths even when /tmp is a symlink.
        def canonical_cluster(case):
            root, port = start_cluster(case)
            return root.resolve(), port

        with patch("scripts.v05_lab.start_cluster", side_effect=canonical_cluster):
            row = self.run_group("upgrade")
        self.assertEqual(row["imported"], [1, 0])
        self.assertEqual(row["delivered"], 1)
        self.assertEqual(row["aad_rejected"], 2)

    def test_sf03_sf04_guards(self):
        row = self.run_group("guards")
        self.assertEqual(row["wrong_db"], [503, 503])
        self.assertEqual(row["outbound"], 0)
        self.assertEqual(row["unchanged_queues"], 2)

    def test_sf05_rollback(self):
        row = self.run_group("rollback")
        self.assertEqual(row["health"], 0)
        self.assertEqual(row["delivered"], 2)

    def test_sf06_restore(self):
        row = self.run_group("restore")
        self.assertEqual(row["attempts"], list(range(1, 19)))
        self.assertEqual(row["pending_recovered"], 1)
        self.assertEqual(row["unknown_retried"], 0)
