"""Offline video recovery using the real SQLite queue and synthetic media only."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from agents import image_original, manage, media_retry, storage, video_messages
from agents import wechat_feishu_mirror as mirror
from integrations import media_stage, wda_reader
from integrations.queue_wake import QueueWake
from tests.test_recovery import History
from tests.video_fixture import JPEG, MP4


class VideoAutofill(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.stage = self.root / 'stage'
        self.stage.mkdir()
        self.src = self.cache / 'clip.mp4'
        self.row = dict(talker='room', local_id=11, server_id=911, create_time=111,
                        kind_name='video', local_type=43, sender_wxid='sender', text='[视频]')
        self.config = dict(binding_id=1, wechat_talker='room', feishu_chat_id='chat',
                           lark_profile='fake', lark_app_id='app', initial_cursor=10,
                           sender_map={'sender': '甲'}, media_dir=str(self.stage),
                           resource_roots=[str(self.cache)], video_wait_seconds=0,
                           wechat_reader='wx_cli_reader')
        self.store = storage.MirrorStore(self.root / 'state.db')
        self.store.initialize(self.config)
        self.store.set_control(1, 'running')
        self.manager = manage.Manager(self.store, self.root / 'config.json')
        self.now = 1000
        self.sent, self.probes, self.uploads = [], [], []
        self.paths = []
        self.on_sleep = self.on_upload = None
        self.process = subprocess.run
        self.real_cover = mirror.video_cover
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now, sleep=self.sleep)
        for module in (mirror, storage, media_retry, image_original, video_messages):
            self.mock(module, 'time', clock)
        self.mock(mirror, 'run_lark', self.send)
        self.mock(mirror, 'video_cover', self.cover)
        self.mock(mirror.subprocess, 'run', self.reader)
        self.mock(mirror, 'wechat_cache_paths', unittest.mock.Mock(side_effect=AssertionError('cache scan')))
        self.mock(mirror.urllib.request, 'urlopen', unittest.mock.Mock(side_effect=AssertionError('network')))

    def mock(self, obj, name, value):
        p = patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def reader(self, cmd, **kwargs):
        self.assertEqual(cmd[0], self.config['wechat_reader'])
        self.assertEqual(cmd[1:7], ['media', '--talker', 'room', '--local-id', '11', '--include-local-paths'])
        self.assertEqual(cmd[cmd.index('--server-id') + 1], '911')
        self.probes.append((self.now, kwargs['timeout']))
        return SimpleNamespace(returncode=0, stdout=json.dumps(dict(data=dict(resources=[
            dict(local_paths=list(map(str, self.paths)))]))))

    def cover(self, path):
        cover = path.with_suffix('.cover.jpg')
        cover.write_bytes(JPEG)
        return cover

    def sleep(self, delay):
        self.assertGreater(delay, 0)
        self.now += delay
        if self.on_sleep:
            self.on_sleep()

    def send(self, config, args):
        self.sent.append(args)
        if '--video' in args:
            self.assertEqual(args[5], '--video-cover')
            self.assertTrue(Path(args[4]).is_relative_to(self.stage.resolve()))
            with Image.open(args[6]) as image:
                self.assertEqual(image.format, 'JPEG')
                image.load()
            self.uploads.append(Path(args[4]).read_bytes())
            if self.on_upload:
                return self.on_upload()
        return {'data': {'message_id': f'om_{len(self.sent)}'}}

    def deliver(self, *following):
        mirror.recover_once(self.config, self.store, History([self.row, *following]))

    def retry(self):
        mirror.retry_media_jobs(self.config, storage.MirrorStore(self.store.path))

    def job(self):
        with self.store.connect() as db:
            job, = db.execute('SELECT * FROM media_jobs')
            return dict(job)

    def delay(self):
        return image_original.next_retry_delay(self.store, 1)

    def manual(self):
        return self.manager.post('media-failures', dict(op='retry', id=self.job()['id']))

    def ready(self):
        self.src.write_bytes(MP4)
        self.paths = [self.src]

    def assert_clean(self):
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_default_grace_cover_then_body_direct(self):
        self.config.pop('video_wait_seconds')
        jpg = self.cache / 'cover.jpg'
        jpg.write_bytes(JPEG)
        self.paths = [jpg]
        def arrive():
            self.on_sleep = None
            self.ready()
        self.on_sleep = arrive
        self.deliver()
        self.assertEqual([t for t, _ in self.probes], [1000, 1000.5])
        self.assertEqual(self.uploads, [MP4])
        self.assertEqual(self.sent[-1][:3], ['+messages-send', '--chat-id', 'chat'])
        self.assertIsNone(self.store.delivery(self.job()['message_id'], 'fallback'))
        self.assertEqual((self.job()['state'], self.delay()), ('uploaded', float('inf')))
        self.assert_clean()

    def test_tail_probe_after_oversleep_is_bounded(self):
        self.config.update(video_wait_seconds=.25)
        self.row['size'] = len(MP4)
        def arrive():
            self.now += .01
            self.ready()
        self.on_sleep = arrive
        self.deliver()
        self.assertEqual(len(self.probes), 2)
        self.assertGreater(self.probes[-1][0], 1000.25)
        self.assertLessEqual(self.probes[-1][1], .101)
        self.assertEqual(self.uploads, [MP4])

    def test_stop_precedes_tail_and_restart_does_not_extend_window(self):
        self.config.update(video_wait_seconds=.5, _guard=True)
        self.on_sleep = lambda: self.store.set_control(1, 'stopped')
        with self.assertRaises(mirror.ControlChanged):
            self.deliver()
        self.assertEqual((len(self.probes), self.sent, self.store.get_cursor()), (1, [], 10))
        self.store.set_control(1, 'running')
        self.now += 1
        self.deliver()
        self.assertEqual((len(self.probes), self.now, self.job()['state']), (2, 1001.5, 'auto'))

    def test_signal_interrupts_sleep_without_tail_or_placeholder(self):
        self.config['video_wait_seconds'] = 1
        def stop():
            raise KeyboardInterrupt
        self.on_sleep = stop
        with self.assertRaises(KeyboardInterrupt):
            self.deliver()
        self.assertEqual((len(self.probes), self.sent, self.store.get_cursor()), (1, [], 10))

    def test_timeout_follows_text_and_only_due_task_replies_once(self):
        self.config.pop('video_wait_seconds')
        self.row['text'] = '<videomsg cdnvideourl="https://example.invalid/video"/>'
        following = dict(self.row, local_id=12, create_time=112, kind_name='text', text='下一条')
        self.deliver(following)
        self.assertEqual((len(self.probes), self.now, self.store.get_cursor()), (11, 1005, 12))
        self.assertIn('补发', self.sent[0][4])
        self.assertIn('下一条', self.sent[1][4])
        job = self.job()
        self.assertEqual((job['state'], job['parent_id'], job['attempts'], job['next_attempt_at']),
                         ('auto', 'om_1', 0, 1035))
        self.assertEqual(json.loads(job['retry_delays']), [30, 120, 600, 1800])
        self.assertEqual(self.manager.get('media-failures')[0]['next_attempt_at'], 1035)
        self.now = 1034.99
        self.retry()
        self.assertEqual(len(self.probes), 11)
        self.ready()
        self.now = 1035
        with patch.object(Path, 'rglob', side_effect=AssertionError), patch.object(Path, 'glob', side_effect=AssertionError):
            self.retry()
        self.retry()
        self.deliver(following)
        self.assertEqual(len(self.probes), 12)
        self.assertEqual(self.sent[-1][:4], ['+messages-reply', '--message-id', 'om_1', '--video'])
        self.assertEqual(self.sent[-1][-1], mirror.delivery_key(self.config, 'room:11', 'video-attachment'))
        self.assertEqual((self.job()['state'], self.job()['attempts'], self.uploads), ('uploaded', 1, [MP4]))
        self.assertEqual(self.store.message_state('room:11'), 'sent')
        self.assertEqual(self.src.read_bytes(), MP4)
        self.assert_clean()

    def test_invalid_candidates_and_truncation_back_off_to_manual(self):
        self.config.update(video_retry_delays=[1, 2, 3, 4, 5, 6])
        self.deliver()
        for i, (name, data) in enumerate([('cover.jpg', JPEG), ('cover.png', MP4), ('fake.mp4', JPEG),
                                         ('zero.mp4', b''), ('head.mp4', MP4[:18]), ('short.mp4', MP4[:-1])]):
            self.assertEqual(self.delay(), i+1)
            self.now += self.delay()
            path = self.cache / name
            path.write_bytes(data)
            self.paths = [path]
            self.retry()
            self.assertEqual((self.job()['attempts'], self.uploads), (i+1, []))
            self.assertEqual(path.read_bytes(), data)
            self.assert_clean()
        self.assertEqual((self.job()['state'], self.delay()), ('manual', float('inf')))
        self.ready()
        self.manual()
        self.retry()
        self.assertEqual(self.uploads, [MP4])

    def test_metadata_survives_restart_and_rejects_wrong_size(self):
        self.row['size'] = str(len(MP4)+1)
        self.ready()
        self.deliver()
        self.now += 30
        self.retry()
        self.assertEqual((self.job()['attempts'], self.delay(), self.uploads), (1, 120, []))
        self.assertEqual(video_messages.expected_size(dict(text='<msg><videomsg length="12" thumbsize="2"/></msg>')), 12)
        self.assertIsNone(video_messages.expected_size(dict(size=True, text='<videomsg playlength="1"/>')))
        self.assert_clean()

    def test_growth_and_same_size_rewrite_during_stability_check(self):
        self.deliver()
        for grow in (True, False):
            self.ready()
            self.now += self.delay()
            def change():
                if grow:
                    self.src.write_bytes(MP4 + b'partial')
                else:
                    ns = self.src.stat().st_mtime_ns + 1_000_000_000
                    os.utime(self.src, ns=(ns, ns))
            self.on_sleep = change
            self.retry()
            self.assertEqual(self.uploads, [])
            self.assert_clean()
        self.assertEqual(self.delay(), 600)

    def test_change_across_copy_and_during_cover(self):
        self.row['text'] = f'<msg><videomsg length="{len(MP4)}"/></msg>'
        self.deliver()
        self.ready()
        original = media_stage.copy
        def mutate(source, target, limit):
            original(source, target, limit)
            self.src.write_bytes(MP4 + b'partial')
        self.now += self.delay()
        with patch.object(media_stage, 'copy', side_effect=mutate):
            self.retry()
        self.assert_clean()
        self.ready()
        def truncate(path):
            path.write_bytes(MP4[:-1])
            return self.cover(path)
        self.now += self.delay()
        with patch.object(mirror, 'video_cover', side_effect=truncate):
            self.retry()
        self.assertEqual((self.uploads, self.delay()), ([], 600))
        self.assert_clean()

    def test_bad_cover_never_falls_back_to_file_upload(self):
        self.ready()
        with patch.object(mirror, 'video_cover', return_value=None):
            self.deliver()
        def bad(path):
            target = path.with_suffix('.cover.jpg')
            target.write_bytes(b'bad')
            return target
        self.now += self.delay()
        with patch.object(mirror, 'video_cover', side_effect=bad):
            self.retry()
        self.assertEqual(len(self.sent), 1)
        self.assertIn('--text', self.sent[0])
        self.assert_clean()

    def test_unauthorized_traversal_junction_or_inner_link(self):
        self.deliver()
        nested = self.cache / 'nested'
        nested.mkdir()
        (nested / 'clip.mp4').write_bytes(MP4)
        outside = self.root / 'other.mp4'
        outside.write_bytes(MP4)
        link = self.cache / 'link'
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(nested), str(link))
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(nested, target_is_directory=True)
        for path in (outside, nested / '..' / 'nested' / 'clip.mp4', link / 'clip.mp4'):
            self.paths = [path]
            self.now += self.delay()
            self.retry()
            self.assertEqual(self.uploads, [])
        self.assert_clean()

    def test_system_prefix_aliases_clone_and_copy_fallback(self):
        from integrations import snapshot_io
        for base in (('/var/tmp', '/tmp') if sys.platform == 'darwin' else (None,)):
            with tempfile.TemporaryDirectory(dir=base) as tmp:
                path = Path(tmp) / 'clip.mp4'
                path.write_bytes(MP4)
                self.paths = [path]
                row = dict(self.row, media_dir=str(self.stage), resource_roots=[str(path.parent.resolve())],
                           _reader=self.config['wechat_reader'])
                with patch.object(snapshot_io, 'clone', side_effect=OSError) as clone:
                    staged, _ = mirror.stage_media(row, 'video')
                    if sys.platform == 'darwin' and path.stat().st_dev == self.stage.stat().st_dev:
                        clone.assert_called_once()
                    else:
                        clone.assert_not_called()
                self.assertEqual(Path(staged).read_bytes(), MP4)
                video_messages.discard(staged)
                self.assertEqual(path.read_bytes(), MP4)

    def test_empty_queue_and_manager_early_wake(self):
        self.assertEqual(self.delay(), float('inf'))
        self.deliver()
        with closing(QueueWake(self.store)) as wake:
            timer = threading.Timer(.05, self.manual)
            timer.start()
            try:
                self.assertTrue(wake.wait_change(3))
            finally:
                timer.join()
        self.assertEqual(self.delay(), 0)
        self.ready()
        self.retry()
        self.assertEqual((self.uploads, self.delay()), ([MP4], float('inf')))

    def test_config_roundtrip_empty_and_disabled_retry(self):
        self.config.update(video_retry_delays=[])
        manage.write_runtime_config(self.config, self.manager.config_path)
        loaded = manage.read_config(self.manager.config_path)
        self.assertEqual((loaded['video_wait_seconds'], loaded['video_retry_delays']), (0, []))
        self.assertFalse(media_retry.policy(dict(media_auto_retry_enabled=False), 'video-attachment'))
        self.deliver()
        self.assertEqual((len(self.probes), self.job()['state'], self.delay()), (1, 'manual', float('inf')))

    def test_legacy_placeholder_and_manual_need_explicit_enqueue(self):
        self.deliver()
        for state in ('placeholder', 'manual'):
            with self.store.connect() as db:
                db.execute('UPDATE media_jobs SET source_ref=NULL,parent_id=NULL,next_attempt_at=NULL,state=?', (state,))
            self.retry()
            self.assertEqual(self.job()['state'], state)
            self.manual()
            if state == 'manual':
                self.ready()
            self.retry()
        self.assertEqual(self.sent[-1][:3], ['+messages-reply', '--message-id', 'om_1'])
        self.assertEqual((self.uploads, self.job()['state']), ([MP4], 'uploaded'))

    def test_lost_ack_preserves_pair_until_receipt_verified(self):
        manage.write_runtime_config(self.config, self.manager.config_path)
        self.deliver()
        self.ready()
        self.on_upload = lambda: {'data': {}}
        self.now += self.delay()
        self.retry()
        self.retry()
        self.deliver()
        job = self.job()
        path = Path(job['staging_path'])
        self.assertEqual((job['state'], self.delay(), self.uploads), ('delivery_unknown', float('inf'), [MP4]))
        self.assertEqual(path.read_bytes(), MP4)
        self.assertEqual(path.with_suffix('.cover.jpg').read_bytes(), JPEG)
        with self.assertRaises(ValueError):
            self.manual()
        verified = dict(chat_id='chat', message_id='om_verified', sender={'id': 'app'})
        with patch.object(manage, 'run_cli', return_value=[verified]):
            self.manager.post('uncertain', dict(op='receipt', confirm=True, remote_id='om_verified',
                                               message_id=job['message_id'], part='video-attachment'))
        self.assertEqual(self.job()['state'], 'uploaded')
        self.assert_clean()

    def test_legacy_unknown_receipt_stays_frozen(self):
        self.deliver()
        mid = self.job()['message_id']
        with self.store.connect() as db:
            db.execute("UPDATE media_jobs SET state='placeholder',source_ref=NULL,parent_id=NULL,next_attempt_at=NULL")
        self.store.prepare_delivery(mid, 'media', ['+messages-send', '--chat-id', 'chat'], 'legacy')
        self.store.set_delivery(mid, 'media', 'sending')
        self.manual()
        self.ready()
        self.retry()
        self.retry()
        self.assertEqual((self.job()['state'], self.uploads, self.delay()), ('delivery_unknown', [], float('inf')))

    def test_definite_rejection_replaces_snapshot_with_same_reply_key(self):
        self.deliver()
        self.ready()
        self.now += self.delay()
        def reject():
            raise mirror.CliError('definite rejection')
        self.on_upload = reject
        self.retry()
        self.assert_clean()
        self.assertEqual(self.delay(), 120)
        self.on_upload = None
        self.now += self.delay()
        self.retry()
        self.assertEqual(self.job()['state'], 'uploaded')
        self.assertEqual(self.sent[-2][-1], self.sent[-1][-1])
        self.assertNotEqual(self.sent[-2][4], self.sent[-1][4])
        self.assert_clean()

    def test_crash_between_placeholder_receipt_and_registration(self):
        with patch.object(media_retry, 'register', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.deliver()
        self.ready()
        self.deliver()
        self.assertEqual((len(self.sent), self.job()['parent_id'], self.delay()), (1, 'om_1', 30))
        self.now += 30
        self.retry()
        self.assertEqual(self.uploads, [MP4])

    def test_stop_after_probe_discards_staging(self):
        self.deliver()
        self.config['_guard'] = True
        self.ready()
        self.now += self.delay()
        self.on_sleep = lambda: self.store.set_control(1, 'stopped')
        with self.assertRaises(mirror.ControlChanged):
            self.retry()
        self.assertEqual((self.job()['state'], self.uploads), ('auto', []))
        self.assert_clean()

    def test_wrong_resource_size_is_a_definite_failure(self):
        self.ready()
        response = dict(resources=[dict(local_paths=[str(self.src)], length=len(MP4)+1)])
        with patch.object(mirror.subprocess, 'run', return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps(response))):
            with self.assertRaises(mirror.CliError) as caught:
                mirror.stage_media(dict(self.row, media_dir=str(self.stage)), 'video')
            self.assertFalse(caught.exception.uncertain)
        self.assert_clean()

    def test_leaf_symlink_and_unscoped_parent_link_are_rejected(self):
        self.ready()
        self.config.pop('resource_roots')
        alias = self.root / 'alias'
        self.paths = [alias / 'clip.mp4']
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(self.cache), str(alias))
            self.addCleanup(alias.rmdir)
        else:
            alias.symlink_to(self.cache, target_is_directory=True)
            leaf = self.cache / 'leaf.mp4'
            leaf.symlink_to(self.src)
            self.paths.append(leaf)
        self.deliver()
        self.now += self.delay()
        self.retry()
        self.assertEqual((self.job()['attempts'], self.uploads), (1, []))
        self.assertEqual(self.src.read_bytes(), MP4)
        self.assert_clean()

    def test_old_wda_row_without_digest_can_only_query_cache(self):
        digest = 'a' * 32
        self.config.update(wechat_reader='wda_reader.cmd')
        self.deliver()
        self.now += self.delay()
        def run(cmd, **kwargs):
            self.assertIn('--local-only', cmd)
            args = wda_reader.build_parser().parse_args(cmd[1:])
            return SimpleNamespace(returncode=0, stdout=json.dumps(wda_reader.cmd_media(args)))
        record = dict(type=43, videoMd5=digest, imageMd5=digest, serverId=911)
        with patch.dict(os.environ, W2F_WDA_CACHE=str(self.cache)), \
                patch.object(mirror.subprocess, 'run', side_effect=run), \
                patch.object(wda_reader, 'find_message', return_value=record), \
                patch.object(wda_reader, 'fetch_media', side_effect=AssertionError):
            self.retry()
            (self.cache / (digest + '.mov')).write_bytes(MP4)
            self.now += self.delay()
            self.retry()
        self.assertEqual(self.uploads, [MP4])

    def test_lost_direct_ack_does_not_restage_on_restart(self):
        self.ready()
        self.on_upload = lambda: {'data': {}}
        for _ in range(2):
            with self.assertRaises(mirror.DeliveryUncertain):
                self.deliver()
        self.assertEqual((len(self.probes), self.uploads, self.job()['state']), (1, [MP4], 'delivery_unknown'))
        self.assertEqual(len(list(self.stage.iterdir())), 2)

    def test_crash_after_ack_replays_cleanup_only(self):
        self.deliver()
        self.ready()
        self.now += self.delay()
        with patch.object(media_retry, 'finish', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.retry()
        self.src.unlink()
        self.retry()
        self.assertEqual((self.job()['state'], len(self.probes), self.uploads), ('uploaded', 2, [MP4]))
        self.assert_clean()

    def test_paired_rion_cli_even_when_readerd_handles_pages(self):
        self.config.update(wechat_reader='rion-wechat-cli')
        with patch.object(mirror.rpc, 'native', return_value=object()), \
                patch.object(mirror.rpc, 'lookup', side_effect=AssertionError('unsupported RPC')), \
                patch.object(mirror.rpc, 'captured'):
            self.deliver()
            self.ready()
            self.now += self.delay()
            self.retry()
        self.assertEqual(self.uploads, [MP4])

    def test_wda_video_only_one_media_fetch_then_exact_local_cache(self):
        digest = 'a' * 32
        record = dict(type=43, videoMd5=digest, imageMd5=digest, localId=11, serverId=911,
                      createTime=111, senderUsername='sender')
        self.row = wda_reader.map_row('room', record, {})
        self.config.update(wechat_reader='wda_reader.cmd', video_wait_seconds=1)
        def run(cmd, **kwargs):
            self.reader(cmd, **kwargs)
            args = wda_reader.build_parser().parse_args(cmd[1:])
            return SimpleNamespace(returncode=0, stdout=json.dumps(wda_reader.cmd_media(args)))
        with patch.dict(os.environ, W2F_WDA_CACHE=str(self.cache)), \
                patch.object(mirror.subprocess, 'run', side_effect=run), \
                patch.object(wda_reader, 'find_message', return_value=record), \
                patch.object(wda_reader, 'fetch_media', return_value=None) as fetch:
            self.deliver()
            self.now += self.delay()
            self.retry()
            (self.cache / (digest + '.mp4')).write_bytes(MP4)
            self.now += self.delay()
            self.retry()
            fetch.assert_called_once_with('/api/chat/media/video', md5=digest, username='room', server_id='911')
        self.assertEqual((len(self.probes), self.uploads), (1, [MP4]))

    def test_ffmpeg_synthetic_faststart_and_real_cover(self):
        executable = mirror.ffmpeg_executable()
        if not executable:
            self.skipTest('optional FFmpeg unavailable')
        codec = self.root / Path(executable).name
        shutil.copy2(executable, codec)
        self.process([str(codec), '-v', 'error', '-f', 'lavfi', '-i', 'color=c=green:s=32x32:r=3',
                      '-frames:v', '3', '-c:v', 'mpeg4', '-movflags', '+faststart', str(self.src)],
                     capture_output=True, check=True, timeout=15)
        data = self.src.read_bytes()
        self.paths = [self.src]
        self.src.write_bytes(data[:-4])
        self.deliver()
        self.assertEqual(self.uploads, [])
        self.src.write_bytes(data)
        self.now += self.delay()
        def run(cmd, **kwargs):
            if cmd[0] == str(codec):
                return self.process(cmd, **kwargs)
            return self.reader(cmd, **kwargs)
        with patch.object(mirror, 'ffmpeg_executable', return_value=str(codec)), \
                patch.object(mirror, 'video_cover', self.real_cover), \
                patch.object(mirror.subprocess, 'run', side_effect=run):
            self.retry()
        self.assertEqual(self.uploads, [data])
        self.assert_clean()
