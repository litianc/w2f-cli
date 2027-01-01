"""Local-only cache, worker deadlines, durable replies and manager fallback."""
import hashlib
import io
import json
import os
import sys
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agents import file_messages, image_original, manage, media_retry, storage
from agents import wechat_feishu_mirror as mirror
from agents.storage import MirrorStore
from integrations import media_stage, wda_reader
from integrations.file_messages import file_share, MAX_FILE_BYTES, matches_file, safe_local
from tests.test_forward_image import IMAGE, image_item
from tests.test_forward_video import VIDEO, video_item, row as forward_row, SYMLINK_OK
from tests.test_recovery import History


DATA = b'local fixture file'
MD5 = hashlib.md5(DATA).hexdigest()
SHARE = (f'<appmsg><type>6</type><title>sample.txt</title><md5>{MD5}</md5>'
         f'<appattach><totallen>{len(DATA)}</totallen></appattach></appmsg>')
CHILD = (f'<dataitem datatype="8"><datatitle>sample.txt</datatitle><fullmd5>{MD5}</fullmd5>'
         f'<datasize>{len(DATA)}</datasize></dataitem>')


class AutoFill(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.src = self.cache / 'file'
        self.row = dict(talker='room', local_id=11, server_id=911, create_time=1011,
                        kind_name='app', sender_wxid='outer', text=SHARE)
        self.config = dict(binding_id=1, wechat_talker='room', feishu_chat_id='chat',
                           lark_profile='fake', lark_app_id='app', initial_cursor=10,
                           sender_map={'outer': '甲'}, media_dir=str(self.root / 'staged'),
                           resource_roots=[str(self.cache)], file_wait_seconds=0)
        self.store = MirrorStore(self.root / 'state.db')
        self.store.initialize(self.config)
        self.store.set_control(1, 'running')
        self.manager = manage.Manager(self.store, self.root / 'config.json')
        self.now = 1000
        self.sent, self.lookups, self.uploads = [], [], []
        self.sleep_hook = self.send_hook = None
        self.completed = False
        clock = SimpleNamespace(time=lambda: self.now, time_ns=lambda: int(self.now*1e9), monotonic=lambda: self.now, sleep=self.sleep)
        for module in (mirror, storage, media_retry, file_messages, image_original):
            self.mock(module, 'time', clock)
        self.mock(mirror, 'run_lark', self.send)
        self.mock(mirror.rpc, 'lookup', self.lookup)
        self.mock(mirror, 'video_cover', lambda path: None)
        self.mock(mirror.subprocess, 'run', unittest.mock.Mock(side_effect=AssertionError('unexpected CLI')))

    def mock(self, obj, name, value):
        mock = patch.object(obj, name, value)
        mock.start()
        self.addCleanup(mock.stop)

    def lookup(self, reader, row, kind, **options):
        self.lookups.append((kind, options.get('item_path'), self.now))
        data = dict(contract=kind+'_resource_v1', talker='room', local_id=row['local_id'],
                    server_id=911, create_time=row['create_time'])
        if kind == 'file':
            data.update(file=file_share(row))
            path = self.src
            if 'pending_file_metadata' in options:
                data.update(completion_verified=self.completed,
                            source_server_id=912 if self.completed else 911)
        else:
            self.assertTrue(options['indexed_only'])
            position = options['item_path']
            item = mirror.forward_items(row['text'])[int(position)]
            data.update(item_path=position, media=item['media'])
            path = self.cache / position
        return dict(data, resources=[dict(local_paths=[str(path)])])

    def sleep(self, seconds):
        self.assertGreater(seconds, 0)
        self.now += seconds
        if self.sleep_hook:
            self.sleep_hook()

    def send(self, config, args):
        self.sent.append(args)
        if '--text' not in args:
            self.uploads.append((Path(args[4]).read_bytes(), args[2]))
        if self.send_hook:
            self.send_hook(args)
        return {'data': {'message_id': f'om_{len(self.sent)}'}}

    def deliver(self, *rows):
        mirror.recover_once(self.config, self.store, History(list(rows or [self.row])))

    def retry(self):
        mirror.retry_media_jobs(self.config, MirrorStore(self.store.path))

    def jobs(self):
        with self.store.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM media_jobs ORDER BY id')]

    def delay(self):
        return image_original.next_retry_delay(self.store, 1)

    def manual(self):
        return self.manager.post('media-failures', {'op': 'retry', 'id': self.jobs()[0]['id']})

    def test_wait_rechecks_only_until_hit(self):
        self.config.pop('file_wait_seconds')
        self.sleep_hook = lambda: self.src.write_bytes(DATA)
        self.deliver()
        self.assertEqual(self.lookups, [('file', None, 1000), ('file', None, 1000.5)])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.uploads, [(DATA, 'chat')])
        self.assertEqual(self.src.read_bytes(), DATA)
        self.assertEqual(self.store.get_cursor(1), 11)
        self.assertEqual(self.delay(), float('inf'))

    def test_control_interrupts_wait_and_restart_does_not_extend_deadline(self):
        self.config.update(file_wait_seconds=5, _guard=True)
        self.sleep_hook = lambda: self.store.set_control(1, 'stopped')
        with self.assertRaises(mirror.ControlChanged):
            self.deliver()
        self.assertEqual((self.now, self.sent, self.store.get_cursor(1)), (1000.5, [], 10))
        self.store.set_control(1, 'running')
        self.now = 1010
        self.deliver()
        self.assertEqual((self.now, len(self.lookups), len(self.sent)), (1010, 2, 1))

    def test_timeout_advances_cursor_and_replies_to_first_placeholder_once(self):
        self.config.pop('file_wait_seconds')
        self.deliver(self.row, dict(self.row, local_id=12, kind_name='text', text='next'))
        self.assertEqual((self.now, len(self.lookups), len(self.sent)), (1005, 11, 2))
        self.assertEqual([t for _, _, t in self.lookups], [1000 + i / 2 for i in range(11)])
        self.assertEqual(self.store.get_cursor(1), 12)
        job = self.jobs()[0]
        self.assertEqual((job['state'], job['parent_id'], job['next_attempt_at']), ('auto', 'om_1', 1035))
        self.assertEqual(self.delay(), 30)
        self.now = 1034.99
        self.retry()
        self.assertEqual(len(self.lookups), 11)
        self.now = 1035
        self.retry()
        self.assertEqual(self.delay(), 120)
        self.src.write_bytes(DATA)
        self.now += 120
        self.retry()
        self.retry()
        self.deliver(self.row, dict(self.row, local_id=12, kind_name='text', text='next'))
        self.assertEqual(self.uploads, [(DATA, 'om_1')])
        self.assertEqual((len(self.sent), len(self.lookups)), (3, 13))
        self.assertEqual(self.jobs()[0]['state'], 'uploaded')
        self.assertFalse(Path(self.sent[-1][4]).exists())
        self.assertTrue(self.src.exists())
        self.assertEqual(self.store.delivery(job['message_id'], 'file-attachment')['feishu_message_id'], 'om_3')
        self.assertEqual(self.store.get_cursor(1), 12)
        self.assertEqual(self.delay(), float('inf'))

    def test_zero_wait_is_not_auto_off_and_custom_budget_persists(self):
        self.config.update(media_auto_retry_delays=[20], file_auto_retry_delays=[2, 3])
        self.deliver()
        self.assertEqual((self.now, len(self.lookups), self.delay()), (1000, 1, 2))
        self.config.pop('file_auto_retry_delays')
        public = self.manager.get('media-failures')[0]
        self.assertTrue(public['auto_retry'])
        self.assertEqual((public['next_attempt_at'], public['max_attempts']), (1002, 2))
        self.assertNotIn('parent_id', public)
        for due, delay in [(1002, 3), (1005, float('inf'))]:
            self.now = due
            self.retry()
            self.assertEqual(self.delay(), delay)
        self.assertEqual((self.jobs()[0]['state'], len(self.lookups)), ('manual', 3))
        self.src.write_bytes(DATA)
        self.retry()
        self.assertEqual(len(self.lookups), 3)
        self.manual()
        self.manual()
        self.retry()
        self.assertEqual(self.uploads, [(DATA, 'om_1')])

    def test_global_veto_and_file_veto_still_allow_manual(self):
        self.config.update(media_auto_retry_enabled=False, file_auto_retry_enabled=True)
        self.deliver()
        self.config.update(media_auto_retry_enabled=True, file_auto_retry_enabled=False)
        self.deliver(dict(self.row, local_id=12))
        self.assertEqual([j['state'] for j in self.jobs()], ['manual'] * 2)
        self.assertEqual(self.delay(), float('inf'))
        self.src.write_bytes(DATA)
        self.manual()
        self.retry()
        self.assertEqual(self.uploads, [(DATA, 'om_1')])

    def test_pending_74_cannot_use_same_digest_until_verified(self):
        self.row.update(text=SHARE.replace('>6<', '>74<'), local_type=(74 << 32) | 49)
        self.config.update(file_auto_retry_delays=[2, 5])
        self.src.write_bytes(DATA)
        self.deliver()
        self.now += 2
        self.retry()
        self.assertFalse(self.uploads)
        self.completed = True
        self.now += 5
        self.retry()
        self.assertEqual(self.uploads, [(DATA, 'om_1')])
        self.assertEqual(len(self.lookups), 3)

    def test_rejects_wrong_size_digest_missing_digest_oversize_and_escape(self):
        for data in (DATA[:-1], b'x' * len(DATA)):
            self.src.write_bytes(data)
            with self.assertRaises(mirror.CliError):
                file_messages.stage_file(mirror, {**self.config, **self.row})
        self.src = self.root / 'outside'
        self.src.write_bytes(DATA)
        with self.assertRaises(mirror.CliError):
            file_messages.stage_file(mirror, {**self.config, **self.row})
        for text in (SHARE.replace(MD5, ''), SHARE.replace(f'>{len(DATA)}<', f'>{MAX_FILE_BYTES+1}<')):
            with self.assertRaises(mirror.CliError):
                file_messages.stage_file(mirror, {**self.config, **self.row, 'text': text})
        self.assertEqual(len(self.lookups), 3)

    def test_symlink_and_replacement_during_stage_rejected(self):
        original = self.cache / 'real'
        original.write_bytes(DATA)
        if SYMLINK_OK:
            self.src.symlink_to(original)
            with self.assertRaises(mirror.CliError):
                file_messages.stage_file(mirror, {**self.config, **self.row})
            self.src.unlink()
        self.deliver()
        self.src.write_bytes(DATA)
        self.now += 30
        def swap(source, destination, limit):
            Path(destination).write_bytes(b'x' * limit)
        with patch.object(media_stage, 'copy', side_effect=swap):
            self.retry()
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.src.read_bytes(), DATA)

    def test_unknown_ack_is_not_replayed_or_pruned(self):
        self.deliver()
        self.src.write_bytes(DATA)
        self.now += 30
        def lose(args):
            raise mirror.CliError('timeout', uncertain=True)
        self.send_hook = lose
        self.retry()
        job = self.jobs()[0]
        self.assertEqual(job['state'], 'delivery_unknown')
        self.assertEqual(self.store.delivery(job['message_id'], 'file-attachment')['state'], 'uncertain')
        self.assertEqual(self.delay(), float('inf'))
        self.now += 86400 * 10
        self.store = MirrorStore(self.store.path)
        self.store.initialize()
        mirror.expire_failed_media(self.config, self.store)
        self.retry()
        with self.assertRaises(ValueError):
            self.manual()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(Path(job['staging_path']).read_bytes(), DATA)
        self.assertEqual(self.manager.get('media-failures')[0]['state'], 'delivery_unknown')

    def test_crash_during_send_and_after_ack_recover_without_resend(self):
        self.deliver()
        self.src.write_bytes(DATA)
        self.now += 30
        self.send_hook = lambda args: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.retry()
        self.assertEqual(self.jobs()[0]['state'], 'processing')
        self.retry()
        self.assertEqual(self.jobs()[0]['state'], 'delivery_unknown')
        self.assertEqual(len(self.sent), 2)
        self.send_hook = None
        self.src.unlink()
        self.deliver(dict(self.row, local_id=12))
        self.src.write_bytes(DATA)
        self.now += 30
        with patch.object(media_retry, 'finish', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.retry()
        self.retry()
        self.assertEqual(self.jobs()[1]['state'], 'uploaded')
        self.assertEqual(len(self.sent), 4)
        self.assertFalse(Path(self.jobs()[1]['staging_path']).exists())

    def test_concurrent_worker_and_manual_request_during_upload(self):
        self.deliver()
        self.src.write_bytes(DATA)
        self.now += 30
        entered, resume = threading.Event(), threading.Event()
        def block(args):
            entered.set()
            resume.wait(5)
        self.send_hook = block
        worker = threading.Thread(target=self.retry)
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            self.manual()
            self.retry()
            self.assertEqual(len(self.lookups), 2)
        finally:
            resume.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.retry()
        self.assertEqual((len(self.sent), self.jobs()[0]['state']), (2, 'uploaded'))

    def test_forward_image_video_and_file_each_reply_to_their_own_placeholder(self):
        self.config.update(forward_auto_retry_delays=[5], forward_file_auto_retry_delays=[1])
        self.deliver(forward_row(image_item() + video_item() + CHILD))
        jobs = self.jobs()
        self.assertEqual([job['parent_id'] for job in jobs], ['om_2', 'om_3', 'om_4'])
        for index, data in enumerate((IMAGE, VIDEO, DATA)):
            (self.cache / str(index)).write_bytes(data)
        self.now += 1
        self.retry()
        self.assertEqual([v[1] for v in self.lookups], ['0', '1', '2', '2'])
        self.assertEqual(self.uploads, [(DATA, 'om_4')])
        self.now += 4
        self.retry()
        self.retry()
        self.assertEqual(self.uploads, [(DATA, 'om_4'), (IMAGE, 'om_2'), (VIDEO, 'om_3')])
        self.assertEqual(len(self.sent), 7)
        self.assertEqual(self.store.message_state('room:11'), 'sent')
        self.assertTrue(all(j['state'] == 'uploaded' and not Path(j['staging_path']).exists() for j in self.jobs()))
        self.assertEqual(len(list(self.cache.iterdir())), 3)
        self.assertEqual(self.delay(), float('inf'))

    def test_empty_queue_waits_for_explicit_wake_and_earlier_deadline(self):
        from contextlib import closing
        from integrations.queue_wake import QueueWake
        self.assertEqual(self.delay(), float('inf'))
        with closing(QueueWake(self.store)) as wake:
            timer = threading.Timer(.05, wake.set)
            timer.start()
            try:
                self.assertFalse(wake.wait_change(self.delay()))
                self.assertTrue(wake.is_set())
            finally:
                timer.join()
            self.assertEqual(self.lookups, [])
        self.deliver()
        with closing(QueueWake(self.store)) as wake:
            timer = threading.Timer(.05, self.manual)
            timer.start()
            try:
                self.assertTrue(wake.wait_change(3))
            finally:
                timer.join()
        self.assertEqual((self.delay(), len(self.lookups)), (0, 1))
        self.src.write_bytes(DATA)
        self.retry()
        self.assertEqual((self.delay(), len(self.lookups)), (float('inf'), 2))

    def test_verified_receipt_releases_only_its_own_snapshot(self):
        manage.write_runtime_config(self.config, self.manager.config_path)
        self.deliver()
        self.src.write_bytes(DATA)
        self.now += 30
        def no_id(args):
            return {'data': {}}
        with patch.object(mirror, 'run_lark', side_effect=lambda config, args: no_id(args)):
            self.retry()
        job = self.jobs()[0]
        path = Path(job['staging_path'])
        self.assertEqual(job['state'], 'delivery_unknown')
        self.assertTrue(path.exists())
        verified = dict(chat_id='chat', message_id='om_verified', sender={'id': 'app'})
        with patch.object(manage, 'run_cli', return_value=[verified]):
            self.manager.post('uncertain', dict(op='receipt', confirm=True, remote_id='om_verified',
                                               message_id=job['message_id'], part='file-attachment'))
        self.assertEqual(self.jobs()[0]['state'], 'uploaded')
        self.assertFalse(path.exists())
        self.assertEqual(self.src.read_bytes(), DATA)
        self.assertFalse(self.manager.get('uncertain'))

    def test_another_job_reference_and_symlink_survive_cleanup(self):
        self.deliver()
        self.src.write_bytes(DATA)
        self.now += 30
        def reference(args):
            self.store.add_media_job(self.jobs()[0]['message_id'], 'file', 'other', args[4], 'manual')
        self.send_hook = reference
        self.retry()
        path = Path(self.jobs()[0]['staging_path'])
        self.assertEqual(path.read_bytes(), DATA)
        if SYMLINK_OK:
            path.unlink()
            path.symlink_to(self.src)
            self.now += 86400 * 10
            mirror.expire_failed_media(self.config, self.store)
            self.assertEqual(self.src.read_bytes(), DATA)

    def test_forward_file_reader_uses_only_index_and_checks_identity(self):
        from contextlib import closing
        import sqlite3
        from integrations.reader_forward import read_forward
        self.src.write_bytes(DATA)
        source = self.root / 'synthetic.db'
        with closing(sqlite3.connect(source, isolation_level=None)) as db:
            db.execute('CREATE TABLE Msg_room(local_id,server_id,create_time,text)')
            db.execute('INSERT INTO Msg_room VALUES(11,911,1011,?)', (forward_row(CHILD)['text'],))
        def connect(path):
            conn = sqlite3.connect(path)
            conn.row_factory = sqlite3.Row
            return conn
        database = SimpleNamespace(message_dbs=[source], resource_roots=[self.cache], connect=connect)
        reader = SimpleNamespace(resolve_username=lambda db,t:t, message_table=lambda t:'Msg_'+t,
            message_projection=lambda *args:'*', decode_message_content=lambda r:r['text'],
            visible_message_content=lambda s,*args:s, ReaderError=lambda msg,code:RuntimeError(code),
            hardlink_resources=unittest.mock.Mock(return_value=[{'local_paths':[str(self.src)]}]))
        args = SimpleNamespace(talker='room', local_id=11, server_id=911, create_time=1011,
                               item_path='0', indexed_only=True)
        with patch.object(Path, 'glob', side_effect=AssertionError('no traversal')):
            data = read_forward(reader, database, args)
            self.assertEqual(data['resources'], [{'local_paths':[str(self.src.resolve())]}])
            reader.hardlink_resources.assert_called_once_with(database, {'md5': MD5}, 'file', None, True)
            database.resource_roots = [self.root / 'other']
            self.assertEqual(read_forward(reader, database, args)['resources'], [])

    def test_v5_upgrade_preserves_manual_job_and_does_not_auto_enroll(self):
        mid = self.store.upsert_message('room:11', self.row, 'file')
        with self.store.connect() as db:
            db.execute("UPDATE schema_meta SET value='5' WHERE key='schema_version'")
            db.execute('DROP TABLE media_jobs')
            db.execute("""CREATE TABLE media_jobs(id INTEGER PRIMARY KEY, message_id, media_type,
                          source_ref,staging_path,state,error,attempts,created_at,updated_at)""")
            db.execute("INSERT INTO media_jobs VALUES(31,?,'file','file-attachment',NULL,'manual',NULL,2,1,1)",
                       (mid,))
        self.store.initialize()
        self.assertEqual(self.jobs()[0]['id'], 31)
        self.assertEqual(self.jobs()[0]['attempts'], 2)
        self.assertEqual(self.delay(), float('inf'))
        self.retry()
        self.assertFalse(self.lookups)

    def test_disabling_retry_after_registration_never_touches_cache(self):
        self.deliver()
        self.config['file_auto_retry_enabled'] = False
        self.now += 30
        self.retry()
        self.assertEqual((len(self.lookups), self.jobs()[0]['state']), (1, 'manual'))
        self.assertEqual(self.delay(), float('inf'))

    def test_setup_save_preserves_delay_and_switch_precedence(self):
        options = dict(file_wait_seconds=0, media_auto_retry_enabled=True, media_auto_retry_delays=[10],
                       forward_auto_retry_enabled=True, forward_file_auto_retry_delays=[2],
                       forward_image_auto_retry_enabled=False, file_auto_retry_enabled=False)
        manage.write_runtime_config(options, self.manager.config_path)
        loaded = manage.read_config(self.manager.config_path)
        self.assertEqual({key: loaded[key] for key in options}, options)
        self.assertEqual(media_retry.policy(loaded, 'forward-file:0'), (2,))
        self.assertEqual(media_retry.policy(loaded, 'forward-video:0'), (10,))
        self.assertEqual(media_retry.policy(loaded, 'forward-image:0'), ())
        self.assertEqual(media_retry.policy(loaded, 'file-attachment'), ())

    def test_legacy_pending_placeholder_adopts_original_parent_without_duplicate_job(self):
        self.deliver()
        with self.store.connect() as db:
            db.execute("""UPDATE media_jobs SET source_ref=NULL,parent_id=NULL,next_attempt_at=NULL,
                          retry_delays=NULL,state='pending',updated_at=0""")
        self.retry()
        self.assertEqual((len(self.jobs()), self.delay()), (1, 1))
        self.now += 1
        self.src.write_bytes(DATA)
        self.retry()
        self.assertEqual(self.uploads, [(DATA, 'om_1')])
        self.assertEqual((len(self.jobs()), self.jobs()[0]['state']), (1, 'uploaded'))

    def test_prepared_payload_changed_after_staging_is_not_uploaded(self):
        self.deliver()
        self.src.write_bytes(DATA)
        self.now += 30
        prepare = MirrorStore.prepare_delivery
        def replace(store, mid, part, payload, key):
            receipt = prepare(store, mid, part, payload, key)
            Path(payload[4]).write_bytes(b'x' * len(DATA))
            return receipt
        with patch.object(MirrorStore, 'prepare_delivery', replace):
            self.retry()
        self.assertFalse(self.uploads)
        self.assertEqual(self.src.read_bytes(), DATA)
        self.assertEqual(self.jobs()[0]['attempts'], 1)

    def test_forward_file_unknown_ack_does_not_block_sibling_or_restart(self):
        self.deliver(forward_row(CHILD + CHILD))
        for name in ('0', '1'):
            (self.cache / name).write_bytes(DATA)
        def lose_first(args):
            if len(self.uploads) == 1:
                raise RuntimeError('no response')
        self.send_hook = lose_first
        self.now += 30
        self.retry()
        self.retry()
        self.assertEqual([j['state'] for j in self.jobs()], ['delivery_unknown', 'uploaded'])
        self.assertEqual(self.uploads, [(DATA, 'om_2'), (DATA, 'om_3')])
        self.assertTrue(Path(self.jobs()[0]['staging_path']).exists())
        self.assertFalse(Path(self.jobs()[1]['staging_path']).exists())
        self.assertEqual(self.delay(), float('inf'))

    def test_windows_directory_hint_before_commit_keeps_waiting_on_original_deadline(self):
        from integrations.queue_wake import QueueWake
        wake = QueueWake()
        wake.windows = (object(), object())
        event = unittest.mock.Mock(WAIT_OBJECT_0=0)
        event.WaitForMultipleObjects.return_value = 0
        files = unittest.mock.Mock()
        modules = {'win32event': event, 'win32file': files}
        # Unrelated directory notification, early WAL write, then commit.
        with patch.dict('sys.modules', modules), patch.object(wake, '_committed',
                side_effect=[False, False, False, True]), patch.object(wake, 'wait') as settle, \
                patch('integrations.queue_wake.time.monotonic', side_effect=[1, 1, 1, 1.25, 1.25, 1.25]):
            self.assertTrue(wake._wait_windows(2))
        waits = [call.args[2] for call in event.WaitForMultipleObjects.call_args_list]
        self.assertEqual(waits, [2000, 1750])
        self.assertEqual(files.FindNextChangeNotification.call_count, 2)
        self.assertEqual(settle.call_count, 2)

    def test_system_aliases_allow_regular_file(self):
        for base in (('/var/tmp', '/tmp') if sys.platform == 'darwin' else (None,)):
            with self.subTest(base=base), tempfile.TemporaryDirectory(dir=base) as tmp:
                path = Path(tmp) / 'fixture'
                path.write_bytes(DATA)
                if base:
                    self.assertNotEqual(path, path.resolve())
                self.assertTrue(safe_local(path))
                self.assertTrue(matches_file(path, file_share(self.row)))
                self.assertTrue(safe_local(path, [tmp]))
                self.assertTrue(safe_local(path.resolve(), [tmp]))

    def test_configured_alias_allows_only_direct_descendants(self):
        nested = self.cache / 'nested'
        nested.mkdir()
        source = nested / 'fixture'
        source.write_bytes(DATA)
        outside = self.root / 'outside'
        outside.write_bytes(DATA)
        alias = self.root / 'alias'
        inner = self.cache / 'inner'
        escape = self.cache / 'escape'
        if os.name == 'nt':
            import _winapi
            for link, target in ((alias, self.cache), (inner, nested), (escape, self.root)):
                _winapi.CreateJunction(str(target), str(link))
                self.addCleanup(link.rmdir)
        else:
            alias.symlink_to(self.cache, target_is_directory=True)
            inner.symlink_to(nested, target_is_directory=True)
            escape.symlink_to(self.root, target_is_directory=True)
        for root in (alias, self.cache.resolve()):
            with self.subTest(root=root.name):
                self.assertTrue(safe_local(root / 'nested' / 'fixture', [alias]))
                self.assertTrue(matches_file(root / 'nested' / 'fixture', file_share(self.row), roots=[alias]))
                self.assertFalse(safe_local(root / 'inner' / 'fixture', [alias]))
                self.assertFalse(safe_local(root / 'escape' / 'outside', [alias]))
                self.assertFalse(safe_local(root / 'nested' / '..' / 'nested' / 'fixture', [alias]))
        self.assertFalse(safe_local(outside, [alias]))
        self.assertFalse(safe_local('nested/fixture', [alias]))
        if SYMLINK_OK:
            self.src.symlink_to(source)
            self.assertFalse(safe_local(alias / 'file', [alias]))
            self.assertFalse(safe_local(self.cache.resolve() / 'file', [alias]))
            self.assertFalse(matches_file(self.src, file_share(self.row)))

    def test_replacement_during_digest_is_rejected(self):
        self.src.write_bytes(DATA)
        replacement = self.cache / 'replacement'
        replacement.write_bytes(DATA)
        original_stat = os.fstat
        def swap(fd):
            opened = original_stat(fd)
            if os.name == 'nt':
                # Windows locks open files. Simulate a mismatched open handle.
                return replacement.stat()
            replacement.replace(self.src)
            return opened
        with patch('integrations.file_messages.os.fstat', side_effect=swap) as stat:
            self.assertFalse(matches_file(self.src, file_share(self.row)))
        stat.assert_called_once()

    def assert_direct_upload(self, at):
        self.assertEqual((self.now, self.uploads, len(self.sent)), (at, [(DATA, 'chat')], 2))
        job, = self.jobs()
        self.assertEqual((job['state'], job['parent_id'], job['next_attempt_at']), ('uploaded', None, None))
        self.assertIsNone(self.store.delivery(job['message_id'], 'fallback'))
        self.assertEqual(self.store.delivery(job['message_id'], 'media')['feishu_message_id'], 'om_2')
        self.assertEqual(self.store.get_cursor(1), 11)

    def setup_wda(self, found):
        self.config.update(wechat_reader='wda_reader.cmd', file_wait_seconds=5)
        cache = patch.dict(os.environ, W2F_WDA_CACHE=str(self.cache))
        cache.start()
        self.addCleanup(cache.stop)
        self.mock(wda_reader, 'WDA_BASE', 'http://127.0.0.1:0')
        commands, requests = [], []
        def http(request, **kwargs):
            path = request.selector.split('?')[0]
            requests.append((self.now, path))
            self.assertNotIn('fetch_remote', request.selector)
            if path == '/api/chat/messages':
                row = dict(localId=11, serverId=911, type=(6 << 32) | 49, fileMd5=MD5, imageMd5=MD5)
                return io.BytesIO(json.dumps({'messages': [row]}).encode())
            self.assertEqual(path, f'/api/media/resource/{MD5}')
            result = io.BytesIO(DATA if found else b'')
            result.headers = {}
            result.status = 200 if found else 404
            return result
        def run(cmd, **kwargs):
            commands.append((self.now, cmd[1]))
            if cmd[1] == 'file-resource':
                return SimpleNamespace(returncode=2, stderr='unsupported')
            args = wda_reader.build_parser().parse_args(cmd[1:])
            return SimpleNamespace(returncode=0, stdout=json.dumps(args.handler(args)))
        self.mock(wda_reader.urllib.request, 'urlopen', http)
        self.mock(mirror.subprocess, 'run', unittest.mock.Mock(side_effect=run))
        self.mock(mirror.rpc, 'lookup', unittest.mock.Mock(side_effect=AssertionError('unexpected RPC')))
        self.mock(wda_reader, '_cached_file', unittest.mock.Mock(side_effect=AssertionError('directory scan')))
        def check():
            self.assertEqual(commands, [(1000, 'media')])
            self.assertEqual(requests, [(1000, '/api/chat/messages'), (1000, f'/api/media/resource/{MD5}')])
        return check

    def test_wda_first_hit_sends_file_once(self):
        check = self.setup_wda(True)
        self.deliver()
        check()
        self.assert_direct_upload(1000)

    def test_wda_miss_wait_and_auto_retry_are_local(self):
        check = self.setup_wda(False)
        self.deliver()
        check()
        self.assertEqual((self.now, self.uploads, len(self.sent)), (1005, [], 1))
        self.assertEqual((self.jobs()[0]['parent_id'], self.delay()), ('om_1', 30))
        self.now += 30
        self.retry()
        check()
        self.assertEqual((self.delay(), self.uploads), (120, []))
        (self.cache / f'{MD5}.bin').write_bytes(DATA)
        self.now += 120
        self.retry()
        check()
        self.assertEqual((self.uploads, self.jobs()[0]['state']), ([(DATA, 'om_1')], 'uploaded'))

    def test_wda_restart_during_wait_keeps_local_probes(self):
        check = self.setup_wda(False)
        self.config['_guard'] = True
        self.sleep_hook = lambda: self.store.set_control(1, 'stopped')
        with self.assertRaises(mirror.ControlChanged):
            self.deliver()
        check()
        self.assertEqual((self.now, self.sent, self.store.get_cursor(1)), (1000.5, [], 10))
        self.store.set_control(1, 'running')
        self.sleep_hook = None
        self.store = MirrorStore(self.store.path)
        self.deliver()
        check()
        self.assertEqual((self.now, self.uploads, len(self.sent)), (1005, [], 1))

    def test_wda_pending_file_never_uses_unverified_cache(self):
        self.setup_wda(True)
        (self.cache / f'{MD5}.bin').write_bytes(DATA)
        self.deliver(dict(self.row, text=SHARE.replace('<type>6', '<type>74')))
        self.retry()
        self.assertEqual((self.now, self.uploads, len(self.sent)), (1000, [], 1))
        self.assertEqual(self.jobs()[0]['parent_id'], 'om_1')
        self.assertFalse(mirror.subprocess.run.called)

    def schedule_window_tail_file(self, path):
        def sleep(seconds):
            self.assertGreater(seconds, 0)
            wake = self.now + seconds
            if self.now < 1004.6 <= wake:
                self.now = 1004.6
                path.write_bytes(DATA)
            self.now = wake
        self.mock(file_messages.time, 'sleep', sleep)

    def test_wda_window_tail_uses_only_local_cache(self):
        check = self.setup_wda(False)
        self.schedule_window_tail_file(self.cache / f'{MD5}.bin')
        self.deliver()
        check()
        self.assert_direct_upload(1005)

    def test_window_tail_hit_sends_without_placeholder(self):
        self.config.update(file_wait_seconds=5)
        self.schedule_window_tail_file(self.src)
        self.deliver()
        self.assert_direct_upload(1005)
        self.assertEqual([t for _, _, t in self.lookups], [1000 + i / 2 for i in range(11)])

    def test_stop_takes_priority_over_window_tail_probe(self):
        self.config.update(file_wait_seconds=5, _guard=True)
        self.sleep_hook = lambda: self.store.set_control(1, 'stopped') if self.now == 1005 else None
        with self.assertRaises(mirror.ControlChanged):
            self.deliver()
        self.assertEqual((self.now, len(self.lookups), self.sent, self.store.get_cursor(1)), (1005, 10, [], 10))
