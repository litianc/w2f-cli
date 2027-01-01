"""Exercise reader → staging → persisted receipts → fake lark-cli."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agents import wechat_feishu_mirror as mirror
from agents.storage import MirrorStore
from integrations.video_media import is_video
from tests.test_recovery import History
from tests.video_fixture import JPEG, MP4


class ContainerHeaders(unittest.TestCase):
    def test_large_padding_before_movie_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'padded.mp4'
            padding = (5000).to_bytes(4, 'big') + b'free' + bytes(4992)
            path.write_bytes(MP4[:28] + padding + MP4[36:])
            self.assertTrue(is_video(path))
            path.write_bytes(MP4[:28] + padding + MP4[36:45])
            self.assertFalse(is_video(path))

    def test_suffix_and_container_must_match(self):
        webm = b'\x1a\x45\xdf\xa3\x87\x42\x82\x84webm\x18\x53\x80\x67\x81\x00'
        mkv = webm.replace(b'\x87\x42\x82\x84webm', b'\x8b\x42\x82\x88matroska')
        avi = b'RIFF\x18\x00\x00\x00AVI LIST\x0c\x00\x00\x00hdrlavihdata'
        bmff = MP4[:64]  # ftyp, free and the complete first mdat
        valid = {'MP4': bmff, 'MoV': bmff.replace(b'isom', b'qt  '),
                 'm4v': bmff.replace(b'isom', b'M4V '), 'avi': avi, 'webm': webm, 'mkv': mkv}
        with tempfile.TemporaryDirectory() as tmp:
            for suffix, data in valid.items():
                path = Path(tmp) / ('clip.' + suffix)
                with self.subTest(suffix=suffix):
                    path.write_bytes(data)
                    self.assertTrue(is_video(path))
                    for bad in (b'', data[:8], data[:-1], JPEG, b'GIF89a', b'BM' + bytes(30),
                                b'\x89PNG\r\n\x1a\n', avi.replace(b'AVI ', b'WEBP'), b'unknown'):
                        path.write_bytes(bad)
                        self.assertFalse(is_video(path), bad)
            for suffix, data in (('jpg', MP4), ('webm', mkv), ('mkv', webm), ('avi', MP4),
                                 ('mp4', webm), ('mp4', MP4[:28]), ('mp4', MP4.replace(b'mdat', b'junk')),
                                 ('mp4', MP4.replace(b'isom', b'heic')), ('mp4', MP4.replace(b'mp41', b'avif'))):
                path = Path(tmp) / ('clip.' + suffix)
                path.write_bytes(data)
                self.assertFalse(is_video(path), (suffix, data))


class VideoDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stage = self.root / 'stage'
        self.stage.mkdir()
        self.other = self.stage / 'other.mp4'
        self.other.write_bytes(JPEG)
        self.config = dict(binding_id=1, wechat_talker='room', feishu_chat_id='chat',
                           lark_profile='fixture', initial_cursor=10, media_dir=str(self.stage),
                           data_dir=str(self.root), sender_map={'fixture': '测试'})
        self.row = dict(talker='room', local_id=11, create_time=11, kind_name='video',
                        sender_wxid='fixture', text='[视频]')
        self.following = dict(self.row, local_id=12, create_time=12, kind_name='text', text='下一条')
        self.store = MirrorStore(self.root / 'state.db')
        self.store.initialize(self.config)
        self.store.set_control(1, 'running')
        self.calls = []
        self.paths = []
        for mock in (patch.dict(os.environ, W2F_MEDIA_DIR=str(self.stage)),
                     patch.object(mirror, 'WECHAT_READER', self.root / 'fake-reader'),
                     patch.object(mirror.subprocess, 'run', side_effect=self.cli),
                     patch.object(mirror, 'video_cover', side_effect=self.cover)):
            mock.start()
            self.addCleanup(mock.stop)

    def cli(self, cmd, **kwargs):
        if cmd[1] == 'media':
            data = dict(resources=[dict(local_paths=list(map(str, self.paths)))])
        else:
            self.assertIn('im', cmd)
            self.calls.append(cmd)
            data = dict(message_id=f'om_{len(self.calls)}')
        return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(data=data)), '')

    def cover(self, path):
        cover = path.with_suffix('.cover.jpg')
        cover.write_bytes(JPEG)
        return cover

    def assert_placeholder(self):
        self.assertEqual(mirror.recover_once(self.config, self.store, History([self.row, self.following])), 2)
        self.assertFalse(any('--video' in cmd or '--file' in cmd for cmd in self.calls))
        self.assertIn('[视频资源不可用', ' '.join(self.calls[-2]))
        self.assertIn('下一条', ' '.join(self.calls[-1]))
        self.assertEqual(self.store.get_cursor(), 12)
        self.assertEqual(self.store.recovery(1)['phase'], 'idle')
        self.assertEqual(self.store.message_state('room:11'), 'placeholder')
        self.assertEqual(self.store.message_state('room:12'), 'sent')
        with self.store.connect() as db:
            job, = db.execute('SELECT * FROM media_jobs').fetchall()
            self.assertEqual((job['media_type'], job['state']), ('video', 'placeholder'))
            self.assertTrue(job['error'].startswith('resource_invalid:'))
            self.assertFalse(db.execute("SELECT 1 FROM deliveries WHERE state IN ('sending','uncertain')").fetchone())
        self.assertEqual(list(self.stage.iterdir()), [self.other])

    def invalid_reader(self, filename):
        path = self.root / filename
        path.write_bytes(JPEG)
        self.paths = [path]
        with self.assertRaisesRegex(mirror.CliError, '^resource_invalid:') as caught:
            mirror.stage_media(self.row, 'video')
        self.assertFalse(caught.exception.uncertain)
        self.assert_placeholder()
        self.assertEqual(path.read_bytes(), JPEG)
        with self.store.connect() as db:
            db.execute("UPDATE media_jobs SET state='pending', updated_at=0")
        mirror.retry_media_jobs(self.config, self.store)
        self.assertFalse(any('--video' in cmd for cmd in self.calls))
        self.assertEqual(list(self.stage.iterdir()), [self.other])

    def test_cover_only(self):
        self.invalid_reader('cover.jpg')

    def test_renamed_jpeg(self):
        self.invalid_reader('fake.mp4')

    def test_cli_rejects_invalid_body_without_invoking_subprocess(self):
        with self.assertRaisesRegex(mirror.CliError, '^resource_invalid:') as caught:
            mirror.run_lark(self.config, ['+messages-send', '--chat-id', 'chat', '--video',
                                          str(self.other), '--video-cover', str(self.other)])
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.other.read_bytes(), JPEG)

    def test_valid_video_and_cover(self):
        jpg, clip = self.root / 'large.jpg', self.root / 'clip.MP4'
        jpg.write_bytes(JPEG)
        clip.write_bytes(MP4)
        self.paths = [jpg, clip]
        mirror.recover_once(self.config, self.store, History([self.row]))
        cmd, = [cmd for cmd in self.calls if '--video' in cmd]
        self.assertTrue(cmd[cmd.index('--video') + 1].endswith('.mp4'))
        self.assertTrue(cmd[cmd.index('--video-cover') + 1].endswith('.cover.jpg'))
        self.assertEqual(self.store.message_state('room:11'), 'sent')
        self.assertEqual(list(self.stage.iterdir()), [self.other])

    def test_body_replaced_while_making_cover(self):
        path = self.root / 'clip.mp4'
        path.write_bytes(MP4)
        self.paths = [path]

        def replace(staged):
            staged.write_bytes(JPEG)
            return self.cover(staged)

        with patch.object(mirror, 'video_cover', side_effect=replace):
            self.assert_placeholder()
        self.assertEqual(path.read_bytes(), MP4)

    def test_downloaded_jpeg_is_removed(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = JPEG
        response.headers = {'Content-Type': 'video/mp4'}
        self.row['text'] = '<video url="https://example.test/movie"/>'
        with patch.object(mirror.urllib.request, 'urlopen', return_value=response):
            self.assert_placeholder()

    def test_invalid_local_candidate_still_allows_valid_download(self):
        path = self.root / 'partial.mp4'
        path.write_bytes(b'')
        self.paths = [path]
        self.row['text'] = '<video url="https://example.test/movie"/>'
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = MP4
        response.headers = {'Content-Type': 'video/mp4'}
        with patch.object(mirror.urllib.request, 'urlopen', return_value=response) as download:
            mirror.recover_once(self.config, self.store, History([self.row]))
        download.assert_called_once()
        self.assertEqual(sum('--video' in cmd for cmd in self.calls), 1)
        self.assertEqual(self.store.message_state('room:11'), 'sent')
        self.assertEqual(path.read_bytes(), b'')
        self.assertEqual(list(self.stage.iterdir()), [self.other])

    def test_frozen_payload_is_checked_before_retry(self):
        self.store.upsert_message('room:11', self.row, 'video', binding_id=1)
        msg = self.store.message('room:11', 1)
        target = ['+messages-send', '--chat-id', 'chat', '--video']
        stale = target + [str(self.other)]
        self.store.prepare_delivery(msg['id'], 'media', stale, 'fixture-key')
        clip = self.root / 'new.mp4'
        clip.write_bytes(MP4)
        with patch.object(mirror, 'run_lark') as send:
            with self.assertRaisesRegex(mirror.CliError, '^resource_invalid:'):
                mirror.send_part(self.config, self.store, msg, 'media', target + [str(clip)])
            self.assertIsNone(self.store.delivery(msg['id'], 'media')['attempted_at'])
            self.store.set_delivery(msg['id'], 'media', 'uncertain')
            with self.assertRaises(mirror.DeliveryUncertain):
                mirror.send_part(self.config, self.store, msg, 'media', target + [str(clip)])
            self.assertEqual(self.store.delivery(msg['id'], 'media')['state'], 'uncertain')
            send.assert_not_called()
        self.assertEqual(self.other.read_bytes(), JPEG)
        self.assertEqual(clip.read_bytes(), MP4)
