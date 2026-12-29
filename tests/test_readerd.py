"""Only synthetic raw credentials and disposable databases. Never import a local engine."""

import json
import os
import select
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import sqlcipher3

from integrations import kqueue_watch, reader_sync, readerd_client
from integrations.shard_router import ReadError, Request, Scan
from scripts import install_reader_sync

if sys.platform == 'darwin':
    from integrations import readerd


class Protocol(unittest.TestCase):
    def test_watch_pressure_growth_yields(self):
        service = NS(stop=threading.Event(), stats={'tail_scans': 0}, notify=lambda: True)
        with patch.object(kqueue_watch, 'VNodes'):
            watch = kqueue_watch.Watch(service)
        watch.state.dirty(time.monotonic() - 2)
        polls = []

        def collect(timeout):
            polls.append(timeout)
            watch.state.dirty(time.monotonic())
            if len(polls) >= 5:
                service.stop.set()
            return False

        with patch.object(watch, 'collect', collect):
            watch.run()
        self.assertEqual(polls[:4], [0.05, 0, 0, 0.05])
        self.assertGreater(watch.state.dirty_epoch, watch.state.scan_epoch)

    def test_cursor_zero_time_and_frozen_upper_bound(self):
        client = readerd_client.Client('unused')
        first = dict(has_more=True, next={'time': 0, 'local_id': 11}, through_local_id=11)
        final = dict(has_more=False, next=None, through_local_id=11)
        params = dict(after_local_id=1, page_after_time=0, page_after_local_id=10)
        with patch.object(client, '_p0', side_effect=[first, final]):
            self.assertEqual(client._drain(params.copy()), [first, final])
        with patch.object(client, '_p0', side_effect=[first, dict(final, through_local_id=12)]):
            with self.assertRaisesRegex(readerd_client.RPCError, 'invalid_page'):
                client._drain(params)

    def test_cursor_rejects_invalid_progress(self):
        client = readerd_client.Client('unused')
        for previous, nxt in [
            (None, {'time': 1, 'local_id': 2}),
            (None, {'time': 1, 'local_id': 13}),
            (None, {'time': -1, 'local_id': 3}),
            (None, {'time': True, 'local_id': 3}),
            (None, {'time': 1, 'local_id': '3'}),
            (None, {'local_id': 3}),
            (None, None),
            (0, {'time': 0, 'local_id': 10}),
            (0, {'time': 0, 'local_id': 9}),
            (1, {'time': 0, 'local_id': 11}),
            (1, {'time': 2, 'local_id': 2}),
        ]:
            params = dict(
                after_local_id=2,
                page_after_time=previous,
                page_after_local_id=10 if previous is not None else 0,
            )
            page = dict(has_more=True, next=nxt, through_local_id=12)
            final = dict(has_more=False, next=None, through_local_id=12)
            with self.subTest(previous=previous, nxt=nxt), patch.object(
                client, '_p0', side_effect=[page, final]
            ), self.assertRaisesRegex(readerd_client.RPCError, 'invalid_page'):
                client._drain(params)

        req = Request('A', after_local_id=2, page_after_time=1, page_after_local_id=10)
        for stamp, n in [(0, 11), (1, 10), (2, 2), (2, 13)]:
            row = dict(create_time=stamp, local_id=n, sender_wxid='sender')
            scan = Scan(req, 'Msg_A', latest=12, anchor=True, related={'a'}, rows={n: row})
            with self.subTest(row=row), self.assertRaisesRegex(ReadError, 'source_gap'):
                list(scan.pages({}, True))

    def test_windows_tail_and_reconcile(self):
        state = kqueue_watch.Epochs(0)
        for i in range(10):
            state.dirty(i / 10)
        self.assertFalse(state.due(0.99))
        self.assertTrue(state.due(1))
        state.start()
        state.dirty(1)
        self.assertTrue(state.finish(False))
        for _ in range(4):
            state.start()
            self.assertFalse(state.finish(False))
        self.assertEqual(state.window, (2, 2))
        state.finish(False)
        self.assertEqual(state.window, (3, 3))
        state.finish(True)
        self.assertEqual(state.window, (0.3, 1))
        state.large = True
        self.assertEqual(state.window, (3, 5))
        wall = state.clock
        for at in (30, 90, 210, 450):
            self.assertTrue(state.check(at, wall + at)[0])
        self.assertEqual(state.interval, 300)
        self.assertTrue(state.check(451, wall + 480)[2])

    def test_fallback_never_swallows_errors(self):
        page = {
            'contract': 'ordered_sync_v1',
            'messages': [],
            'next': None,
            'through_local_id': 0,
            'has_more': False,
        }
        with tempfile.TemporaryDirectory() as tmp, patch('subprocess.run') as run:
            client = readerd_client.Client(Path(tmp) / 'absent', 'synthetic-cli')
            run.return_value = NS(returncode=0, stdout=json.dumps({'ok': True, 'data': page}))
            self.assertEqual(client.page(talker='A'), page)
            self.assertEqual(run.call_args.args[0], ['synthetic-cli', 'sync-page', '--talker', 'A'])
            with (
                patch.object(client, 'connect'),
                patch.object(client, '_call', return_value={'contracts': []}),
            ):
                self.assertEqual(client.batch([{'talker': 'A'}]), [[page]])
            run.return_value = NS(returncode=1, stdout=b'')
            with self.assertRaises(readerd_client.RPCError):
                client.page(talker='A')
            with (
                patch.object(client, 'connect'),
                patch.object(client, '_call', side_effect=readerd_client.RPCError('source_gap')),
            ):
                with self.assertRaisesRegex(readerd_client.RPCError, 'source_gap'):
                    client.page(talker='A')
            self.assertEqual(run.call_count, 3)

    def test_install_manifest_and_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = Path(tmp) / 'adapter.py'
            engine.write_text("""def main():
    sub = parser.add_subparsers(dest="command", required=True)
    with db:
        if True:
            if command == "status":
                pass
""")
            install_reader_sync.install(engine)
            for name in ('readerd', 'readerd_client', 'kqueue_watch', 'shard_router'):
                self.assertTrue((engine.parent / (name + '.py')).is_file())
            tree = install_reader_sync.ast.parse('class DatabaseSet: pass')
            with self.assertRaises(RuntimeError):
                install_reader_sync.check_readerd('', tree, tree.body[0])


