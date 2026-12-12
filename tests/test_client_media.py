"""Protocol normalization, original-first staging, capacity, and v040-1..4 upgrade tests."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid

from client.collector import Collector
from client.upload import Uploader
from w2f_protocol.ingest import ProtocolError, VERSION, digest, validate_event
from w2f_protocol.media import parse_file_metadata, parse_link_metadata, parse_reply_metadata

ROOT = Path(__file__).resolve().parents[1]

READER_SCRIPT = '''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
def arg(name, default=None):
    return args[args.index(name) + 1] if name in args else default

cmd = args[0] if args else ''
if cmd == 'sync-page':
    rows = json.loads(Path(os.environ['CLIENT_MEDIA_SOURCE']).read_text(encoding='utf-8'))
    base = int(arg('--after-local-id', '0'))
    high = int(arg('--through-local-id', str(max([r['local_id'] for r in rows], default=0))))
    after = int(arg('--page-after-local-id', str(base)))
    limit = int(arg('--limit', '100'))
    rows = [r for r in rows if base < r['local_id'] <= high and r['local_id'] > after]
    page = rows[:limit]
    print(json.dumps({
        'ok': True,
        'data': {
            'contract': 'ordered_sync_v1',
            'messages': page,
            'through_local_id': high,
            'has_more': len(rows) > limit,
            'next': {'time': page[-1]['create_time'], 'local_id': page[-1]['local_id']} if len(rows) > limit else None,
        },
    }, ensure_ascii=False))
elif cmd == 'media':
    lid = arg('--local-id')
    media_map = json.loads(Path(os.environ['CLIENT_MEDIA_RESOURCES']).read_text(encoding='utf-8'))
    print(json.dumps({'ok': True, 'data': {'resources': media_map.get(lid, [])}}, ensure_ascii=False))
else:
    print(json.dumps({'ok': False, 'error': {'message': 'unsupported'}}))
    sys.exit(1)
'''


class ProtocolMediaValidationTests(unittest.TestCase):
    def _envelope(self, msg):
        return dict(
            sequence=1,
            event_id=str(uuid.uuid4()),
            stream_id=str(uuid.uuid4()),
            message=msg,
        )

    def test_validates_ordinary_and_rich_events_and_rejects_local_paths_or_nul(self):
        plain = self._envelope(dict(local_id=1, create_time=10, talker='room', kind_name='text', local_type=1, text='你好'))
        validate_event(plain)

        sha = hashlib.sha256(b'img').hexdigest()
        img = self._envelope(dict(
            local_id=2, create_time=11, talker='room', kind_name='image', local_type=3, text='[图片]',
            event_type='image',
            attachments=[dict(
                part_index=0, kind='image', filename='photo.png', content_type='image/png',
                byte_size=3, sha256=sha, thumbnail_only=False, status='pending_upload', reason='',
            )],
        ))
        validate_event(img)

        bad_local = self._envelope(dict(
            local_id=3, create_time=12, talker='room', kind_name='image', local_type=3,
            event_type='image', local_paths=['/tmp/secret.png'],
        ))
        with self.assertRaises(ProtocolError):
            validate_event(bad_local)

        bad_missing_sha = self._envelope(dict(
            local_id=4, create_time=13, talker='room', kind_name='image', local_type=3,
            event_type='image',
            attachments=[dict(
                part_index=0, kind='image', filename='photo.png', content_type='image/png',
                byte_size=3, sha256='', thumbnail_only=False, status='pending_upload', reason='',
            )],
        ))
        with self.assertRaises(ProtocolError):
            validate_event(bad_missing_sha)

        bad_nul = self._envelope(dict(
            local_id=5, create_time=14, talker='room', kind_name='link', local_type=49,
            event_type='link', link=dict(title='bad\x00title', url='https://example.com'),
        ))
        with self.assertRaises(ProtocolError):
            validate_event(bad_nul)

    def test_xml_parsers_extract_links_files_and_replies_safely(self):
        link_xml = (
            '<msg><appmsg><type>5</type><title>技术周刊 &amp; 测试</title>'
            '<des>摘要内容</des><url>https://example.com/p?a=1&amp;b=2</url></appmsg></msg>'
        )
        link = parse_link_metadata({'kind_name': 'text', 'local_type': 49, 'text': link_xml})
        self.assertEqual(link['title'], '技术周刊 & 测试')
        self.assertEqual(link['url'], 'https://example.com/p?a=1&b=2')
        self.assertEqual(link['description'], '摘要内容')

        file_xml = (
            '<msg><appmsg><type>74</type><title>季度报表.pdf</title>'
            '<appattach><totallen>2048</totallen></appattach><md5>' + ('a' * 32) + '</md5></appmsg></msg>'
        )
        fmeta = parse_file_metadata({'kind_name': 'file', 'local_type': 49, 'text': file_xml})
        self.assertEqual(fmeta, dict(filename='季度报表.pdf', expected_size=2048, md5='a' * 32, app_type=74))

        reply_xml = (
            '<msg><appmsg><type>57</type><title>同意这个方案</title>'
            '<refermsg><svrid>88990011</svrid><chatusr>wxid_quoted_1</chatusr>'
            '<displayname>原昵称</displayname><content>上一条原消息</content></refermsg></appmsg></msg>'
        )
        rmeta = parse_reply_metadata({'kind_name': 'text', 'local_type': 49, 'text': reply_xml})
        self.assertEqual(rmeta['reply_to_server_id'], '88990011')
        self.assertEqual(rmeta['quoted_sender_wxid'], 'wxid_quoted_1')
        self.assertEqual(rmeta['quoted_preview'], '上一条原消息')
        self.assertEqual(rmeta['reply_body'], '同意这个方案')


class ClientMediaCollectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='w2f-client-media-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.state = self.root / 'client-state'
        self.source = self.root / 'source.json'
        self.resources = self.root / 'resources.json'
        self.media_src = self.root / 'wechat-files'
        self.media_src.mkdir()
        self.source.write_text('[]', encoding='utf-8')
        self.resources.write_text('{}', encoding='utf-8')
        self.env = {
            **os.environ,
            'CLIENT_MEDIA_SOURCE': str(self.source),
            'CLIENT_MEDIA_RESOURCES': str(self.resources),
        }
        reader = self.root / 'reader'
        reader.write_text(f'#!{sys.executable}\n' + READER_SCRIPT, encoding='utf-8')
        reader.chmod(0o700)
        self.reader = reader

    def _cli(self, *args, ok=True, env=None):
        p = subprocess.run(
            [sys.executable, '-m', 'client', '--state-dir', str(self.state), *args],
            cwd=ROOT, env=env or self.env, capture_output=True, text=True, encoding='utf-8', timeout=15,
        )
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def test_original_first_image_thumbnail_fallback_and_missing_do_not_stall(self):
        self._cli('init', '--reader', str(self.reader), '--account', 'acct-media')
        self._cli('enable', '--talker', 'synthetic-media-room')

        # Even if thumbnail is larger in bytes than original, original MUST win.
        orig_bytes = b'\x89PNG\r\n\x1a\n' + b'ORIG' * 20
        big_thumb_bytes = b'\xff\xd8\xff' + b'THUMB' * 200
        only_thumb_bytes = b'\xff\xd8\xff' + b'FALLBACK' * 30
        orig_path = self.media_src / 'orig.png'
        big_thumb_path = self.media_src / 'thumb_big.jpg'
        only_thumb_path = self.media_src / 'thumb_only.jpg'
        orig_path.write_bytes(orig_bytes)
        big_thumb_path.write_bytes(big_thumb_bytes)
        only_thumb_path.write_bytes(only_thumb_bytes)

        # Symlink path must be rejected and never followed.
        sym_path = self.media_src / 'symlink.png'
        sym_path.symlink_to(orig_path)

        rows = [
            dict(talker='synthetic-media-room', local_id=1, server_id='101', sender_wxid='wx_u1', sender='A',
                 create_time=1001, local_type=3, kind_name='image', text='[图片]'),
            dict(talker='synthetic-media-room', local_id=2, server_id='102', sender_wxid='wx_u1', sender='A',
                 create_time=1002, local_type=3, kind_name='image', text='[图片]'),
            dict(talker='synthetic-media-room', local_id=3, server_id='103', sender_wxid='wx_u1', sender='A',
                 create_time=1003, local_type=3, kind_name='image', text='[图片]'),
            dict(talker='synthetic-media-room', local_id=4, server_id='104', sender_wxid='wx_u1', sender='A',
                 create_time=1004, local_type=43, kind_name='video', text='[视频]'),
            dict(talker='synthetic-media-room', local_id=5, server_id='105', sender_wxid='wx_u1', sender='A',
                 create_time=1005, local_type=51, kind_name='channel_video',
                 text='<appmsg><title>视频号分享</title><finderFeed><desc>工程分享</desc><nickname>作者甲</nickname><objectId>123</objectId><objectNonceId>456</objectNonceId></finderFeed></appmsg>'),
            dict(talker='synthetic-media-room', local_id=6, server_id='106', sender_wxid='wx_u1', sender='A',
                 create_time=1006, local_type=1, kind_name='text', text='后续普通文本不被阻塞'),
        ]
        self.source.write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        self.resources.write_text(json.dumps({
            '1': [
                {'local_paths': [str(big_thumb_path)], 'thumbnail_only': True},
                {'local_paths': [str(orig_path)], 'thumbnail_only': False},
            ],
            '2': [
                {'local_paths': [str(only_thumb_path)], 'thumbnail_only': True},
            ],
            '3': [
                {'local_paths': [str(sym_path), '/nonexistent/path/missing.png'], 'thumbnail_only': False},
            ],
            '4': [],
        }), encoding='utf-8')

        status = self._cli('collect')
        self.assertEqual(status['pending_count'], 6)
        self.assertEqual(status['pending_media_count'], 2)
        self.assertEqual(status['streams'][0]['read_cursor'], 6)

        events = self._cli('pending')['events']
        for ev in events:
            validate_event(ev)
            self.assertNotIn('local_paths', ev['message'])
            self.assertNotIn('resources', ev['message'])

        # Event 1 chose original over larger thumbnail
        att1 = events[0]['message']['attachments'][0]
        self.assertEqual(att1['status'], 'pending_upload')
        self.assertFalse(att1['thumbnail_only'])
        self.assertEqual(att1['sha256'], hashlib.sha256(orig_bytes).hexdigest())
        self.assertEqual(att1['byte_size'], len(orig_bytes))

        # Event 2 fell back to thumbnail with explicit thumbnail_only=True
        att2 = events[1]['message']['attachments'][0]
        self.assertEqual(att2['status'], 'pending_upload')
        self.assertTrue(att2['thumbnail_only'])
        self.assertEqual(att2['sha256'], hashlib.sha256(only_thumb_bytes).hexdigest())

        # Event 3 rejected symlink and nonexistent path -> explicit missing
        att3 = events[2]['message']['attachments'][0]
        self.assertEqual(att3['status'], 'missing')
        self.assertEqual(att3['reason'], 'resource_missing')

        # Event 4 & 5 missing video + channel_video placeholder did not block Event 6
        self.assertEqual(events[3]['message']['attachments'][0]['status'], 'missing')
        self.assertEqual(events[4]['message']['event_type'], 'placeholder')
        self.assertIn('工程分享', events[4]['message']['placeholder']['summary'])
        self.assertEqual(events[5]['message']['text'], '后续普通文本不被阻塞')

    def test_oversized_file_and_queue_full_media_capacity_rollback(self):
        self._cli('init', '--reader', str(self.reader), '--account', 'acct-cap', '--page-size', '1', '--max-pending-bytes', '800')
        self._cli('enable', '--talker', 'synthetic-media-room')

        small_pdf = self.media_src / 'small.pdf'
        small_pdf.write_bytes(b'%PDF-1.4\n' + b'X' * 500)
        too_big_pdf = self.media_src / 'huge.pdf'
        too_big_pdf.write_bytes(b'%PDF-1.4\n' + b'Y' * 3000)

        rows = [
            dict(talker='synthetic-media-room', local_id=1, server_id='201', sender_wxid='wx_u1', sender='A',
                 create_time=2001, local_type=49, kind_name='file', filename='huge.pdf',
                 text='<appmsg><type>6</type><title>huge.pdf</title><appattach><totallen>3009</totallen></appattach></appmsg>'),
            dict(talker='synthetic-media-room', local_id=2, server_id='202', sender_wxid='wx_u1', sender='A',
                 create_time=2002, local_type=49, kind_name='file', filename='small.pdf',
                 text='<appmsg><type>6</type><title>small.pdf</title><appattach><totallen>509</totallen></appattach></appmsg>'),
        ]
        self.source.write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        self.resources.write_text(json.dumps({
            '1': [{'local_paths': [str(too_big_pdf)]}],
            '2': [{'local_paths': [str(small_pdf)]}],
        }), encoding='utf-8')

        # Cap media at 2048 bytes: page 1 (huge.pdf) marks too_large without stalling;
        # page 2 (small.pdf payload + 509 bytes staged > 800 max_pending_bytes) triggers queue_full & cleans staged temp!
        env = {**self.env, 'W2F_MAX_MEDIA_BYTES': '2048'}
        res = self._cli('collect', ok=False, env=env)
        self.assertEqual(res['streams'][0]['error_code'], 'queue_full')
        self.assertEqual(res['streams'][0]['read_cursor'], 1)
        self.assertEqual(res['pending_count'], 1)
        pending = self._cli('pending')['events']
        self.assertEqual(pending[0]['message']['attachments'][0]['status'], 'too_large')
        # Ensure rolled-back page 2 did not leave orphaned staged binary files
        media_files = list((self.state / 'media').glob('*')) if (self.state / 'media').exists() else []
        self.assertEqual(media_files, [])

    def test_v040_1_to_v040_4_migration_preserves_state(self):
        legacy_dir = self.root / 'legacy-v1'
        legacy_dir.mkdir()
        stream = str(uuid.uuid4())
        ev_id = str(uuid.uuid4())
        msg = dict(local_id=10, talker='room', text='历史待传', create_time=10, kind_name='text', local_type=1)
        with sqlite3.connect(legacy_dir / 'collector.sqlite3') as db:
            db.executescript('''
                CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE streams(id TEXT PRIMARY KEY,talker TEXT UNIQUE NOT NULL,
                    read_cursor INTEGER NOT NULL,scan_base INTEGER,snapshot_high INTEGER,
                    page_time INTEGER,page_id INTEGER,error_code TEXT,error TEXT);
                CREATE TABLE outbox(sequence INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT UNIQUE NOT NULL,
                    stream_id TEXT NOT NULL,local_id INTEGER NOT NULL,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,
                    UNIQUE(stream_id,local_id));
            ''')
            db.executemany('INSERT INTO metadata VALUES(?,?)', dict(
                format='w2f-client-v040-1', device_id=str(uuid.uuid4()),
                source_account='acct', reader=str(self.reader), page_size='100', max_pending_bytes='4096',
            ).items())
            db.execute('INSERT INTO streams(id,talker,read_cursor) VALUES(?,?,10)', (stream, 'room'))
            payload = json.dumps(msg, ensure_ascii=False)
            db.execute('INSERT INTO outbox VALUES(1,?,?,?,?,?)', (ev_id, stream, 10, payload, len(payload.encode())))

        collector = Collector(legacy_dir)
        status = collector.status()
        self.assertEqual(status['pending_count'], 1)
        self.assertEqual(status['pending_media_count'], 0)
        with collector.database() as db:
            self.assertEqual(db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()[0], 'w2f-client-v040-4')
        ev = collector.pending()['events'][0]
        resp = dict(protocol=VERSION, generation=str(uuid.uuid4()), receipts=[dict(
            event_id=ev_id, payload_hash=digest(ev), binding_id=str(uuid.uuid4()), state='stored',
        )])
        Uploader(collector, clock=lambda: 500).record_receipt([ev], resp)
        self.assertEqual(collector.status()['retained_count'], 1)


if __name__ == '__main__':
    unittest.main()
