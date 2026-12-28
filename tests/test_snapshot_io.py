"""All source and reader files below live under a synthetic private directory."""

from contextlib import closing
import errno
import inspect
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from integrations import snapshot_io as io
from scripts.install_reader_sync import install


class Layout(unittest.TestCase):
    def test_unsupported_driver_refuses_reads(self):
        with self.assertRaisesRegex(io.SnapshotUnstable, 'no_ckpt_on_close_unavailable'):
            io.configure(object())

    def test_unreviewed_engine_refused_before_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = Path(tmp) / 'rion_wechat_reader.py'
            engine.write_text('class Snapshot: pass\nclass DatabaseSet: pass\n')
            with self.assertRaisesRegex(RuntimeError, 'signature'):
                install(engine)
            self.assertEqual(list(engine.parent.iterdir()), [engine])


@unittest.skipUnless(sys.platform == 'darwin', 'Darwin clone protocol')
class Snapshots(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'private'
        self.path = Path(tmp.name) / 'source.db'
        self.wal = Path(str(self.path) + '-wal')

    def connect(self, driver=sqlite3):
        db = driver.connect(str(self.path), isolation_level=None)
        self.addCleanup(db.close)
        if driver is not sqlite3:
            db.execute("PRAGMA key='synthetic-only'")
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA wal_autocheckpoint=0')
        db.execute('CREATE TABLE events(n)')
        db.execute('INSERT INTO events VALUES(1)')
        return db

    def test_doctor(self):
        report = io.doctor(self.root)
        self.assertTrue(report['ok'], report)

    def test_sqlcipher_no_checkpoint_or_shm(self):
        import sqlcipher3

        self.connect(sqlcipher3)
        with io.snapshot(self.path, self.root, allow_copy=False) as copy:
            before = copy.read_bytes()
            with closing(sqlcipher3.connect(copy.as_uri() + '?mode=rw', uri=True)) as conn:
                conn.execute("PRAGMA key='synthetic-only'")
                io.configure(conn)
                self.assertEqual(conn.execute('SELECT n FROM events').fetchone(), (1,))
                with self.assertRaises(sqlcipher3.DatabaseError):
                    conn.execute('DELETE FROM events')
                self.assertFalse(Path(str(copy) + '-shm').exists())
            self.assertEqual(copy.read_bytes(), before)
            self.assertFalse(Path(str(copy) + '-shm').exists())
        self.assertFalse(copy.parent.exists())

    def test_absent_empty_partial_and_retry_exhaustion(self):
        db = self.connect()
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.assertEqual(self.wal.stat().st_size, 0)
        with io.snapshot(self.path, self.root) as copy:
            self.assertEqual(Path(str(copy) + '-wal').stat().st_size, 0)
        db.close()
        with io.snapshot(self.path, self.root) as copy:
            self.assertFalse(Path(str(copy) + '-wal').exists())
        for size in (1, 31):
            self.wal.write_bytes(bytes(size))
            with (
                patch.object(io.time, 'sleep') as sleep,
                self.assertRaisesRegex(io.SnapshotUnstable, 'partial'),
            ):
                with io.snapshot(self.path, self.root):
                    self.fail()
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.05, 0.15, 0.4])
        self.assertFalse(list(self.root.iterdir()))

    def test_replacement_truncate_and_wal_appearance_freeze_snapshot(self):
        for race, reason in (('replace', 'replaced'), ('truncate', 'db_truncated'), ('appear', 'replaced')):
            self.path.write_bytes(b'initial')
            if race == 'appear':
                self.wal.unlink(missing_ok=True)
            else:
                self.wal.write_bytes(bytes(32))
            original = io.clone

            def change(fd, directory, name):
                original(fd, directory, name)
                if name == 'snap.db':
                    if race == 'replace':
                        other = self.path.with_suffix('.other')
                        other.write_bytes(b'changed')
                        other.replace(self.path)
                    elif race == 'truncate':
                        self.path.write_bytes(b'')
                    else:
                        self.wal.touch()

            with patch.object(io, 'clone', change), patch.object(io, 'RETRIES', (0,)):
                with self.assertRaisesRegex(io.SnapshotUnstable, reason):
                    with io.snapshot(self.path, self.root):
                        self.fail()
            self.assertFalse(list(self.root.iterdir()))

    def test_concurrent_checkpoints(self):
        db = self.connect()
        stop = threading.Event()
        errors = []

        def writer():
            try:
                with closing(sqlite3.connect(self.path, isolation_level=None)) as other:
                    while not stop.is_set():
                        for mode in ('PASSIVE', 'RESTART', 'TRUNCATE'):
                            other.execute('INSERT INTO events VALUES(1)')
                            other.execute('PRAGMA wal_checkpoint(' + mode + ')')
                            stop.wait(0.003)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=writer)
        thread.start()
        reads = 0
        try:
            for _ in range(100):
                try:
                    with io.snapshot(self.path, self.root, allow_copy=False) as copy:
                        with closing(sqlite3.connect(copy)) as conn:
                            io.configure(conn)
                            self.assertEqual(conn.execute('PRAGMA quick_check').fetchone(), ('ok',))
                            self.assertGreater(conn.execute('SELECT COUNT(*) FROM events').fetchone()[0], 0)
                        reads += 1
                except io.SnapshotUnstable:
                    pass
        finally:
            stop.set()
            thread.join()
        self.assertFalse(errors)
        self.assertGreater(reads, 0)
        self.assertEqual(db.execute('PRAGMA quick_check').fetchone(), ('ok',))

    def test_mutations_must_be_detected(self):
        self.path.write_bytes(b'fixture')
        original = inspect.getsource(io.snapshot)
        order = """clone(db, directory, target.name)
                    if wal is not None:
                        clone(wal, directory, target.name + '-wal')"""
        reverse = """if wal is not None:
                        clone(wal, directory, target.name + '-wal')
                    clone(db, directory, target.name)"""

        def verify(provider, alter_salt, fence=io._fence):
            self.wal.write_bytes(bytes(64))
            events = []

            def copier(fd, directory, name):
                events.append(name)
                io.clone(fd, directory, name)
                if alter_salt and name.endswith('-wal'):
                    with self.wal.open('r+b') as handle:
                        handle.seek(16)
                        handle.write(b'new-salt')

            with patch.object(io, 'RETRIES', (0,)):
                env = dict(vars(io), clone=copier, _fence=fence)
                exec(provider, env)
                try:
                    with env['snapshot'](self.path, self.root):
                        self.assertFalse(alter_salt, 'salt mutation survived')
                except io.SnapshotUnstable:
                    self.assertTrue(alter_salt)
                self.assertEqual(events, ['snap.db', 'snap.db-wal'], 'wrong clone order')

        verify(original, False)
        verify(original, True)
        with self.assertRaisesRegex(AssertionError, 'wrong clone order'):
            verify(original.replace(order, reverse), False)
        mutant = dict(vars(io))
        exec(
            inspect.getsource(io._fence).replace(
                'if _wal(copy) != state or _wal(wal) != state:',
                'if _wal(copy)[0] != state[0] or _wal(wal)[0] != state[0]:',
            ),
            mutant,
        )
        with self.assertRaisesRegex(AssertionError, 'salt mutation survived'):
            verify(original, True, mutant['_fence'])

    def test_cross_volume_budget_rate_limit_recovery_and_append(self):
        self.path.write_bytes(b'base')
        self.wal.write_bytes(bytes(32))
        with (
            patch.object(io, 'clone', side_effect=OSError(errno.EXDEV, 'cross')),
            patch.object(io.time, 'time') as clock,
        ):
            clock.return_value = 100
            with io.snapshot(self.path, self.root) as copy:
                base = copy.stat().st_mtime_ns
            with self.wal.open('ab') as out:
                out.write(b'next')
            with self.assertRaisesRegex(io.Limited, 'rate_limited'):
                with io.snapshot(self.path, self.root):
                    self.fail()
            clock.return_value = 161
            with io.snapshot(self.path, self.root) as copy:
                self.assertEqual(copy.stat().st_mtime_ns, base)
                self.assertEqual(Path(str(copy) + '-wal').read_bytes(), self.wal.read_bytes())
            ledger = self.root / 'limited' / 'budget.json'
            self.assertEqual(json.loads(ledger.read_text())['bytes'], 40)
            self.path.write_bytes(b'new base')
            with patch.object(io, 'BUDGET', 40):
                for now, delay in ((222, 60), (282, 300), (582, 900)):
                    clock.return_value = now
                    with self.assertRaisesRegex(io.Limited, 'budget'):
                        with io.snapshot(self.path, self.root):
                            self.fail()
                    self.assertEqual(json.loads(copy.with_suffix('.json').read_text())['next'], now + delay)
            clock.return_value = 90000
            with io.snapshot(self.path, self.root) as copy:
                self.assertEqual(copy.read_bytes(), b'new base')