class FakeError(RuntimeError):
    def __init__(self, message, code):
        self.code = code


@unittest.skipUnless(sys.platform == 'darwin', 'Darwin daemon and APFS')
class Darwin(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # Darwin sockaddr_un is limited to 104 bytes in long CI temp roots.
        cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        self.runtime = Path('r')
        self.runtime.mkdir(mode=0o700)
        self.sources = self.root / 'message'
        self.sources.mkdir()
        self.first = self.sources / 'a.db'
        self.config = self.root / 'config'
        self.keys = self.root / 'key-version'
        self.config.touch()
        environment = patch.dict(os.environ, W2F_SNAPSHOT_DIR=str(self.root / 'snap'))
        environment.start()
        self.addCleanup(environment.stop)
        self.keys.touch()
        self.specs = {}
        self.lookups = Mock(side_effect=lambda path: self.specs.get(path))
        self.reader = NS(
            DatabaseSet=lambda config: NS(
                config_path=config,
                keys_path=self.keys,
                message_dbs=[self.first],
                self_username='self',
                contact_index=dict,
                key_spec_for=self.lookups,
                validated_key_spec=lambda spec, name: spec,
            ),
            sqlcipher_driver=lambda: (sqlcipher3, None),
            json_safe=lambda x: x,
            ReaderError=FakeError,
            resolve_username=lambda db, t: t,
            message_table=lambda t: 'Msg_' + t,
            message_projection=lambda conn, t: '*',
            decode_message_content=lambda item: item['message_content'],
            visible_message_content=lambda text, *a: text,
            message_kind=lambda *a: 'text',
            time_iso=str,
        )
        self.writer = self.create(self.first)
        self.service = readerd.Service(self.reader, self.config, self.runtime)
        self.page = lambda **kwargs: self.service.dispatch('sync.page', dict(talker='A', **kwargs))
        self.addCleanup(self.no_clones)

    def no_clones(self):
        self.assertFalse(list(self.runtime.glob('snap-*-*')))

    def create(self, path, groups='AB'):
        key = os.urandom(32).hex()
        self.specs[path] = {'key': key}
        db = sqlcipher3.connect(str(path), isolation_level=None)
        self.addCleanup(db.close)
        db.execute(f"""PRAGMA key="x'{key}'" """)
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA wal_autocheckpoint=0')
        db.execute('CREATE TABLE Name2Id(user_name)')
        db.execute("INSERT INTO Name2Id VALUES('sender')")
        for t in groups:
            db.execute(
                f'CREATE TABLE Msg_{t}(local_id INTEGER PRIMARY KEY,server_id,real_sender_id,create_time,local_type,message_content)'
            )
        return db

    def put(self, db, n, t='A', server=None):
        db.execute(f"INSERT INTO Msg_{t} VALUES(?,?,1,?,1,'synthetic text')", (n, server or n, n // 2))

    def test_cursor_chronological_p0_parity(self):
        self.writer.executemany(
            "INSERT INTO Msg_A VALUES(?,?,1,?,1,'synthetic text')",
            [(1, 1, 1000), (10, 10, 2000), (11, 11, 1999)],
        )
        self.service.sources()

        def p0(params):
            return reader_sync.read_page(self.reader, self.service.db.db, Request(**params))

        params = dict(talker='A', after_local_id=1)
        expected = p0(params)
        self.assertEqual([m['local_id'] for m in expected['messages']], [11, 10])
        self.assertEqual(expected['next'], {'time': 2000, 'local_id': 10})
        with self.subTest(method='sync.page'):
            self.assertEqual(self.service.dispatch('sync.page', params), expected)

        self.writer.execute("INSERT INTO Msg_A VALUES(12,12,1,2001,1,'synthetic text')")
        params['limit'] = 1
        cursor = params.copy()
        pages = []
        for stamp, n in [(1999, 11), (2000, 10), (2001, 12)]:
            page = p0(cursor)
            pages.append(page)
            self.assertEqual(page['next'], {'time': stamp, 'local_id': n})
            self.assertEqual(page['has_more'], n != 12)
            with self.subTest(method='sync.page', n=n):
                self.assertEqual(self.service.dispatch('sync.page', cursor), page)
            cursor.update(through_local_id=12, page_after_time=stamp, page_after_local_id=n)
        with self.subTest(method='sync.batch'):
            self.assertEqual(self.service.dispatch('sync.batch', {'requests': [params]}), [pages])
        client = readerd_client.Client(self.runtime)
        with self.subTest(method='fallback'), patch.object(client, '_p0', side_effect=p0):
            self.assertEqual(client._drain(params), pages)

    def test_shared_snapshot_p0_parity_cache_and_metadata(self):
        for t in 'AB':
            for i in range(1, 7):
                self.put(self.writer, i, t)
        requests = [{'talker': t, 'limit': 2} for t in 'AB']
        pages = self.service.dispatch('sync.batch', {'requests': requests})
        self.assertEqual(self.service.stats['snapshots'], 1)
        self.assertEqual(self.service.stats['max_probes'], 2)
        self.assertEqual(self.lookups.call_count, 1)
        db = self.service.db.db
        for t, results in zip('AB', pages):
            args = NS(**vars(Request(t, limit=2)))
            for page in results:
                self.assertEqual(page, reader_sync.read_page(self.reader, db, args))
                args.page_after_time = page['next']['time']
                args.page_after_local_id = page['next']['local_id']
                args.through_local_id = page['through_local_id']
            self.assertEqual([p['has_more'] for p in results], [True, True, False])
        meta = self.runtime / 'routes.json'
        before = meta.stat()
        self.put(self.writer, 7)
        self.assertEqual(self.page(after_local_id=6)['through_local_id'], 7)
        self.assertEqual(before.st_mtime_ns, meta.stat().st_mtime_ns)
        self.assertEqual(self.lookups.call_count, 1)
        self.keys.write_text('version 2')
        self.page()
        self.assertEqual(self.lookups.call_count, 2)
        for text in [str(self.first), 'synthetic text', self.specs[self.first]['key'], '"A"']:
            self.assertNotIn(text, meta.read_text())
        self.assertEqual(stat.S_IMODE(meta.stat().st_mode), 0o600)
        with self.assertRaisesRegex(ReadError, 'source_gap'):
            self.page(after_local_id=99)

    def test_uncovered_and_schema_reprobe_cold_anchor(self):
        self.put(self.writer, 1)
        second = self.sources / 'biz_unexpected.db'
        writer = self.create(second, 'C')
        spec = self.specs.pop(second)
        with self.assertRaisesRegex(ReadError, 'shard_uncovered'):
            self.page()
        self.assertEqual(self.service.router.shards[second].kind, 'UNCOVERED')
        self.assertEqual(self.service.db.cache.keys(), {self.first})
        self.specs[second] = {'key': os.urandom(32).hex()}
        with self.assertRaisesRegex(ReadError, 'shard_uncovered'):
            self.page()
        self.specs[second] = spec
        self.page()
        self.assertEqual(self.service.router.shards[second].kind, 'EXCLUDED')
        writer.execute('ALTER TABLE Msg_C RENAME TO Msg_A')
        self.put(writer, 2)
        self.assertEqual(self.page(after_local_id=1)['through_local_id'], 2)
        self.assertEqual(self.service.router.shards[self.first].kind, 'COLD')
        self.put(writer, 3)
        n = self.service.stats['snapshots']
        self.assertEqual(self.page(after_local_id=2)['messages'][0]['local_id'], 3)
        self.assertEqual(self.service.stats['snapshots'] - n, 1)
        n = self.service.stats['snapshots']
        self.page(after_local_id=1)
        self.assertEqual(self.service.stats['snapshots'] - n, 2)
        self.put(self.writer, 4)
        self.assertEqual(self.page(after_local_id=3)['through_local_id'], 4)

    def test_clamp_and_collision(self):
        self.put(self.writer, 1)
        other = self.create(self.sources / 'new.db')
        self.service.sources()
        db = self.service.db
        original = db.snapshot_shard
        opened = []

        @contextmanager
        def snapshot(path, **opts):
            opened.append(path)
            with original(path, **opts) as conn:
                yield conn
            if len(opened) == 1:
                self.put(self.writer, 2)
                self.put(other, 3)
            elif len(opened) == 2:
                self.put(self.writer, 4)

        with patch.object(db, 'snapshot_shard', snapshot):
            result = self.page(after_local_id=1)
        self.assertEqual(len(opened), 4)
        self.assertEqual(result['through_local_id'], 3)
        self.assertEqual([r['local_id'] for r in result['messages']], [2, 3])
        self.assertEqual(self.page(after_local_id=3)['messages'][0]['local_id'], 4)
        self.put(other, 4, server=999)
        with self.assertRaisesRegex(ReadError, 'source_collision'):
            self.page(after_local_id=3)

    def test_timeout_and_exception_cleanup(self):
        self.service.sources()
        db = self.service.db
        with self.assertRaisesRegex(ReadError, 'lease_timeout'):
            with db.snapshot_shard(self.first) as conn:
                time.sleep(1.1)
                self.no_clones()
                conn.execute('SELECT 1')
        with self.assertRaisesRegex(ReadError, 'source_gap'):
            with db.snapshot_shard(self.first) as conn:
                raise ReadError('source_gap')
        self.no_clones()
        self.assertTrue(self.service.wal_stats({self.first: (None, (0, 0, 64 * 1024**2 + 1))}))
        self.assertFalse(self.service.wal_stats({self.first: (None, None)}))

    def test_singleton_and_auth(self):
        stale = self.runtime / 'snap-99999999-fixture'
        live = self.runtime / f'snap-{os.getpid()}-fixture'
        stale.mkdir()
        live.mkdir()
        path = self.runtime / 'reader.sock'
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(path))
        with readerd.singleton(self.runtime):
            self.assertFalse(path.exists())
            self.assertFalse(stale.exists())
            self.assertTrue(live.exists())
            live.rmdir()
            with self.assertRaises(BlockingIOError):
                with readerd.singleton(self.runtime):
                    self.fail()
        path.write_text('keep')
        with self.assertRaises(PermissionError):
            with readerd.singleton(self.runtime):
                self.fail()
        self.assertEqual(path.read_text(), 'keep')
        with patch.object(readerd, 'peer_uid', return_value=os.getuid() + 1):
            self.assertFalse(readerd.Server.verify_request(None, None, None))

    def test_rotation_redaction_and_fenced_read(self):
        self.put(self.writer, 1)
        self.page()
        self.writer.close()
        self.first.rename(self.root / 'saved')
        replacement = self.create(self.first)
        self.put(replacement, 2)
        self.assertEqual(self.page()['through_local_id'], 2)
        self.assertEqual(self.lookups.call_count, 2)
        raw = self.specs[self.first]['key']
        self.config.write_text('rotate')
        self.lookups.side_effect = RuntimeError(raw)
        with self.assertRaisesRegex(ReadError, 'shard_uncovered') as err:
            self.page()
        self.assertNotIn(raw, str(err.exception))
        self.assertNotIn(raw, json.dumps(self.service.dispatch('stats.io', {})))
        self.assertFalse(self.service.dispatch('health', {})['ok'])
        self.assertNotIn(self.first, self.service.db.cache)
        for f in self.runtime.rglob('*'):
            if f.is_file():
                self.assertNotIn(raw.encode(), f.read_bytes())
        self.lookups.side_effect = lambda path: self.specs[path]
        before = self.first.read_bytes()
        self.service.sources()
        with self.service.db.snapshot_shard(self.first) as lease:
            for name, value in (
                ('locking_mode', 'exclusive'),
                ('query_only', 1),
                ('wal_autocheckpoint', 0),
                ('temp_store', 2),
            ):
                self.assertEqual(lease.execute('PRAGMA ' + name).fetchone()[0], value)
            self.assertFalse(list(self.runtime.rglob('*-shm')))
            with self.assertRaises(sqlcipher3.DatabaseError):
                lease.execute('DELETE FROM Msg_A')
        self.assertEqual(self.first.read_bytes(), before)

    def test_multipage_lease_and_watch_probe(self):
        sub = self.service.dispatch('watch.subscribe', {'talkers': ['A', 'B']})
        n = self.service.stats['snapshots']
        self.put(self.writer, 1)
        self.put(self.writer, 1, 'B')
        with patch.object(self.reader, 'decode_message_content', side_effect=AssertionError):
            self.assertTrue(self.service.notify())
            self.assertEqual(self.service.stats['snapshots'], n + 1)
            self.assertTrue(sub.get_nowait())
            self.assertFalse(self.service.notify())
            self.assertTrue(sub.empty())
        with self.assertRaisesRegex(ReadError, 'lease_timeout'):
            with self.service.db.snapshot_shard(self.first, drain=True) as lease:
                self.assertLessEqual(lease.deadline - time.monotonic(), 5)
                time.sleep(5.15)
                self.no_clones()

    def test_watch_pressure_enter_backoff(self):
        self.check_pressure(noise=4, large=False)

    def test_watch_pressure_backoff(self):
        self.check_pressure(noise=5, large=False)

    def test_watch_pressure_large(self):
        self.check_pressure(noise=0, large=True)

    def test_watch_pressure_combined(self):
        self.check_pressure(noise=10, large=True)

    def check_pressure(self, noise, large):
        # Real SQLCipher writes and MAX snapshots. Simulate only the clock,
        # coalesced vnode delivery and (where requested) the WAL size.
        self.writer.execute('ALTER TABLE Msg_A RENAME TO Msg_Target')
        self.writer.execute('ALTER TABLE Msg_B RENAME TO Msg_Noise')
        service = self.service
        stream = service.dispatch('watch.subscribe', {'talkers': ['Target']})
        baseline = service.stats['snapshots']
        probe = service.notify
        now = 0  # milliseconds
        writes = 0
        injected = pending = False
        starts, pushes = [], []
        fingerprint = kqueue_watch.fingerprint

        def stamp(path):
            db, wal = fingerprint(path)
            if large:
                wal = (*wal[:2], 65 * 1024**2, wal[3])
            return db, wal

        def advance(ms):
            nonlocal now, writes, pending
            now += ms
            while not injected and (writes + 1) * 50 <= now:
                writes += 1
                self.put(self.writer, writes, 'Noise')
                pending = True
            if now >= 16000:
                service.stop.set()

        def poll(timeout):
            nonlocal pending
            advance(round(timeout * 1000))
            events = [self.first] if pending else []
            pending = False
            return events, False

        def notify():
            nonlocal injected, pending
            starts.append(now)
            growth = probe()
            if not stream.empty():
                pushes.append((now, stream.get_nowait()))
            advance(70)
            if not injected and starts[-1] >= 10000:
                # Arrives after MAX, before collect(0). No further events.
                self.put(self.writer, 1, 'Target')
                injected = pending = True
            if growth:
                service.stop.set()
            return growth

        clock = NS(monotonic=lambda: now / 1000, time=lambda: now / 1000)
        with (
            patch.object(kqueue_watch, 'time', clock),
            patch.object(kqueue_watch, 'fingerprint', stamp),
            patch.object(service, 'notify', notify),
            patch.object(service, 'watch_error', side_effect=AssertionError),
        ):
            watch = kqueue_watch.Watch(service)
            watch.state.noise = noise
            watch.state.dirty(-5)  # enter with a probe already due
            with patch.object(watch.nodes, 'poll', poll):
                watch.run()

        # Each wait starts at collect(0). Continuous traffic hits the max,
        # the final isolated write hits the quiet deadline (one poll tolerance).
        first_wait = 2000 if noise == 4 else 3000
        waits = [5000, 5000, 3000] if large else [first_wait, 3000, 3000, 3000, 3000]
        self.assertEqual(service.stats['snapshots'] - baseline, len(starts))
        self.assertEqual(len(starts), len(waits) + 1, starts[:8])
        for a, b, wait in zip(starts, starts[1:], waits):
            self.assertIn(b - a - 70, range(wait, wait + 51), starts)
        self.assertEqual(pushes, [(starts[-1], True)])
        self.assertEqual(service.stats['noise_filtered'], len(waits))
        self.assertEqual(watch.state.noise, 0)
        self.assertEqual(watch.state.window, (3, 5) if large else (0.3, 1))
        page = service.dispatch('sync.page', {'talker': 'Target'})
        self.assertEqual([r['local_id'] for r in page['messages']], [1])

    def test_rebind_and_event_during_probe(self):
        service = self.service
        watch = kqueue_watch.Watch(service)
        self.addCleanup(watch.nodes.close)
        watch.reconcile()
        self.assertTrue(watch.state.dirty_epoch)
        watch.state.start()
        watch.reconcile(rebind=True)
        self.assertTrue(watch.state.finish(False))
        service.dispatch('watch.subscribe', {'talkers': ['A']})
        original = service.notify

        def notify():
            growth = original()
            if not growth:
                self.put(self.writer, 1)
            else:
                service.stop.set()
            return growth

        watch.state.first -= 2
        with patch.object(service, 'notify', side_effect=notify):
            timer = threading.Timer(3, service.stop.set)
            timer.start()
            try:
                watch.run()
            finally:
                timer.cancel()
        self.assertTrue(service.stop.is_set())
        self.assertGreaterEqual(service.stats['tail_scans'], 1)
        self.assertEqual(watch.state.noise, 0)

    def test_rpc_and_real_kqueue(self):
        client = readerd_client.Client(self.runtime, cli=self.root / 'disabled-reader')
        thread = threading.Thread(
            target=readerd.serve, args=(self.reader, self.config, self.runtime), daemon=True
        )
        thread.start()
        for _ in range(150):
            if client.path.exists() and stat.S_IMODE(client.path.stat().st_mode) == 0o600:
                break
            time.sleep(0.02)
        try:
            self.assertEqual(client.call('capabilities'), readerd.CAPABILITIES)
            self.assertTrue(client.call('health')['ok'])
            with patch.object(readerd, 'peer_uid', return_value=os.getuid() + 1):
                with self.assertRaises(OSError):
                    client.call('health')
            with self.assertRaisesRegex(readerd_client.RPCError, 'invalid_params'):
                client.call('sync.page', talker='A', after_local_id=-1)
            self.assertIn('media_batch_v1', client.call('capabilities')['features'])
            with self.assertRaisesRegex(readerd_client.RPCError, 'invalid_params'):
                client.call('media.batch')
            self.assertEqual(client.page(talker='A')['through_local_id'], 0)
            with client.connect() as channel:
                self.assertTrue(
                    client._call(channel, 'watch.subscribe', {'talkers': ['A']})['subscribed']
                )
                self.put(self.writer, 1, 'B')
                self.assertFalse(select.select([channel[0]], [], [], 0.7)[0])
                self.put(self.writer, 1)
                self.assertTrue(select.select([channel[0]], [], [], 3)[0])
                self.assertEqual(json.loads(channel[1].readline())['method'], 'watch.change')
                new = self.create(self.sources / 'fresh.db')
                self.put(new, 2)
                self.assertTrue(select.select([channel[0]], [], [], 3)[0])
                self.assertEqual(json.loads(channel[1].readline())['method'], 'watch.change')
            self.assertGreaterEqual(client.call('stats.io')['rebinds'], 2)
            self.assertEqual(client.batch([{'talker': 'A'}])[0][0]['through_local_id'], 2)
            with self.assertRaisesRegex(readerd_client.RPCError, 'source_gap'):
                client.page(talker='A', after_local_id=9)
        finally:
            client.call('shutdown')
            thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertFalse(client.path.exists())

    def media_fixture(self):
        import hashlib
        from tests.test_forward_video import VIDEO, row

        directory = self.root / 'resources'
        directory.mkdir()
        index = self.create(directory / 'hardlink.db', '')
        index.execute('CREATE TABLE entry(kind, digest, filename)')
        self.writer.execute('ALTER TABLE Msg_A ADD COLUMN packed_info_data BLOB')
        for number, kind, payload in [(1, 'file', b'fixture'), (2, 'image', b'image'), (3, 'video', VIDEO)]:
            path = directory / kind
            path.write_bytes(payload)
            digest = hashlib.md5(payload).hexdigest()
            index.execute('INSERT INTO entry VALUES(?,?,?)', (kind, digest, str(path)))
            content = (row()['text'] if kind == 'video' else
                       f'<appmsg><type>6</type><title>fixture</title><md5>{digest}</md5>'
                       f'<appattach><totallen>{len(payload)}</totallen></appattach></appmsg>')
            packed = b'\x1a\x22\x22\x20' + digest.encode() if kind == 'image' else None
            self.writer.execute('INSERT INTO Msg_A VALUES(?,?,1,10,?,?,?)',
                                (number, number, 3 if packed else 49, content, packed))
        voices = self.create(self.sources / 'media_1.db', '')
        voices.execute("INSERT INTO Name2Id VALUES('A')")
        voices.execute('CREATE TABLE VoiceInfo(chat_name_id,svr_id,local_id,create_time,voice_data)')
        voices.execute('INSERT INTO VoiceInfo VALUES(2,4,4,10,?)', (b'#!AMR\nexample',))
        self.service.sources()
        self.service.db.db.resource_roots = [directory]

        def resources(db, query, kind, _unused, _local):
            with db.connect(directory / 'hardlink.db') as conn:
                return [dict(local_paths=[v[0]]) for v in conn.execute(
                    'SELECT filename FROM entry WHERE kind=? AND digest=?', (kind, query['md5']))]

        self.reader.hardlink_resources = resources
        items = [dict(kind=k, talker='A', local_id=i, server_id=i, create_time=10)
                 for i, k in enumerate(('file', 'image', 'forward', 'voice'), 1)]
        items[2]['item_path'] = '0'
        self.addCleanup(self.service.invalidate)
        return items, index

    def test_m2_media_batch_reuse_and_invalidation(self):
        items, index = self.media_fixture()
        values = self.service.dispatch('media.batch', dict(requests=items))
        self.assertEqual([v['contract'] for v in values], [x['kind'] + '_resource_v1' for x in items])
        self.assertEqual([Path(v['resources'][0]['local_paths'][0]).name for v in values[:3]],
                         ['file', 'image', 'video'])
        self.assertEqual(values[3]['extension'], '.amr')
        self.assertEqual(self.service.stats['snapshots'], 3)
        self.assertEqual(self.service.stats['hardlink_snapshots'], 1)
        self.assertEqual(self.service.dispatch('media.resolve', items[0]), values[0])
        self.assertEqual(self.service.stats['hardlink_hits'], 3)
        index.execute("DELETE FROM entry WHERE kind='file'")
        self.assertEqual(self.service.dispatch('media.resolve', items[0])['resources'], [])
        self.assertEqual(self.service.stats['hardlink_snapshots'], 2)
        with self.assertRaisesRegex(ReadError, 'media_invalid'):
            self.service.dispatch('media.resolve', dict(items[1], server_id=50))
        self.no_clones()

    def test_m2_media_idle_expiry_and_timeout(self):
        items, _ = self.media_fixture()
        self.service.dispatch('media.resolve', items[0])
        lease = self.service.media.index[2]
        self.assertLessEqual(lease.deadline - time.monotonic(), 1)
        lease.timer.join(2)
        self.no_clones()
        with self.assertRaisesRegex(ReadError, 'lease_timeout'):
            lease.execute('SELECT 1')

        original = self.reader.hardlink_resources

        def stall(*args):
            result = original(*args)
            self.service.media.index[2].timer.join(2)
            return result

        self.reader.hardlink_resources = stall
        with self.assertRaisesRegex(ReadError, 'lease_timeout'):
            self.service.dispatch('media.batch', dict(requests=items[:1]))
        self.no_clones()

    @contextmanager
    def serve_fixture(self):
        with readerd.singleton(self.runtime) as path, readerd.endpoint(path, self.service) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.03,))
            thread.start()
            try:
                with patch.dict(os.environ, W2F_READERD_RUNTIME=str(self.runtime)):
                    yield
            finally:
                self.service.stop.set()
                server.shutdown()
                thread.join(3)
                self.service.invalidate()

    def test_m2_mac_service_collector_relay_mirror_uds(self):
        from agents import wechat_feishu_mirror as mirror
        from client import mac_service, relay_media
        from client.collector import Collector

        items, _ = self.media_fixture()
        reader = self.root / 'synthetic'
        reader.touch()
        state = self.root / 'state'
        collector = Collector(state)
        with self.serve_fixture(), patch('subprocess.run', side_effect=AssertionError('unexpected CLI')):
            collector.initialize(reader, 'fixture', page_size=1)
            collector.enable('A')
            collector.enable('B')
            self.writer.executemany("INSERT INTO Msg_B VALUES(?,?,1,?,1,'fixture')",
                                    [(10, 10, 20), (11, 11, 19), (12, 12, 21)])
            with patch.object(self.service, 'dispatch', wraps=self.service.dispatch) as dispatch:
                result = mac_service.run_resident_loop(state, local_only=True, max_cycles=2,
                                                       service_dir=self.root / 'service', interval_seconds=1)
                self.assertEqual(result['cycles_completed'], 2)
                methods = [c.args[0] for c in dispatch.call_args_list]
                self.assertIn('sync.batch', methods)
                self.assertIn('watch.subscribe', methods)
                self.assertIn('stats.capture', methods)
                self.assertEqual([e['message']['local_id'] for e in collector.pending()['events']], [11, 10, 12])
                page = mirror.source_page(dict(wechat_reader=reader, wechat_talker='B', page_size=1), 0)
                self.assertEqual(page['messages'][0]['local_id'], 11)
                self.assertTrue(relay_media.resources(reader, 'A', items[0]))
                with patch.object(mirror, 'WECHAT_READER', reader):
                    self.assertTrue(mirror.reader_media_result(dict(items[1], kind_name='image'))[0])
                with readerd_client.prefetch(reader, items):
                    self.assertTrue(readerd_client.lookup(reader, items[0], 'file')['resources'])
                self.assertIn('media.batch', [c.args[0] for c in dispatch.call_args_list])
                self.assertEqual(self.service.dispatch('stats.io', {})['capture_samples'], 3)
