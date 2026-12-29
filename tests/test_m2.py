"""M2 regressions. Only disposable queues, synthetic records and local fixtures."""

from collections import Counter
from contextlib import closing
import ast
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
import uuid

from agents.image_original import next_retry_delay
from integrations.queue_wake import QueueWake
from agents.storage import MirrorStore
from client import relay, relay_media
from client.collector import Collector, CollectionError
from client.upload import Uploader
from integrations import kqueue_watch, media_stage, reader_stats, readerd_client as rpc
from scripts import install_reader_sync
from w2f_protocol.ingest import VERSION, digest


def page(n, at, high=12, more=True):
    row = dict(talker='A', local_id=n, create_time=at, server_id=n, kind_name='text', local_type=1, text='fixture')
    return dict(contract='ordered_sync_v1', messages=[row], through_local_id=high, has_more=more,
                next=dict(time=at, local_id=n))


def response(value):
    return NS(returncode=0, stdout=json.dumps(dict(ok=True, data=value)))


class Capture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.reader = self.root / 'fixture'
        self.reader.touch()
        self.config = dict(reader=str(self.reader), page_size='1')
        self.queue = Collector(self.root / 'client')
        self.queue.initialize(self.reader, 'fixture', page_size=1)
        with patch('subprocess.run', return_value=response(page(1, 1000, 1, False))):
            self.stream = self.queue.enable('A')['id']

    def test_three_pages_interrupt_restart_lower_id(self):
        for n, at in [(11, 1999), (10, 2000)]:
            with patch('subprocess.run', side_effect=[response(page(n, at)), OSError()]):
                state = Collector(self.queue.root).collect()['streams'][0]
                self.assertEqual(state['error_code'], 'reader_unavailable')
                self.assertEqual((state['read_cursor'], state['captured_cursor'], state['snapshot_high']), (11, 1, 12))
                self.assertEqual((state['page_time'], state['page_id']), (at, n))
        with patch('subprocess.run', return_value=response(page(12, 2001, more=False))) as read:
            state = Collector(self.queue.root).collect()['streams'][0]
            self.assertIsNone(state['error_code'])
            self.assertEqual(state['captured_cursor'], 12)
            command = read.call_args.args[0]
            for arg, expected in (('--after-local-id', '1'), ('--through-local-id', '12'),
                                  ('--page-after-time', '2000'), ('--page-after-local-id', '10')):
                self.assertEqual(command[command.index(arg) + 1], expected)
        self.assertEqual([e['message']['local_id'] for e in self.queue.pending()['events']], [11, 10, 12])

    def test_bounds_duplicates_frozen_high_and_wrong_time(self):
        with patch('subprocess.run', side_effect=[response(page(11, 1999)), OSError()]):
            self.queue.collect()
        for bad in (page(12, 1998), page(1, 2000), page(13, 2000), page(10, 2000, 13),
                    page(11, 2000), dict(page(10, 2000), next=dict(time=2000, local_id=12))):
            with patch('subprocess.run', return_value=response(bad)):
                status = self.queue.collect()
                self.assertTrue(status['streams'][0]['error_code'])
                self.assertEqual(status['pending_count'], 1)

    def test_no_empty_transaction_and_atomic_queue_cursor(self):
        connect = sqlite3.connect
        statements = []

        def trace(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        empty = dict(page(1, 1, 1, False), messages=[], next=None)
        with patch('sqlite3.connect', side_effect=trace), patch('subprocess.run', return_value=response(empty)):
            self.queue.collect()
        self.assertFalse([s for s in statements if s.startswith('BEGIN')])
        with patch('sqlite3.connect', side_effect=trace), patch('subprocess.run', return_value=response(page(12, 2, more=False))):
            self.queue.collect()
        self.assertEqual([s for s in statements if s.startswith('BEGIN')], ['BEGIN IMMEDIATE'])
        changes = statements[statements.index('BEGIN IMMEDIATE'):statements.index('COMMIT')]
        self.assertTrue(any(s.startswith('INSERT INTO outbox') for s in changes))
        self.assertTrue(any(s.startswith('UPDATE streams SET read_cursor') for s in changes))

    def test_lost_ack_and_receipt_recovery(self):
        with patch('subprocess.run', return_value=response(page(12, 2, more=False))):
            self.queue.collect()
        events = self.queue.pending()['events']
        upload = Uploader(self.queue)
        credentials = dict(protocol=VERSION, device_id=str(uuid.uuid4()), source_account='fixture', auth_version=1)
        with patch.object(upload, '_config', return_value=dict(credentials=credentials)), patch.object(
                upload, '_session'), patch.object(upload, '_request', side_effect=CollectionError('offline', 'fixture')):
            upload.upload()
        queue = Collector(self.queue.root)
        stream = queue.status()['streams'][0]
        self.assertTrue(stream['delivery_unknown'])
        self.assertIsNone(stream['delivered_cursor'])
        self.assertEqual(events, queue.pending()['events'])
        receipts = [dict(state='stored', payload_hash=digest(e), binding_id=str(uuid.uuid4()),
                         event_id=e['event_id']) for e in events]
        Uploader(queue).record_receipt(events, dict(protocol=VERSION, generation=str(uuid.uuid4()), receipts=receipts))
        state = queue.status()['streams'][0]
        self.assertFalse(state['delivery_unknown'])
        self.assertEqual(state['delivered_cursor'], 12)

    def test_staging_content_identity_and_lifetimes(self):
        data = b'same synthetic media'
        a, b = [self.queue.root / self.queue._stage_media_bytes(str(uuid.uuid4()), 0, data, 100)[-1]
                for _ in range(2)]
        self.assertTrue(a.samefile(b))
        a.unlink()
        self.assertEqual(b.read_bytes(), data)
        b.write_bytes(b'changed')
        c = self.root / 'third'
        media_stage.decoded(c, data)
        self.assertEqual(c.read_bytes(), data)
        if sys.platform == 'darwin':
            from integrations import snapshot_io
            with patch.object(snapshot_io, 'clone', wraps=snapshot_io.clone) as clone:
                media_stage.copy(c, a)
                clone.assert_called_once()
            self.assertEqual(a.read_bytes(), data)
            self.assertFalse(a.samefile(c))

    def test_enqueue_and_earlier_deadline_interrupt_idle_wait(self):
        store = MirrorStore(self.root / 'fixture.sqlite3')
        store.initialize(dict(wechat_talker='A', feishu_chat_id='fixture'))
        message = store.upsert_message('A:1', page(1, 1)['messages'][0], 'file')
        with closing(QueueWake(store)) as wake:
            self.assertEqual(next_retry_delay(store, 1), float('inf'))
            for enqueue in (True, False):
                def change():
                    with store.connect() as db:
                        if enqueue:
                            db.execute("""INSERT INTO media_jobs(message_id,media_type,state,attempts,updated_at,created_at)
                                          VALUES(?,'file','pending',4,?,?)""", (message, time.time(), time.time()))
                        else:
                            db.execute('UPDATE media_jobs SET updated_at=0')
                timer = threading.Timer(.05, change)
                timer.start()
                try:
                    self.assertTrue(wake.wait_change(2))
                finally:
                    timer.join()
                delay = next_retry_delay(store, 1)
                if enqueue:
                    self.assertTrue(0 < delay <= 15)
                else:
                    self.assertEqual(delay, 0)


class Protocol(unittest.TestCase):
    def test_fallback_matrix(self):
        value = page(12, 1, more=False)
        with tempfile.TemporaryDirectory() as tmp:
            client = rpc.Client(Path(tmp) / 'absent', 'fixture')
            with patch('subprocess.run', return_value=response(value)) as run:
                self.assertEqual(client.page(talker='A'), value)
                for fault in ([dict(contracts=[])], [dict(contracts=['ordered_sync_v1']), ConnectionResetError()],
                              [dict(contracts=['ordered_sync_v1']), rpc.RPCError('method_not_found')]):
                    with patch.object(client, 'connect'), patch.object(client, '_call', side_effect=fault):
                        self.assertEqual(client.page(talker='A'), value)
                self.assertEqual(run.call_count, 4)
                for error in ('shard_uncovered', 'source_gap', 'lease_timeout', 'source_collision'):
                    with patch.object(client, 'connect'), patch.object(client, '_call', side_effect=rpc.RPCError(error)):
                        with self.assertRaisesRegex(rpc.RPCError, error):
                            client.page(talker='A')
                self.assertEqual(run.call_count, 4)
            req = dict(kind='image', talker='A', local_id=1, server_id=1, create_time=1)
            image = dict(req, contract='image_resource_v1', resources=[])
            with patch.object(client, 'connect'), patch.object(client, '_call', return_value=dict(contracts=[])), patch(
                    'subprocess.run', return_value=response(image)) as run:
                self.assertEqual(client.media_batch([req]), [image])
                self.assertEqual(run.call_args.args[0][1], 'image-resource')
            with patch.object(sys, 'platform', 'win32'), patch.dict(os.environ, W2F_READERD_RUNTIME=tmp):
                self.assertIsNone(rpc.native('rion-wechat-cli'))
                self.assertIsNone(rpc.native('wda-reader'))

    def test_disconnect_mid_subscription_reconciles_via_p0(self):
        client = rpc.Client('fixture', 'fixture-reader')
        proc = Mock(stdout=[b'{"change":true}\n'])
        proc.wait.return_value = 0
        with patch.object(client, 'connect') as channel, patch.object(client, '_call', side_effect=[
                dict(contracts=['ordered_sync_v1'], features=['change_stream_v1']), dict(subscribed=True)]), patch(
                'subprocess.Popen') as launch:
            channel.return_value.__enter__.return_value = (Mock(), [b'{"method":"watch.change","params":{"change":true}}\n'])
            launch.return_value.__enter__.return_value = proc
            stream = client.subscribe(['A'], 'eco', 90)
            self.assertEqual(next(stream), dict(change=True))
            self.assertEqual(next(stream), dict(change=True))
            self.assertEqual(launch.call_args.args[0], ['fixture-reader', 'watch-changes', '--profile-mode', 'eco', '--interval', '90'])
            stream.close()

    def test_presets_and_large_wal(self):
        for mode, window, cap, active, idle in [
                ('balanced', (.3, 1), 3, 30, 300), ('eco', (1, 3), 10, 300, 300), ('fast', (.2, .5), 3, 30, 30)]:
            state = kqueue_watch.Epochs(0, mode)
            self.assertEqual((state.window, state.interval, state.idle), (window, active, idle))
            state.large = True
            self.assertEqual(state.window, (3, 5))
            state.large = False
            for _ in range(8):
                state.finish(False)
            self.assertEqual(state.window, (cap, cap))
            state.finish(True)
            self.assertEqual(state.window, window)
            self.assertEqual(kqueue_watch.Epochs(0, mode, 90).interval, 90)

    def test_meter_midnight_unavailable_percentiles_and_rates(self):
        service = NS(stats=Counter(classes=dict(HOT=1), snapshot_attempts=4, fence_retries=1,
                                   watch_scans=10, noise_filtered=9), warning=None, profile_mode='eco')
        with patch.object(reader_stats, 'written', side_effect=[10, 18, 25, 27, None]), patch.object(
                reader_stats.time, 'strftime', side_effect=['a', 'a', 'b', 'b', 'b']):
            meter = reader_stats.Meter()
            first = meter.report(service)
            self.assertIsNone(first['capture_p50_ms'])
            self.assertEqual(first['today_write_bytes'], 8)
            self.assertEqual(first['fence_retry_rate'], .25)
            self.assertEqual(first['noise_filter_rate'], .9)
            self.assertIn('不含 APFS 元数据与 CoW 间接写入', first['write_scope'])
            self.assertEqual(meter.report(service)['today_write_bytes'], 0)
            meter.record(list(range(1, 101)))
            service.warning = 'shard_uncovered'
            current = meter.report(service)
            self.assertEqual((current['capture_p50_ms'], current['capture_p95_ms']), (50, 95))
            self.assertEqual(current['today_write_bytes'], 2)
            self.assertTrue(current['degraded'])
            self.assertIsNone(meter.report(service)['today_write_bytes'])

    def test_retry_timing_and_remote_floor(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(relay.SCHEMA)
            self.assertIsNone(relay_media.next_attempt_at(db))
            db.execute("INSERT INTO relay_media(binding,event,expires,ciphertext,ready) VALUES('A','e',9999,X'00',1)")
            for now, delay in enumerate((1, 2, 5, 15, 60, 60, 90), 1):
                with patch.object(relay_media, 'attempt', return_value=('media_retry', 90 if now == 7 else 0)), patch(
                        'client.relay_media.time.time', return_value=now * 100):
                    self.assertTrue(relay_media.step(db, None, None, dict(binding_id='A'), None, now*100, Counter()))
                    self.assertEqual(relay_media.next_attempt_at(db), now * 100 + delay)

    def test_manifest_and_unreviewed_media_seams(self):
        self.assertTrue({'reader_stats', 'reader_media', 'readerd_client'} <= set(install_reader_sync.EXTENSIONS))
        source = ('class DatabaseSet: pass\ndef resolve_username(db, t): return t\n'
                  'def hardlink_resources(db, query, kind, extra, paths): return sqlite3.connect("fixture")')
        tree = ast.parse(source)
        with self.assertRaisesRegex(RuntimeError, 'media snapshot'):
            install_reader_sync.check_readerd(source, tree, tree.body[0])

    def test_relay_prefetch_only_ready_authorized_binding(self):
        state = dict(reader='fixture', local_key='a'*64)
        with closing(sqlite3.connect(':memory:')) as db, patch.object(rpc, 'native') as native:
            db.row_factory = sqlite3.Row
            db.executescript(relay.SCHEMA)
            for n in range(4):
                scope = 'A' if n != 3 else 'B'
                event = str(n)
                relay_media.stage(db, state, page(n+1, 5)['messages'][0],
                                  dict(binding_id=scope, event=event, media_expires=int(time.time()) + 10,
                                       media_kind='image'))
                if n != 2:
                    db.execute('UPDATE relay_media SET ready=1 WHERE event=?', (event,))
            rows = db.execute("SELECT * FROM relay_media WHERE binding='A' ORDER BY event").fetchall()
            native.return_value.media_batch.return_value = [dict(resources=[1]), dict(resources=[2])]
            cache = {}
            self.assertEqual(relay_media.batch_resources(db, state, rows[0], 'room', cache), [1])
            self.assertEqual(relay_media.batch_resources(db, state, rows[1], 'room', cache), [2])
            native.return_value.media_batch.assert_called_once()
            self.assertEqual([r['local_id'] for r in native.return_value.media_batch.call_args.args[0]], [1, 2])

    def test_relay_loop_wakes_before_long_interval_and_closes_listener(self):
        args = NS(interval=300, rounds=2, cleanup_only=False)
        times = []

        def tick(current):
            times.append(time.monotonic())
            current._expiry = current._next_attempt = None
            current._more_pages = False
            if len(times) == 1:
                threading.Timer(.05, current._wake.set).start()
            return {}

        with patch.object(relay.pairing, 'run', side_effect=tick), patch('builtins.print'), patch.object(
                rpc.Listener, 'close') as close:
            self.assertEqual(relay.run(args), 0)
            close.assert_called_once()
        self.assertLess(times[1] - times[0], 2)

    def test_relay_deadline_honors_earlier_job_and_pause(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(relay.SCHEMA)
            for scope, resume in [('A', 60), ('B', 5)]:
                db.execute("""INSERT INTO relay_media(binding,event,expires,ciphertext,ready,resume)
                              VALUES(?,'example',1000,X'00',1,?)""", (scope, resume))
            self.assertEqual(relay_media.next_attempt_at(db), 5)
            db.execute("INSERT INTO pauses VALUES('B', 100)")
            self.assertEqual(relay_media.next_attempt_at(db), 60)
            db.execute("UPDATE relay_media SET resume=1 WHERE binding='A'")
            self.assertEqual(relay_media.next_attempt_at(db), 1)
