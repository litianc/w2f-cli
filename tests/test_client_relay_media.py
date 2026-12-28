"""No installed reader, service, private inputs or keys."""
from argparse import Namespace
from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from client import device_state, pairing, relay, relay_media
from w2f_protocol.relay_media import LIMIT


class LocalMedia(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base/"private"
        with device_state.locked(self.root, create=True):
            device_state.atomic_write(self.root/"pairing.json", b"{}")

    def test_read_handles_closed_before_cleanup_on_success_exception_and_limits(self):
        path = self.base/"synthetic"
        streams = []
        original = os.fdopen
        def track(*args):
            streams.append(original(*args))
            return streams[-1]
        job = dict(kind="file", size=0, md5="")
        with patch.object(os, "fdopen", track):
            for size in (LIMIT["file"], LIMIT["file"]+1, 0, 2):
                with path.open("wb") as stream:
                    stream.truncate(size)
                if size == LIMIT["file"]:
                    self.assertEqual(len(relay_media.read_original(self.root, path, job)), size)
                elif size == 2:
                    with patch("client.relay_media.decode_image_bytes", side_effect=KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            relay_media.read_original(self.root, path, dict(kind="image"))
                else:
                    with self.assertRaises(OverflowError if size else ValueError):
                        relay_media.read_original(self.root, path, job)
                self.assertTrue(all(handle.closed for handle in streams))
                path.unlink()

    def test_private_file_symlink_traversal_and_invalid_paths(self):
        files = [self.base/"../other", self.root/"pairing.json", Path("relative"),
                 self.base/"invalid\r\n", self.base/"nul\x00"]
        if os.name != "nt":
            link = self.base/"symlink"
            link.symlink_to(self.root)
            files.append(link/"pairing.json")
            real = self.base/"normal"
            real.write_bytes(b"fixture")
            link = self.base/"file-link"
            link.symlink_to(real)
            files.append(link)
        for path in files:
            with self.assertRaises(ValueError):
                relay_media.source(path, self.root)

    def test_corrupt_image_and_header_only_file_rejected(self):
        path = self.base/"fixture"
        path.write_bytes(b"\x89PNG\r\n\x1a\ntruncated")
        with self.assertRaises(ValueError):
            relay_media.read_original(self.root, path, dict(kind="image"))
        with self.assertRaises(ValueError):
            relay_media.read_original(self.root, path, dict(kind="file", size=100, md5=""))
        path.unlink()

    def test_encrypted_parent_and_original_deadline_orphan_cleanup_without_fcntl(self):
        scope = "synthetic"
        job = dict(parent="om_synthetic_secret", digest=None)
        state = dict(local_key="a"*64)
        path = device_state.database_path(self.root)
        with closing(relay.connect(path)) as db:
            db.executescript(relay.SCHEMA)
            cipher = relay_media.seal(state, scope, "event", 1800, job)
            with db:
                db.execute("INSERT INTO relay_media(binding,event,expires,ciphertext) VALUES(?,?,?,?)",
                           (scope, "event", 1800, cipher))
            self.assertNotIn(job["parent"].encode(), path.read_bytes())
            row = db.execute("SELECT * FROM relay_media").fetchone()
            self.assertEqual(relay_media.open_job(state, row), job)
            with self.assertRaises(ValueError):
                relay_media.open_job(state, dict(row) | dict(expires=1801))
        temp = self.root/".w2f-abcd1234.tmp"
        device_state.atomic_write(temp, b"interrupted replacement")
        current = self.root/(".w2f-" + "a1"*16 + ".tmp")
        device_state.atomic_write(current, b"interrupted replacement")
        other = self.root/"other.tmp"
        device_state.atomic_write(other, b"unrelated")
        args = Namespace(state_dir=self.root, command="relay", cleanup_only=True)
        with patch("client.relay.time.time", return_value=1799):
            self.assertEqual(pairing.run(args)["media_pending"], 1)
        self.assertFalse(temp.exists())
        self.assertFalse(current.exists())
        self.assertTrue(other.exists())
        with patch("client.relay.time.time", return_value=1800):
            self.assertEqual(pairing.run(args)["media_expired"], 1)
        result = subprocess.run([sys.executable, "-c", "import sys;sys.modules['fcntl']=None;"
            "from client.relay_media import read_original;from client.__main__ import main;sys.exit(main())",
            "--state-dir", self.root, "relay", "--cleanup-only"], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        path.unlink()
