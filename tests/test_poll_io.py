import inspect
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from agents import wechat_feishu_mirror as mirror
from agents.storage import MirrorStore
from client import mac_service, relay
from client.collector import CollectionError, Collector
from integrations.poll_guard import PollGuard
from integrations.reader_sync import read_page


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.paths = [self.root / name for name in ('first.db', 'second.db', 'biz_message_1.db')]
        for path in self.paths:
            path.touch()
        self.reader = self.root / 'rion-wechat-cli'
        self.reader.touch()
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'message_dbs': list(map(str, self.paths))}))
        env = patch.dict(os.environ, RION_WECHAT_READER_CONFIG=str(self.config))
        env.start()
        self.addCleanup(env.stop)

    def test_snapshot_errors_are_structured_and_redacted(self):
        for code in ('snapshot_limited', 'snapshot_unstable'):
            response = NS(
                returncode=1, stdout=json.dumps(dict(ok=False, error=dict(code=code, message='PRIVATE')))
            )
            with (
                patch('client.collector.subprocess.run', return_value=response),
                self.assertRaises(CollectionError) as caught,
            ):
                Collector._page(dict(reader='reader', page_size='1'), 'group', 23)
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn('PRIVATE', str(caught.exception))

    def test_quiet_all_shards_and_reconcile(self):
        guard = PollGuard()

        def probe():
            return guard.probe(self.reader, 'stream')

        with patch.object(sys, 'platform', 'darwin'):
            first = probe()
            self.assertIsNotNone(first)
            guard.commit(first)
            self.assertTrue(guard.quiet(probe()))
            self.assertIsNone(guard.probe('wda-reader', 'stream'))
            for path in self.paths:
                wal = Path(str(path) + '-wal')
                for change in (
                    wal.touch,
                    lambda: wal.write_bytes(b'new'),
                    wal.unlink,
                    lambda: path.write_bytes(b'update'),
                ):
                    change()
                    self.assertFalse(guard.quiet(probe()))
                    guard.commit(probe())
            guard.until = 0
            self.assertFalse(guard.quiet(probe()))
            self.paths[0].unlink()
            self.assertIsNone(probe())

    def test_empty_relay_does_not_skip_remote_revocation_or_queued_work(self):
        args = NS(_guard=PollGuard())
        state = dict(
            reader=str(self.reader),
            pairing_id='p',
            device_id='d',
            account_ref='a',
            sources=[],
            bindings=[],
            expires_at='2099-01-01T00:00:00+00:00',
        )
        with (
            closing(sqlite3.connect(':memory:')) as db,
            patch.object(sys, 'platform', 'darwin'),
            patch.object(relay.pairing, 'load', return_value=state),
            patch.object(relay.pairing, 'request', return_value=state) as request,
        ):
            db.executescript(relay.SCHEMA)
            guard = args._guard
            sample, quiet = relay._quiet_round(self.root, db, args)
            self.assertFalse(quiet)
            guard.commit(sample)
            self.assertTrue(relay._quiet_round(self.root, db, args)[1])
            request.return_value = dict(state, bindings=[{}])
            self.assertFalse(relay._quiet_round(self.root, db, args)[1])
            guard.commit(sample)
            db.execute("INSERT INTO pauses VALUES('s', 1)")
            self.assertFalse(relay._quiet_round(self.root, db, args)[1])
            self.assertIsNone(guard.last)

    @unittest.skipUnless(sys.platform == 'darwin', 'Rion only')
    def test_resident_no_write_transactions_or_idle_state_flushes(self):
        state = self.root / 'client'
        service = self.root / 'service'
        collector = Collector(state)
        collector.initialize(self.reader, 'fixture')
        page = dict(through_local_id=1, messages=[], has_more=False)
        statements = []
        connect = sqlite3.connect

        def trace(*a, **kw):
            conn = connect(*a, **kw)
            conn.set_trace_callback(statements.append)
            return conn

        with patch.object(collector, '_page', return_value=page) as source:
            collector.enable('room')
            source.reset_mock()
            with (
                patch.object(sqlite3, 'connect', side_effect=trace),
                patch.object(
                    mac_service, '_update_service_state', wraps=mac_service._update_service_state
                ) as write,
            ):
                result = mac_service.run_resident_loop(
                    state,
                    service_dir=service,
                    local_only=True,
                    max_cycles=30,
                    sleep_fn=lambda _: None,
                    collector_factory=lambda _: collector,
                )
            self.assertEqual(result['cycles_completed'], 30)
            self.assertEqual(write.call_count, 2)  # start, graceful stop
            source.assert_called_once()
            self.assertFalse(
                [sql for sql in statements if sql.startswith(('BEGIN', 'UPDATE', 'DELETE', 'INSERT'))]
            )
            self.paths[-1].write_bytes(b'new')
            collector.collect()
            self.assertEqual(source.call_count, 2)
            with collector.database() as db:
                self.assertEqual(db.execute('PRAGMA synchronous').fetchone()[0], 2)
                self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    @unittest.skipIf(sys.platform == 'win32', 'POSIX flock')
    def test_worker_liveness_without_heartbeats(self):
        store = MirrorStore(self.root / 'state.db')
        store.initialize(
            dict(
                binding_id=1,
                wechat_talker='room',
                feishu_chat_id='chat',
                lark_profile='fixture',
                lark_app_id='app_fixture',
            )
        )
        token = store.acquire_lease()
        self.assertTrue(store.status()['worker']['alive'])
        with mirror.worker_lock(store, 1).open('a') as lock:
            mirror._lock_exclusive(lock, False)
            with patch('agents.storage.now', return_value=10**11):
                self.assertTrue(store.status()['worker']['alive'])
                self.assertTrue(store.get_binding(1)['worker_alive'])
            self.assertNotIn('store.heartbeat(', inspect.getsource(mirror.stream))
        self.assertFalse(store.status()['worker']['alive'])
        store.release_lease(token)

    def test_two_pass_interleaving_ceiling_schema_reprobe_and_error_contract(self):
        a, b, extra = self.paths
        schema = 'CREATE TABLE Msg(local_id INTEGER PRIMARY KEY, server_id, create_time)'

        def create(path):
            with closing(sqlite3.connect(path, isolation_level=None)) as conn:
                conn.execute(schema)
                conn.execute('CREATE TABLE Name2Id(user_name)')

        def insert(path, n, server=None):
            with closing(sqlite3.connect(path, isolation_level=None)) as conn:
                conn.execute('INSERT INTO Msg VALUES(?,?,?)', (n, server or n, n))

        create(a)
        create(b)
        insert(a, 1)
        opens = []

        @contextmanager
        def connect(path):
            opens.append(path)
            with closing(sqlite3.connect(path)) as conn:
                conn.row_factory = sqlite3.Row
                yield conn
            if len(opens) == 1:
                insert(a, 2)  # committed behind the first read
                insert(b, 3)  # visible before the second read
            if len(opens) == 2:
                insert(a, 4)  # above T, belongs to the next page

        db = NS(message_dbs=self.paths, connect=connect, contact_index=lambda: {}, self_username='self')
        reader = NS(
            resolve_username=lambda db, chat: chat,
            message_table=lambda chat: 'Msg',
            message_projection=lambda conn, table: '*',
            decode_message_content=lambda item: '',
            visible_message_content=lambda *a: '',
            time_iso=str,
            message_kind=lambda *a: 'text',
            ReaderError=lambda msg, code: RuntimeError(code),
        )
        args = NS(
            talker='room',
            after_local_id=1,
            through_local_id=None,
            limit=10,
            page_after_time=None,
            page_after_local_id=0,
        )

        def page():
            return read_page(reader, db, args)

        result = page()
        self.assertEqual(result['through_local_id'], 3)
        self.assertEqual([m['local_id'] for m in result['messages']], [2, 3])
        self.assertEqual(opens, [a, b, extra, a, b])
        args.after_local_id = 3
        self.assertEqual(page()['messages'][0]['local_id'], 4)
        self.assertEqual(opens.count(extra), 1)
        begin = len(opens)
        insert(b, 5)
        self.assertEqual(page()['through_local_id'], 5)
        self.assertEqual(opens[begin:], [a, b])
        # A new shard appears during pagination. A locked shard must not
        # produce a partial page. Access restored later still honors T.
        args.limit = 1
        first = page()
        self.assertTrue(first['has_more'])
        args.through_local_id = first['through_local_id']
        args.page_after_time = first['next']['time']
        args.page_after_local_id = first['next']['local_id']
        new = self.root / 'unexpected-name.db'
        create(new)
        insert(new, 6)
        db.message_dbs.append(new)

        def locked(path):
            if path == new:
                raise RuntimeError('key_unavailable')
            return connect(path)

        db.connect = locked
        with self.assertRaisesRegex(RuntimeError, 'key_unavailable'):
            page()
        db.connect = connect
        self.assertEqual([r['local_id'] for r in page()['messages']], [5])
        args.limit, args.through_local_id, args.page_after_time = 10, None, None
        self.assertEqual([r['local_id'] for r in page()['messages']], [4, 5, 6])
        create(extra)
        insert(extra, 5, 500)
        with self.assertRaisesRegex(RuntimeError, 'source_collision'):
            page()
        args.after_local_id = 77
        with self.assertRaisesRegex(RuntimeError, 'source_gap'):
            page()
