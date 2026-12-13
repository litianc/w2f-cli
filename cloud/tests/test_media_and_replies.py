"""Comprehensive L1 + L2 E2E tests for Slice 2 rich media, quote/reply threading, offline recovery, and tenant isolation."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import uvicorn

from client.collector import Collector
from client.upload import RETENTION_SECONDS, Uploader
from cloud.app import Settings, create_app
from cloud.delivery import Delivery
from cloud.feishu import Feishu
from cloud.media import _safe_blob_path, get_media_root
from cloud.runtime import certificate_files
from cloud.tests._feishu_mock import FeishuMockServer
from cloud.tests._pg_sqlite import SqliteBackedStore
from w2f_protocol.ingest import VERSION, validate_event

ROOT = Path(__file__).resolve().parents[2]

SYNTHETIC_READER = '''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
def arg(name, default=None):
    return args[args.index(name) + 1] if name in args else default

cmd = args[0] if args else ''
if cmd == 'sync-page':
    rows = json.loads(Path(__SOURCE_FILE__).read_text(encoding='utf-8'))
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
    rmap = json.loads(Path(__RES_FILE__).read_text(encoding='utf-8'))
    print(json.dumps({'ok': True, 'data': {'resources': rmap.get(lid, [])}}, ensure_ascii=False))
else:
    print(json.dumps({'ok': False, 'error': {'message': 'unsupported'}}))
    sys.exit(1)
'''


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class MediaAndRepliesE2ETests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='w2f-slice2-e2e-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data_dir = self.root / 'cloud-data'
        self.media_dir = self.root / 'cloud-media'
        self.data_dir.mkdir()
        self.media_dir.mkdir()
        self.db_path = self.root / 'cloud.sqlite3'
        self.settings = Settings(
            'v040-ci', 'a' * 40, self.data_dir,
            'admin', 'independent-admin-password-slice2', 'independent-db-password-slice2',
        )
        self.mock = FeishuMockServer().start()
        self.addCleanup(self.mock.stop)

        self.store = SqliteBackedStore(self.settings, str(self.db_path))
        self.store.migrate()

        self.env_patch = patch.dict(os.environ, {
            'W2F_FEISHU_BASE_URL': self.mock.base_url,
            'W2F_MEDIA_DIR': str(self.media_dir),
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.store_patch = patch('cloud.app.Store', side_effect=lambda s: SqliteBackedStore(s, str(self.db_path)))
        self.store_patch.start()
        self.addCleanup(self.store_patch.stop)

        self.pg_patch = patch('cloud.app.psycopg.connect')
        self.pg_patch.start()
        self.addCleanup(self.pg_patch.stop)

        self.app = create_app(self.settings)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.auth = (self.settings.admin_user, self.settings.admin_password)
        self.tracked_secrets: list[str] = [self.settings.admin_password, self.settings.database_password]

        self.tls_root = self.root / 'tls-state'
        self.tls_root.mkdir()
        certificate_files(self.tls_root, '127.0.0.1')
        self.ca_file = self.tls_root / 'pki/ca.crt'
        self.https_port = _free_port()
        self.https_url = f'https://127.0.0.1:{self.https_port}'
        self.server = None

    def _start_tls_server(self):
        if self.server is not None:
            return
        config = uvicorn.Config(
            self.app,
            host='127.0.0.1',
            port=self.https_port,
            ssl_keyfile=str(self.tls_root / 'tls/server.key'),
            ssl_certfile=str(self.tls_root / 'tls/server.crt'),
            log_level='error',
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def stop_server():
            server.should_exit = True
            thread.join(timeout=5)

        self.addCleanup(stop_server)
        ctx = ssl.create_default_context(cafile=str(self.ca_file))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                import urllib.request
                with urllib.request.urlopen(f'{self.https_url}/health/live', context=ctx, timeout=1) as resp:
                    if resp.status == 200:
                        self.server = server
                        return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError('Local TLS cloud test server failed to become ready')

    def _assert_no_secrets(self, payload_text: str):
        for s in self.tracked_secrets:
            self.assertNotIn(s, payload_text)
        self.assertNotIn('secret_cipher', payload_text)
        self.assertNotIn('"app_secret"', payload_text)
        self.assertNotIn('tenant_access_token', payload_text)
        self.assertNotIn('mock-token-', payload_text)
        self.assertNotIn('storage_relpath', payload_text)

    def _get(self, path: str, auth=True, headers=None):
        resp = self.client.get(path, headers=headers or {}, auth=self.auth if auth else None)
        if 'application/json' in resp.headers.get('content-type', ''):
            self._assert_no_secrets(resp.text)
        return resp

    def _post(self, path: str, body: dict, auth=True):
        resp = self.client.post(path, json=body, auth=self.auth if auth else None)
        self._assert_no_secrets(resp.text)
        return resp

    def _setup_tenant(self, alias: str, talker: str = 'synthetic-media-room@chatroom'):
        uid = str(uuid.uuid4())
        r = self._post('/api/admin/users', dict(request_id=uid, display_name=f'User {alias}'))
        self.assertEqual(r.status_code, 200, r.text)
        code = self._post(f'/api/admin/users/{uid}/codes', dict(request_id=str(uuid.uuid4()))).json()['code']

        source_file = self.root / f'{alias}-source.json'
        res_file = self.root / f'{alias}-resources.json'
        source_file.write_text('[]', encoding='utf-8')
        res_file.write_text('{}', encoding='utf-8')

        reader_body = (
            SYNTHETIC_READER
            .replace('__SOURCE_FILE__', repr(str(source_file)))
            .replace('__RES_FILE__', repr(str(res_file)))
        )
        reader = self.root / f'{alias}-reader'
        reader.write_text(f'#!{sys.executable}\n' + reader_body, encoding='utf-8')
        reader.chmod(0o700)

        state_dir = self.root / f'{alias}-client'
        collector = Collector(state_dir)
        account = f'acct-{alias}'
        collector.initialize(str(reader), account)
        stream = collector.enable(talker)
        device_id = collector.status()['device_id']
        dev_token = f'dev-tok-{alias}-' + uuid.uuid4().hex + '-' + uuid.uuid4().hex
        self.tracked_secrets.append(dev_token)

        enroll_resp = self._post('/api/v1/enrollments', dict(
            code=code, device_id=device_id, source_account=account,
            token=dev_token, client_version='0.4.0-slice2', platform='darwin',
        ), auth=False)
        self.assertEqual(enroll_resp.status_code, 200, enroll_resp.text)

        app_id = f'cli_verify_{alias}'
        secret = 'synthetic-' + uuid.uuid4().hex
        self.tracked_secrets.append(secret)
        self.mock.apps[app_id] = secret
        app_resp = self._post(f'/api/admin/users/{uid}/apps', dict(
            request_id=str(uuid.uuid4()), app_id=app_id, app_secret=secret, display_name=f'App {alias}',
        ))
        self.assertEqual(app_resp.status_code, 200, app_resp.text)
        app_uuid = app_resp.json()['id']

        chat_id = f'oc_verify_{alias}'
        self.mock.chats.setdefault(app_id, {})[chat_id] = dict(
            chat_id=chat_id, name=f'Chat {alias}', bot_in_chat=True, members={'ou_verify_bot'},
        )

        bind_resp = self._post(f'/api/admin/users/{uid}/bindings', dict(
            request_id=str(uuid.uuid4()),
            device_id=device_id,
            talker=talker,
            application_id=app_uuid,
            chat_id=chat_id,
            stream_id=stream['id'],
            verify_target=True,
            enable_delivery=True,
        ))
        self.assertEqual(bind_resp.status_code, 200, bind_resp.text)
        binding_id = bind_resp.json()['binding']['id']

        creds_file = self.root / f'{alias}-creds.json'
        creds = dict(protocol=VERSION, device_id=device_id, source_account=account, auth_version=1, token=dev_token)
        fd = os.open(creds_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps(creds))

        return dict(
            user_id=uid, device_id=device_id, account=account, token=dev_token,
            stream_id=stream['id'], binding_id=binding_id, talker=talker,
            app_uuid=app_uuid, app_id=app_id, chat_id=chat_id,
            collector=collector, source_file=source_file, res_file=res_file,
            creds_file=creds_file, creds=creds,
        )

    def _add_contact(self, user_id: str, account: str, wxid: str, name: str, member_type: str = 'internal'):
        c = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name=name, member_type=member_type,
        )).json()
        self._post(f'/api/admin/users/{user_id}/contacts/{c["id"]}/wechat', dict(
            request_id=str(uuid.uuid4()), wechat_sender_id=wxid, raw_nickname='旧昵称', source_account=account,
        ))
        return c

    def _transport(self):
        from cloud.applications import Applications
        apps = Applications(self.store)
        return Feishu('v040-ci', '/nonexistent', self.mock.base_url, credentials_provider=apps.credential)

    def _deliver_all(self, clock_fn=None):
        delivery = Delivery(self.store, self._transport(), clock=clock_fn or time.time)
        outcomes = []
        for _ in range(50):
            res = delivery.run_once(limit=20)
            if not res['results']:
                break
            outcomes.extend(res['results'])
        return outcomes

    def test_01_original_first_image_thumbnail_partial_retry_and_missing(self):
        self._start_tls_server()
        t = self._setup_tenant('img')
        self._add_contact(t['user_id'], t['account'], 'wxid_alice', '林小满', 'internal')
        self._add_contact(t['user_id'], t['account'], 'wxid_bob', '陈外协', 'external')

        uploader = Uploader(t['collector'])
        uploader.connect(t['creds_file'], self.https_url, self.ca_file)

        orig_bytes = b'\x89PNG\r\n\x1a\n' + b'ORIGINAL-IMG-DATA-' * 12
        big_thumb_bytes = b'\xff\xd8\xff' + b'LARGER-THUMB-DATA-' * 50
        fallback_thumb_bytes = b'\xff\xd8\xff' + b'ONLY-THUMB-' * 20

        media_src = self.root / 'src-img'
        media_src.mkdir()
        (media_src / 'orig.png').write_bytes(orig_bytes)
        (media_src / 'big_thumb.jpg').write_bytes(big_thumb_bytes)
        (media_src / 'only_thumb.jpg').write_bytes(fallback_thumb_bytes)

        rows = [
            dict(talker=t['talker'], local_id=1, server_id='1001', sender_wxid='wxid_alice', sender='Alice昵称',
                 create_time=1001, local_type=3, kind_name='image', text='[图片]'),
            dict(talker=t['talker'], local_id=2, server_id='1002', sender_wxid='wxid_bob', sender='Bob昵称',
                 create_time=1002, local_type=3, kind_name='image', text='[图片]'),
            dict(talker=t['talker'], local_id=3, server_id='1003', sender_wxid='wxid_alice', sender='Alice昵称',
                 create_time=1003, local_type=3, kind_name='image', text='[图片]'),
            dict(talker=t['talker'], local_id=4, server_id='1004', sender_wxid='wxid_alice', sender='Alice昵称',
                 create_time=1004, local_type=1, kind_name='text', text='缺图之后继续正常投递'),
        ]
        t['source_file'].write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        t['res_file'].write_text(json.dumps({
            '1': [
                {'local_paths': [str(media_src / 'big_thumb.jpg')], 'thumbnail_only': True},
                {'local_paths': [str(media_src / 'orig.png')], 'thumbnail_only': False},
            ],
            '2': [{'local_paths': [str(media_src / 'only_thumb.jpg')], 'thumbnail_only': True}],
            '3': [],
        }), encoding='utf-8')

        with patch.dict(os.environ, {'W2F_SYNTHETIC_SOURCE': str(t['source_file']), 'W2F_SYNTHETIC_RESOURCES': str(t['res_file'])}):
            t['collector'].collect()
        up = uploader.upload()
        self.assertEqual(up['errors'], [])
        self.assertEqual(up['acknowledged_count'], 4)
        self.assertEqual(up['pending_count'], 0)

        # Deliver event 1 (2 parts: header + image)
        clock_now = [1000.0]
        delivery = Delivery(self.store, self._transport(), clock=lambda: clock_now[0])
        self.assertEqual(delivery.run_once()['results'][0]['outcome'], 'sent')
        self.assertEqual(delivery.run_once()['results'][0]['outcome'], 'sent')

        # Event 2 (thumbnail_only): deliver Part 0 (header), then inject transient 503 on Part 1!
        self.assertEqual(delivery.run_once()['results'][0]['outcome'], 'sent')
        part0_count = len(self.mock.sent_messages)
        self.mock.fail_once_modes[t['chat_id']] = 'server_error'
        res_fail = delivery.run_once()
        self.assertEqual(res_fail['results'][0]['outcome'], 'send_response_unknown')
        # Re-run after backoff: ONLY Part 1 is retried, Part 0 was NOT duplicated!
        clock_now[0] += 100.0
        res_retry = delivery.run_once()
        self.assertEqual(res_retry['results'][0]['outcome'], 'sent')
        self.assertEqual(len(self.mock.sent_messages), part0_count + 1)

        # Finish remaining events (missing image placeholder + following text)
        for _ in range(10):
            if not delivery.run_once()['results']:
                break

        msgs = self.mock.sent_messages
        self.assertEqual(len(msgs), 6)
        self.assertEqual(msgs[0]['text'], '林小满：[图片]')
        self.assertEqual(msgs[1]['msg_type'], 'image')
        self.assertEqual(
            self.mock.uploaded_images[msgs[1]['image_key']]['sha256'],
            hashlib.sha256(orig_bytes).hexdigest(),
        )
        self.assertEqual(msgs[2]['text'], '陈外协[外部]：[仅缩略图] 原图未同步，已发送缩略图')
        self.assertEqual(msgs[3]['msg_type'], 'image')
        self.assertEqual(
            self.mock.uploaded_images[msgs[3]['image_key']]['sha256'],
            hashlib.sha256(fallback_thumb_bytes).hexdigest(),
        )
        self.assertEqual(msgs[4]['text'], '林小满：[图片资源不可用，待人工排查]')
        self.assertEqual(msgs[5]['text'], '林小满：缺图之后继续正常投递')

        # Verify media_jobs recorded for missing image
        jobs = self._get(f'/api/admin/users/{t["user_id"]}/media-jobs').json()['media_jobs']
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['status'], 'placeholder')
        self.assertEqual(jobs[0]['kind'], 'image')

    def test_02_file_attachment_e2e_oversized_missing_and_feishu_reject_fallback(self):
        self._start_tls_server()
        t = self._setup_tenant('file')
        self._add_contact(t['user_id'], t['account'], 'wxid_alice', '林小满', 'internal')

        uploader = Uploader(t['collector'])
        uploader.connect(t['creds_file'], self.https_url, self.ca_file)

        pdf_bytes = b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n' + b'REPORT-' * 30
        big_bytes = b'PK\x03\x04' + b'Z' * 3000
        reject_bytes = b'%PDF-1.4\nBAD-PDF-FOR-FEISHU'

        media_src = self.root / 'src-files'
        media_src.mkdir()
        (media_src / 'q4.pdf').write_bytes(pdf_bytes)
        (media_src / 'big.zip').write_bytes(big_bytes)
        (media_src / 'rej.pdf').write_bytes(reject_bytes)

        rows = [
            dict(talker=t['talker'], local_id=1, server_id='2001', sender_wxid='wxid_alice', sender='Alice',
                 create_time=2001, local_type=49, kind_name='file', filename='2026年Q4财务报告.pdf',
                 text=f'<appmsg><type>6</type><title>2026年Q4财务报告.pdf</title><appattach><totallen>{len(pdf_bytes)}</totallen></appattach><md5>{hashlib.md5(pdf_bytes).hexdigest()}</md5></appmsg>'),
            dict(talker=t['talker'], local_id=2, server_id='2002', sender_wxid='wxid_alice', sender='Alice',
                 create_time=2002, local_type=49, kind_name='file', filename='大附件.zip',
                 text=f'<appmsg><type>6</type><title>大附件.zip</title><appattach><totallen>{len(big_bytes)}</totallen></appattach></appmsg>'),
            dict(talker=t['talker'], local_id=3, server_id='2003', sender_wxid='wxid_alice', sender='Alice',
                 create_time=2003, local_type=49, kind_name='file', filename='待下载文件.docx',
                 text='<appmsg><type>74</type><title>待下载文件.docx</title><appattach><totallen>1024</totallen></appattach></appmsg>'),
            dict(talker=t['talker'], local_id=4, server_id='2004', sender_wxid='wxid_alice', sender='Alice',
                 create_time=2004, local_type=49, kind_name='file', filename='被拒附件.pdf',
                 text=f'<appmsg><type>6</type><title>被拒附件.pdf</title><appattach><totallen>{len(reject_bytes)}</totallen></appattach></appmsg>'),
            dict(talker=t['talker'], local_id=5, server_id='2005', sender_wxid='wxid_alice', sender='Alice',
                 create_time=2005, local_type=1, kind_name='text', text='文件队列后面的消息'),
        ]
        t['source_file'].write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        t['res_file'].write_text(json.dumps({
            '1': [{'local_paths': [str(media_src / 'q4.pdf')]}],
            '2': [{'local_paths': [str(media_src / 'big.zip')]}],
            '3': [],
            '4': [{'local_paths': [str(media_src / 'rej.pdf')]}],
        }), encoding='utf-8')

        with patch.dict(os.environ, {
            'W2F_SYNTHETIC_SOURCE': str(t['source_file']),
            'W2F_SYNTHETIC_RESOURCES': str(t['res_file']),
            'W2F_MAX_MEDIA_BYTES': '2048',
        }):
            t['collector'].collect()
            up = uploader.upload()
        self.assertEqual(up['errors'], [])
        self.assertEqual(up['acknowledged_count'], 5)

        # Admin archive & content download with Chinese filename works cleanly
        media_items = self._get(f'/api/admin/users/{t["user_id"]}/media').json()['media']
        stored_q4 = next(m for m in media_items if m['filename'] == '2026年Q4财务报告.pdf')
        dl = self.client.get(
            f'/api/admin/users/{t["user_id"]}/media/{stored_q4["media_id"]}/content',
            auth=self.auth,
        )
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.content, pdf_bytes)

        # Inject one-shot Feishu reject on the second file upload (local_id=4)
        delivery = Delivery(self.store, self._transport(), clock=time.time)
        for _ in range(5):
            delivery.run_once()
        # Before local_id=4's file upload part runs, set reject once for /open-apis/im/v1/files
        self.mock.fail_once_modes[f'{t["app_id"]}:/open-apis/im/v1/files'] = 'reject'
        for _ in range(10):
            if not delivery.run_once()['results']:
                break

        msgs = self.mock.sent_messages
        self.assertEqual(msgs[0]['text'], '林小满：[文件] 2026年Q4财务报告.pdf')
        self.assertEqual(msgs[1]['msg_type'], 'file')
        up_file = self.mock.uploaded_files[msgs[1]['file_key']]
        self.assertEqual(up_file['file_type'], 'pdf')
        self.assertEqual(up_file['file_name'], '2026年Q4财务报告.pdf')
        self.assertEqual(up_file['sha256'], hashlib.sha256(pdf_bytes).hexdigest())

        self.assertEqual(msgs[2]['text'], '林小满：[文件超过大小上限，未发送，待人工排查] 大附件.zip')
        self.assertEqual(msgs[3]['text'], '林小满：[文件尚未就绪，等待补发] 待下载文件.docx')
        self.assertEqual(msgs[4]['text'], '林小满：[文件] 被拒附件.pdf')
        self.assertEqual(msgs[5]['text'], '林小满：[文件上传被飞书拒绝，待人工排查] 被拒附件.pdf')
        self.assertEqual(msgs[6]['text'], '林小满：文件队列后面的消息')

    def test_03_quote_reply_native_threading_and_fallback_plus_tenant_isolation(self):
        self._start_tls_server()
        t_a = self._setup_tenant('rep_a', talker='room-a@chatroom')
        t_b = self._setup_tenant('rep_b', talker='room-b@chatroom')
        self._add_contact(t_a['user_id'], t_a['account'], 'wxid_alice', '林小满', 'internal')
        self._add_contact(t_a['user_id'], t_a['account'], 'wxid_bob', '陈外协', 'external')
        self._add_contact(t_b['user_id'], t_b['account'], 'wxid_charlie', '王乙方', 'internal')

        up_a = Uploader(t_a['collector'])
        up_a.connect(t_a['creds_file'], self.https_url, self.ca_file)
        up_b = Uploader(t_b['collector'])
        up_b.connect(t_b['creds_file'], self.https_url, self.ca_file)

        rows_a = [
            dict(talker=t_a['talker'], local_id=1, server_id='9001', sender_wxid='wxid_bob', sender='Bob',
                 create_time=3001, local_type=1, kind_name='text', text='这是需要讨论的原话'),
            dict(talker=t_a['talker'], local_id=2, server_id='9002', sender_wxid='wxid_alice', sender='Alice',
                 create_time=3002, local_type=49, kind_name='text',
                 text='<msg><appmsg><type>57</type><title>同意按原话执行</title><refermsg><svrid>9001</svrid><chatusr>wxid_bob</chatusr><displayname>Bob</displayname><content>这是需要讨论的原话</content></refermsg></appmsg></msg>'),
            dict(talker=t_a['talker'], local_id=3, server_id='9003', sender_wxid='wxid_alice', sender='Alice',
                 create_time=3003, local_type=49, kind_name='reply', text='补充local_id引用',
                 reply_to_local_id=1, quoted_sender='Bob', quoted_preview='这是需要讨论的原话'),
            dict(talker=t_a['talker'], local_id=4, server_id='9004', sender_wxid='wxid_alice', sender='Alice',
                 create_time=3004, local_type=49, kind_name='text',
                 text='<msg><appmsg><type>57</type><title>按会前记录推进</title><refermsg><svrid>8888</svrid><chatusr>wxid_bob</chatusr><displayname>Bob旧昵称</displayname><content>启用群同步前的讨论要点</content></refermsg></appmsg></msg>'),
        ]
        t_a['source_file'].write_text(json.dumps(rows_a, ensure_ascii=False), encoding='utf-8')
        with patch.dict(os.environ, {'W2F_SYNTHETIC_SOURCE': str(t_a['source_file']), 'W2F_SYNTHETIC_RESOURCES': str(t_a['res_file'])}):
            t_a['collector'].collect()
        self.assertEqual(up_a.upload()['acknowledged_count'], 4)

        rows_b = [
            dict(talker=t_b['talker'], local_id=1, server_id='9001', sender_wxid='wxid_charlie', sender='Charlie',
                 create_time=3005, local_type=49, kind_name='reply', text='跨租户不能引用A的消息',
                 reply_to_local_id=1, reply_to_server_id='9001', quoted_sender='陌生人', quoted_preview='外部摘要'),
        ]
        t_b['source_file'].write_text(json.dumps(rows_b, ensure_ascii=False), encoding='utf-8')
        with patch.dict(os.environ, {'W2F_SYNTHETIC_SOURCE': str(t_b['source_file']), 'W2F_SYNTHETIC_RESOURCES': str(t_b['res_file'])}):
            t_b['collector'].collect()
        self.assertEqual(up_b.upload()['acknowledged_count'], 1)

        self._deliver_all()

        a_msgs = [m for m in self.mock.sent_messages if m['receive_id'] == t_a['chat_id']]
        b_msgs = [m for m in self.mock.sent_messages if m['receive_id'] == t_b['chat_id']]
        self.assertEqual(len(a_msgs), 4)
        parent_mid = a_msgs[0]['message_id']
        self.assertEqual(a_msgs[0]['text'], '陈外协[外部]：这是需要讨论的原话')
        self.assertEqual(a_msgs[1]['parent_message_id'], parent_mid)
        self.assertEqual(a_msgs[1]['text'], '林小满：同意按原话执行')
        self.assertEqual(a_msgs[2]['parent_message_id'], parent_mid)
        self.assertEqual(a_msgs[2]['text'], '林小满：补充local_id引用')
        self.assertEqual(a_msgs[3]['parent_message_id'], '')
        self.assertEqual(a_msgs[3]['text'], '林小满：> 引用 陈外协[外部]：启用群同步前的讨论要点\n按会前记录推进')

        # User B's reply did NOT thread onto User A's parent message!
        self.assertEqual(len(b_msgs), 1)
        self.assertEqual(b_msgs[0]['parent_message_id'], '')
        self.assertIn('> 引用 陌生人：外部摘要', b_msgs[0]['text'])

    def test_03b_rion_quote_kind_and_direct_ingest_e2e(self):
        self._start_tls_server()
        t = self._setup_tenant('quote_rion', talker='room-quote-rion@chatroom')
        self._add_contact(t['user_id'], t['account'], 'wxid_alice', '林小满', 'internal')
        self._add_contact(t['user_id'], t['account'], 'wxid_bob', '陈外协', 'external')

        up = Uploader(t['collector'])
        up.connect(t['creds_file'], self.https_url, self.ca_file)

        # Realistic rion-wechat-cli payload: integer server_id, local_type=244813135921,
        # kind_name='quote', and <refermsg> with empty <displayname> + <chatusr>.
        parent_svrid = 5566778899001122334
        quote_hit_xml = (
            '<msg><appmsg><title>同意这个时间点</title><type>57</type>'
            f'<refermsg><chatusr>wxid_bob</chatusr><type>1</type><createtime>3001</createtime>'
            f'<displayname></displayname><svrid>{parent_svrid}</svrid><fromusr>wxid_bob</fromusr>'
            '<content>下午三点同步</content></refermsg></appmsg></msg>'
        )
        quote_miss_xml = (
            '<msg><appmsg><title>补录会前事项</title><type>57</type>'
            '<refermsg><chatusr>wxid_bob</chatusr><type>1</type><createtime>2999</createtime>'
            '<displayname></displayname><svrid>1122334455667788990</svrid><fromusr>wxid_bob</fromusr>'
            '<content>会前确认清单</content></refermsg></appmsg></msg>'
        )
        rows = [
            dict(talker=t['talker'], local_id=25, server_id=parent_svrid, sender_wxid='wxid_bob', sender='Bob',
                 create_time=3001, local_type=1, kind_name='text', text='下午三点同步'),
            dict(talker=t['talker'], local_id=27, server_id=5566778899001122999, sender_wxid='wxid_alice', sender='Alice',
                 create_time=3002, local_type=244813135921, kind_name='quote', text=quote_hit_xml, content=quote_hit_xml),
            dict(talker=t['talker'], local_id=28, server_id=5566778899001123000, sender_wxid='wxid_alice', sender='Alice',
                 create_time=3003, local_type=244813135921, kind_name='quote', text=quote_miss_xml, content=quote_miss_xml),
        ]
        t['source_file'].write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        with patch.dict(os.environ, {'W2F_SYNTHETIC_SOURCE': str(t['source_file']), 'W2F_SYNTHETIC_RESOURCES': str(t['res_file'])}):
            t['collector'].collect()
        self.assertEqual(up.upload()['acknowledged_count'], 3)

        # Also test direct /api/v1/events ingestion of un-normalized kind_name='quote'
        direct_ev_id = str(uuid.uuid4())
        direct_quote_xml = (
            '<msg><appmsg><title>直传quote消息</title><type>57</type>'
            f'<refermsg><chatusr>wxid_bob</chatusr><displayname></displayname><svrid>{parent_svrid}</svrid>'
            '<content>下午三点同步</content></refermsg></appmsg></msg>'
        )
        direct_batch = dict(
            protocol=VERSION,
            device_id=t['device_id'],
            source_account=t['account'],
            auth_version=1,
            events=[dict(
                sequence=4,
                event_id=direct_ev_id,
                stream_id=t['stream_id'],
                message=dict(
                    talker=t['talker'],
                    local_id=29,
                    server_id='5566778899001123001',
                    sender_wxid='wxid_alice',
                    sender='Alice',
                    create_time=3004,
                    local_type=244813135921,
                    kind_name='quote',
                    text=direct_quote_xml,
                ),
            )],
        )
        direct_resp = self.client.post(
            '/api/v1/events',
            json=direct_batch,
            headers={'Authorization': f'Bearer {t["token"]}'},
        )
        self.assertEqual(direct_resp.status_code, 200, direct_resp.text)

        self._deliver_all()
        msgs = [m for m in self.mock.sent_messages if m['receive_id'] == t['chat_id']]
        self.assertEqual(len(msgs), 4)
        parent_mid = msgs[0]['message_id']
        self.assertEqual(msgs[0]['text'], '陈外协[外部]：下午三点同步')
        self.assertEqual(msgs[1]['parent_message_id'], parent_mid)
        self.assertEqual(msgs[1]['text'], '林小满：同意这个时间点')
        self.assertEqual(msgs[2]['parent_message_id'], '')
        self.assertEqual(msgs[2]['text'], '林小满：> 引用 陈外协[外部]：会前确认清单\n补录会前事项')
        self.assertEqual(msgs[3]['parent_message_id'], parent_mid)
        self.assertEqual(msgs[3]['text'], '林小满：直传quote消息')

    def test_04_links_and_best_effort_placeholders(self):
        self._start_tls_server()
        t = self._setup_tenant('links')
        self._add_contact(t['user_id'], t['account'], 'wxid_alice', '林小满', 'internal')

        up = Uploader(t['collector'])
        up.connect(t['creds_file'], self.https_url, self.ca_file)

        article_url = 'https://mp.weixin.qq.com/s?__biz=MzA1&mid=2650&idx=1&sn=abc%2Bdef'
        rows = [
            dict(talker=t['talker'], local_id=1, server_id='4001', sender_wxid='wxid_alice', sender='Alice',
                 create_time=4001, local_type=49, kind_name='text',
                 text=f'<msg><appmsg><type>5</type><title>架构设计周报</title><des>端云解耦与可靠投递</des><url>{article_url.replace("&", "&amp;")}</url></appmsg></msg>'),
            dict(talker=t['talker'], local_id=2, server_id='4002', sender_wxid='wxid_alice', sender='Alice',
                 create_time=4002, local_type=34, kind_name='voice', text='[语音]', voice_transcript='下午三点开会同步进展'),
            dict(talker=t['talker'], local_id=3, server_id='4003', sender_wxid='wxid_alice', sender='Alice',
                 create_time=4003, local_type=34, kind_name='voice', text='[语音]'),
            dict(talker=t['talker'], local_id=4, server_id='4004', sender_wxid='wxid_alice', sender='Alice',
                 create_time=4004, local_type=49, kind_name='miniapp',
                 text='<msg><appmsg><type>33</type><title>团队周会日程</title><sourcedisplayname>日历助手</sourcedisplayname></appmsg></msg>'),
            dict(talker=t['talker'], local_id=5, server_id='4005', sender_wxid='wxid_alice', sender='Alice',
                 create_time=4005, local_type=51, kind_name='channel_video',
                 text='<msg><appmsg><type>51</type><finderFeed><desc>安全边界实践</desc><nickname>技术官</nickname><media><url>https://cdn.example.com/v?token=secret_tok</url></media><objectId>999</objectId><objectNonceId>888</objectNonceId></finderFeed></appmsg></msg>'),
            dict(talker=t['talker'], local_id=6, server_id='4006', sender_wxid='wxid_alice', sender='Alice',
                 create_time=4006, local_type=1, kind_name='text', text='尽力占位后的普通文本'),
        ]
        t['source_file'].write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        with patch.dict(os.environ, {'W2F_SYNTHETIC_SOURCE': str(t['source_file']), 'W2F_SYNTHETIC_RESOURCES': str(t['res_file'])}):
            t['collector'].collect()
        self.assertEqual(up.upload()['acknowledged_count'], 6)

        self._deliver_all()
        msgs = self.mock.sent_messages
        self.assertEqual(len(msgs), 6)

        # Link message formatted as Feishu post with exact URL preserved
        self.assertEqual(msgs[0]['msg_type'], 'post')
        zh = msgs[0]['parsed_content']['zh_cn']
        self.assertEqual(zh['title'], '架构设计周报')
        self.assertEqual(zh['content'][0][0]['text'], '林小满：')
        self.assertEqual(zh['content'][0][1]['href'], article_url)
        self.assertIn('端云解耦与可靠投递', json.dumps(zh, ensure_ascii=False))

        self.assertEqual(msgs[1]['text'], '林小满：[语音] 下午三点开会同步进展')
        self.assertEqual(msgs[2]['text'], '林小满：[语音资源不可用，待人工排查]')
        self.assertEqual(msgs[3]['text'], '林小满：[小程序] 团队周会日程（日历助手）')
        self.assertIn('[视频号] 安全边界实践', msgs[4]['text'])
        self.assertIn('作者：技术官', msgs[4]['text'])
        self.assertNotIn('secret_tok', msgs[4]['text'])
        self.assertEqual(msgs[5]['text'], '林小满：尽力占位后的普通文本')

    def test_05_strict_ack_invariant_mid_upload_failure_and_offline_recovery(self):
        self._start_tls_server()
        t = self._setup_tenant('ack')
        self._add_contact(t['user_id'], t['account'], 'wxid_alice', '林小满', 'internal')

        clock_now = [2000.0]
        uploader = Uploader(t['collector'], clock=lambda: clock_now[0])
        uploader.connect(t['creds_file'], self.https_url, self.ca_file)

        img_bytes = b'\x89PNG\r\n\x1a\n' + b'ACK-INVARIANT-' * 20
        img_path = self.root / 'ack_img.png'
        img_path.write_bytes(img_bytes)
        rows = [
            dict(talker=t['talker'], local_id=1, server_id='5001', sender_wxid='wxid_alice', sender='Alice',
                 create_time=5001, local_type=3, kind_name='image', text='[图片]'),
            dict(talker=t['talker'], local_id=2, server_id='5002', sender_wxid='wxid_alice', sender='Alice',
                 create_time=5002, local_type=1, kind_name='text', text='图片之后的文本'),
        ]
        t['source_file'].write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        t['res_file'].write_text(json.dumps({'1': [{'local_paths': [str(img_path)]}]}), encoding='utf-8')
        with patch.dict(os.environ, {'W2F_SYNTHETIC_SOURCE': str(t['source_file']), 'W2F_SYNTHETIC_RESOURCES': str(t['res_file'])}):
            t['collector'].collect()

        # Fail mid-upload on PUT /media/0 (event JSON arrived, binary upload disconnected)
        import urllib.request as urlreq
        real_build = urlreq.build_opener
        put_calls = []

        class FaultOpener:
            def __init__(self, inner):
                self._inner = inner

            def open(self, req, timeout=15):
                if req.get_method() == 'PUT' and '/media/' in req.full_url:
                    put_calls.append(req.full_url)
                    if len(put_calls) == 1:
                        raise urllib.error.URLError('simulated mid-upload network drop')
                return self._inner.open(req, timeout=timeout)

        with patch('client.upload.urllib.request.build_opener', side_effect=lambda *a: FaultOpener(real_build(*a))):
            first_up = uploader.upload()

        self.assertEqual(len(put_calls), 1)
        self.assertEqual(first_up['acknowledged_count'], 1)  # Only plain text local_id=2 acked
        self.assertEqual(first_up['errors'], [dict(stream_id=t['stream_id'], code='cloud_retryable')])
        # STRICT ACK INVARIANT: media event MUST remain un-acked and local file intact!
        pending_events = t['collector'].pending()['events']
        self.assertEqual([e['message']['local_id'] for e in pending_events], [1])
        self.assertEqual(first_up['pending_media_count'], 1)
        img_event_id = pending_events[0]['event_id']
        msg_status = self._get(
            f'/api/v1/messages/{img_event_id}',
            auth=False,
            headers={'Authorization': f'Bearer {t["token"]}'},
        ).json()
        self.assertEqual(msg_status['receive_state'], 'awaiting_media')
        self.assertEqual(msg_status['delivery_state'], 'awaiting_media')

        # Sender MUST NOT send prematurely or send local_id=2 out of order!
        self.assertEqual(self._deliver_all(), [])
        self.assertEqual(self.mock.sent_messages, [])

        # Reconnect and retry upload: completes cleanly with ZERO duplicate records or deliveries!
        second_up = uploader.upload()
        self.assertEqual(second_up['errors'], [])
        self.assertEqual(second_up['pending_count'], 0)
        self.assertEqual(second_up['acknowledged_count'], 1)

        self._deliver_all()
        self.assertEqual(len(self.mock.sent_messages), 3)
        self.assertEqual(self.mock.sent_messages[0]['text'], '林小满：[图片]')
        self.assertEqual(self.mock.sent_messages[1]['msg_type'], 'image')
        self.assertEqual(self.mock.sent_messages[2]['text'], '林小满：图片之后的文本')

        # Re-uploading or re-delivering produces ZERO duplicates
        self.assertEqual(uploader.upload()['acknowledged_count'], 0)
        self.assertEqual(self._deliver_all(), [])
        self.assertEqual(len(self.mock.sent_messages), 3)

        # Retention prune: preserves before 7 days, cleans staged binary at >= 7 days
        staged_file = t['collector'].root / 'media' / f'{img_event_id}-0.bin'
        self.assertTrue(staged_file.is_file())
        clock_now[0] += RETENTION_SECONDS - 1
        self.assertEqual(uploader.prune()['deleted_count'], 0)
        self.assertTrue(staged_file.is_file())
        clock_now[0] += 2
        self.assertEqual(uploader.prune()['deleted_count'], 2)
        self.assertFalse(staged_file.exists())

    def test_06_multi_tenant_media_isolation_integrity_and_path_traversal(self):
        a = self._setup_tenant('iso_a', talker='room-iso-a@chatroom')
        b = self._setup_tenant('iso_b', talker='room-iso-b@chatroom')

        shared_bytes = b'\x89PNG\r\n\x1a\n' + b'SHARED-CONTENT-' * 10
        shared_sha = hashlib.sha256(shared_bytes).hexdigest()

        ev_a = str(uuid.uuid4())
        ev_b = str(uuid.uuid4())

        def make_img_batch(tenant, ev_id):
            msg = dict(
                talker=tenant['talker'], local_id=1, server_id='7001', sender_wxid='wx_x', sender='X',
                create_time=7001, local_type=3, kind_name='image', text='[图片]', event_type='image',
                attachments=[dict(
                    part_index=0, kind='image', filename='secret.png', content_type='image/png',
                    byte_size=len(shared_bytes), sha256=shared_sha, thumbnail_only=False,
                    status='pending_upload', reason='',
                )],
            )
            ev = dict(sequence=1, event_id=ev_id, stream_id=tenant['stream_id'], message=msg)
            validate_event(ev)
            return dict(protocol=VERSION, device_id=tenant['device_id'], source_account=tenant['account'], auth_version=1, events=[ev])

        r_a = self.client.post('/api/v1/events', json=make_img_batch(a, ev_a), headers={'Authorization': f'Bearer {a["token"]}'})
        self.assertEqual(r_a.status_code, 200, r_a.text)
        self.assertEqual(r_a.json()['receipts'][0]['state'], 'awaiting_media')

        r_b = self.client.post('/api/v1/events', json=make_img_batch(b, ev_b), headers={'Authorization': f'Bearer {b["token"]}'})
        self.assertEqual(r_b.status_code, 200, r_b.text)

        # User B cannot upload onto User A's event
        cross_put = self.client.put(
            f'/api/v1/events/{ev_a}/media/0',
            content=shared_bytes,
            headers={'Authorization': f'Bearer {b["token"]}', 'X-W2F-SHA256': shared_sha},
        )
        self.assertEqual(cross_put.status_code, 404)

        # Corrupted SHA-256 / tampered bytes rejected 422 and never stored
        bad_put = self.client.put(
            f'/api/v1/events/{ev_a}/media/0',
            content=b'corrupted-' + shared_bytes[10:],
            headers={'Authorization': f'Bearer {a["token"]}', 'X-W2F-SHA256': shared_sha},
        )
        self.assertEqual(bad_put.status_code, 422)
        self.assertEqual(bad_put.json()['error'], 'media_integrity_failed')

        # Valid uploads for A and B succeed and store under separate tenant directories!
        ok_a = self.client.put(
            f'/api/v1/events/{ev_a}/media/0',
            content=shared_bytes,
            headers={'Authorization': f'Bearer {a["token"]}', 'X-W2F-SHA256': shared_sha},
        )
        self.assertEqual(ok_a.status_code, 200, ok_a.text)
        media_id_a = ok_a.json()['media_id']

        ok_b = self.client.put(
            f'/api/v1/events/{ev_b}/media/0',
            content=shared_bytes,
            headers={'Authorization': f'Bearer {b["token"]}', 'X-W2F-SHA256': shared_sha},
        )
        self.assertEqual(ok_b.status_code, 200, ok_b.text)
        media_id_b = ok_b.json()['media_id']
        self.assertNotEqual(media_id_a, media_id_b)

        self.assertTrue((self.media_dir / a['user_id'] / shared_sha[:2] / shared_sha).is_file())
        self.assertTrue((self.media_dir / b['user_id'] / shared_sha[:2] / shared_sha).is_file())

        # User B cannot read User A's media metadata or content via device OR admin endpoints
        self.assertEqual(
            self._get(f'/api/v1/media/{media_id_a}', auth=False, headers={'Authorization': f'Bearer {b["token"]}'}).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f'/api/v1/media/{media_id_a}/content', headers={'Authorization': f'Bearer {b["token"]}'}).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f'/api/admin/users/{b["user_id"]}/media/{media_id_a}/content', auth=self.auth).status_code,
            404,
        )

        # User A can read own media metadata & bytes, and admin archive messages show attachments safely
        meta_a = self._get(f'/api/v1/media/{media_id_a}', auth=False, headers={'Authorization': f'Bearer {a["token"]}'}).json()
        self.assertEqual(meta_a['sha256'], shared_sha)
        self.assertNotIn('storage_relpath', meta_a)
        content_a = self.client.get(f'/api/v1/media/{media_id_a}/content', headers={'Authorization': f'Bearer {a["token"]}'}).content
        self.assertEqual(content_a, shared_bytes)
        archive_a = self._get(f'/api/admin/users/{a["user_id"]}/messages').json()['messages']
        self.assertEqual(len(archive_a), 1)
        self.assertEqual(archive_a[0]['attachments'][0]['status'], 'stored')

        # Path traversal & cross-tenant blob path checks fail closed
        media_root = get_media_root(self.settings)
        for bad_rel in (
            f'{b["user_id"]}/{shared_sha[:2]}/{shared_sha}',
            f'{a["user_id"]}/../../etc/passwd',
            f'{a["user_id"]}/ab/not-hex',
        ):
            with self.assertRaises(Exception):
                _safe_blob_path(media_root, a['user_id'], bad_rel)


if __name__ == '__main__':
    unittest.main()
