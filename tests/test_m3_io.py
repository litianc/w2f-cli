"""M2 acceptance regressions. All Darwin endpoints and sources are private."""

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from integrations import doctor_io, kqueue_watch, reader_sync, readerd_client, snapshot_io


class Done(Exception):
    pass


class Portable(unittest.TestCase):
    def test_poll_fallback(self):
        with (patch.object(reader_sync, 'sys', platform='linux'),
              patch.object(reader_sync, 'vnode_changes') as vnode,
              patch('builtins.print') as output, patch.object(time, 'sleep', side_effect=Done) as delay):
            with self.assertRaises(Done):
                reader_sync.watch_changes(NS(message_dbs=[]), NS(poll_interval=1))
        vnode.assert_not_called()
        delay.assert_called_once_with(1)
        self.assertEqual(json.loads(output.call_args.args[0]), {'change': True})


@unittest.skipUnless(sys.platform == 'darwin', 'APFS, kqueue and Darwin UDS required')
class Darwin(unittest.TestCase):
    def test_doctor_m14(self):
        from integrations import readerd
        good = doctor_io.check_io()
        self.assertTrue(good['ok'], good)
        for key in ('uds', 'kqueue', 'uds_no_shm', 'uds_unchanged', 'uds_cleanup', 'uds_zero_write'):
            self.assertIs(good[key], True)
        endpoint = readerd.endpoint

        @contextmanager
        def leak(path, service):
            with endpoint(path, service) as server:
                yield server
            (path.parent / 'snap-fixture-leak').mkdir()

        original = snapshot_io.no_checkpoint

        def skip_cipher(conn):
            if type(conn).__module__.startswith('sqlcipher3'):
                return
            original(conn)

        for fault in (
            patch.object(kqueue_watch.VNodes, 'poll', return_value=([], False)),
            patch.object(kqueue_watch.VNodes, 'bind', side_effect=OSError),
            patch.object(readerd_client.Client, 'page', side_effect=OSError),
            patch.object(readerd_client.Client, 'page', return_value=dict(messages=[])),
            patch.object(snapshot_io, 'no_checkpoint', return_value=None),
            patch.object(snapshot_io, 'no_checkpoint', skip_cipher),
            patch.object(readerd, 'endpoint', leak),
        ):
            with self.subTest(fault=fault), fault:
                self.assertIs(doctor_io.check_io()['ok'], False)

    def test_vnode_silence_write_rebind(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'events.db'
            writer = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(writer.close)
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('CREATE TABLE events(n)')
            poll = kqueue_watch.VNodes.poll
            started = time.monotonic()
            outputs = []
            next_write = True

            def observe(nodes, timeout):
                nonlocal next_write, writer, started
                if next_write:
                    next_write = False
                    self.assertGreater(timeout, 5)
                    if len(outputs) == 1:
                        self.assertEqual(poll(nodes, 1.1), ([], False))
                    started = time.monotonic()
                    if len(outputs) == 2:
                        writer.close()
                        path.unlink()
                        writer = sqlite3.connect(path, isolation_level=None)
                        self.addCleanup(writer.close)
                        writer.execute('PRAGMA journal_mode=WAL')
                        writer.execute('CREATE TABLE events(n)')
                    else:
                        writer.execute('INSERT INTO events VALUES(1)')
                if time.monotonic() - started > 2:
                    self.fail('missing vnode hint')
                return poll(nodes, min(timeout, 2))

            def output(line, flush):
                nonlocal next_write
                self.assertTrue(flush)
                self.assertEqual(json.loads(line), {'change': True})
                self.assertLess(time.monotonic() - started, 1.5)
                outputs.append(line)
                next_write = True
                if len(outputs) == 4:
                    raise Done

            with (patch.object(kqueue_watch.VNodes, 'poll', observe), patch('builtins.print', output),
                  patch.object(reader_sync, 'source_signature', wraps=reader_sync.source_signature) as sample,
                  self.assertRaises(Done)):
                reader_sync.vnode_changes(NS(message_dbs=[path]), NS())
            self.assertGreaterEqual(sample.call_count, 4)
            writer.close()
