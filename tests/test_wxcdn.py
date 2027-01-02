"""Synthetic only. No installed reader, WeChat account, Feishu or external relay."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image, ImageFilter

from agents import image_original, manage, wechat_feishu_mirror as mirror, wxcdn_image as plugin
from agents.storage import MirrorStore
from integrations import wxcdn_remote as remote

ROOT = Path(__file__).resolve().parents[1]
HTTP_REQUEST = remote.request
SECRET = b'fixture-only-128'
FILEID = '30570201' + 'ab' * 32
ACCOUNT = 'fixture_owner'
TOKEN = 'fixture-bearer'
GRANT = json.dumps({'token': TOKEN, 'expires_in': 3600}).encode()


def image(fmt='PNG', size=(160, 120), *, flat=False):
    target = io.BytesIO()
    value = Image.new('RGB', size, 'white')
    if not flat:
        value.paste('black', (0, 0, size[0] // 2, size[1]))
    value.save(target, fmt)
    return target.getvalue()


def encrypt(data):
    pad = padding.PKCS7(128).padder()
    enc = Cipher(algorithms.AES(SECRET), modes.ECB()).encryptor()
    return enc.update(pad.update(data) + pad.finalize()) + enc.finalize()


class Contract(unittest.TestCase):
    def test_risk_disclosures_independently_required(self):
        for name in ('README.md', 'docs/macos-wxcdn.md'):
            text = (ROOT / name).read_text(encoding='utf-8').replace('**', '').replace('`', '')
            for disclosure in (
                '默认关闭（macos_wxcdn_enabled: false）', '手动显式开启',
                '第三方中转服务（默认 https://wxcdn.c3o.re）会在签发或刷新令牌时收到本机 wxid、'
                'all_users/config/global_config 与 global_config.crc 文件内容，用于账号验真与配额管理。'
                '下载时还会收到所请求媒体的 fileid 和类型',
                '永不发送 aeskey，不支持第三方服务端解密。密文仅在用户本机执行 AES-128-ECB 解密',
                '第三方有额度、限频和停服风险，腾讯 CDN 文件过期会返回 404',
                '关闭插件时仍可完全依赖纯本地只读缓存自动补发原图，无需第三方中转',
            ):
                with self.subTest(name=name, disclosure=disclosure):
                    self.assertIn(disclosure, text)

    def test_local_config_preserved_with_safe_defaults(self):
        sample = json.loads((ROOT / 'config/wechat_feishu_mirror.json').read_text(encoding='utf-8'))
        self.assertIs(sample['macos_wxcdn_enabled'], False)
        self.assertEqual(sample['macos_wxcdn_media_types'], ['image'])
        self.assertEqual(sample['macos_wxcdn_base_url'], 'https://wxcdn.c3o.re')
        self.assertFalse(remote.CONFIG_KEYS.intersection(manage.SETUP_FIELDS))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'example.json'
            manage.write_runtime_config(sample, path)
            self.assertTrue(remote.CONFIG_KEYS.issubset(manage.read_config(path)))

    def test_destinations_and_network_interface(self):
        self.assertEqual(remote.endpoint(remote.BASE_URL), 'https://wxcdn.c3o.re')
        for url in ('http://example.test', 'https://example.test', 'http://localhost:80',
                    'http://127.0.0.1:80@evil.test', 'http://127.0.0.1:80/../',
                    remote.BASE_URL + '?x=y', remote.BASE_URL + '#frag',
                    remote.BASE_URL + '\r\nX: value', remote.BASE_URL + '.invalid'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                remote.endpoint(url)
        with self.assertRaises(TypeError):
            remote.Relay.download(None, None, FILEID, 'orig', 4096, aeskey=SECRET)

    def test_local_decryption_and_complete_format_checks(self):
        ref = plugin._inspect(image(size=(20, 15)))
        for fmt in ('PNG', 'JPEG', 'GIF', 'BMP', 'WEBP'):
            with self.subTest(fmt=fmt):
                data = image(fmt)
                self.assertEqual(plugin._decrypt(encrypt(data), SECRET), data)
                self.assertTrue(plugin._better_image(data, ref))
                with self.assertRaises((ValueError, OSError, SyntaxError)):
                    plugin._better_image(data[:-1], ref)
        blurred = io.BytesIO()
        with Image.open(io.BytesIO(image())) as source:
            source.filter(ImageFilter.GaussianBlur(20)).save(blurred, 'PNG')
        for data in (b'garbage', image(flat=True), image(size=(20, 15)), image(size=(8, 30)),
                     blurred.getvalue()):
            with self.assertRaises((ValueError, OSError)):
                plugin._better_image(data, ref)

    def test_native_non_mac_never_reads_proof_or_sends(self):
        with patch.object(plugin, 'sys', SimpleNamespace(platform='win32')), \
                patch.object(remote, 'proof') as proof, patch.object(remote, 'request') as send:
            self.assertIsNone(plugin.upgrade({'macos_wxcdn_enabled': True}, {}, 'unused'))
            proof.assert_not_called()
            send.assert_not_called()

    def test_https_uses_verified_context_and_rejects_redirect(self):
        # Exercise the TLS branch with no socket or trust store access.
        with patch.object(remote.ssl, 'create_default_context') as context, \
                patch.object(remote.http.client, 'HTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = None
            result = HTTP_REQUEST('https://127.0.0.1:1', 'POST', '/token', {}, b'fixture',
                                  2048, time.monotonic() + 3)
            self.assertEqual(result, (302, None, b''))
            context.assert_called_once_with()
            self.assertIs(connection.call_args.kwargs['context'], context.return_value)
            connection.return_value.request.assert_called_once()


class Synthetic:
    # Preserve Darwin's alias spelling all the way to the Worker.
    tmpdir = '/var/tmp' if sys.platform == 'darwin' else None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.tmpdir)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.account = self.root / 'xwechat_files' / (ACCOUNT + '_12ab')
        self.proof = self.account.parent / 'all_users' / 'config'
        self.proof.mkdir(parents=True)
        for name in ('global_config', 'global_config.crc'):
            (self.proof / name).write_bytes(b'fixture-' + name.encode())
        self.thumb = self.account / 'msg' / 'attach' / 'synthetic_t.dat'
        self.thumb.parent.mkdir(parents=True)
        self.preview = self.root / 'preview.png'
        self.preview.write_bytes(image(size=(20, 15)))
        self.thumb.write_bytes(self.preview.read_bytes())
        self.config = dict(binding_id=1, wechat_talker='sample@chatroom',
                           feishu_chat_id='fixture-target', lark_profile='fixture',
                           source_account='sample', sender_map={'fixture': '测试发言人'},
                           data_dir=str(self.root), media_dir=str(self.root / 'stage'),
                           image_original_wait_seconds=0, macos_wxcdn_enabled=True,
                           macos_wxcdn_source_account='sample', macos_wxcdn_wxid=ACCOUNT,
                           macos_wxcdn_account_dir=str(self.account),
                           macos_wxcdn_base_url='http://127.0.0.1:1')
        self.row = dict(talker=self.config['wechat_talker'], local_id=1, create_time=100,
                        kind_name='image', local_type=3, sender_wxid='fixture', server_id=101,
                        content=f'<msg><img aeskey="{SECRET.hex()}" cdnbigimgurl="{FILEID}" /></msg>')
        self.cache = self.root / 'wxcdn'
        self.calls = []
        self.sent = []
        self.images = []
        self.responses = []
        self.resources = [dict(local_path=str(self.thumb), thumbnail_only=True)]
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for module in (plugin, image_original):
            self.stack.enter_context(patch.object(module, 'sys', SimpleNamespace(platform='darwin')))
        self.stack.enter_context(patch.dict(os.environ, W2F_MEDIA_DIR=self.config['media_dir']))
        self.stack.enter_context(patch.object(mirror.rpc, 'native', return_value=False))
        self.stack.enter_context(patch.object(mirror.subprocess, 'run', side_effect=self.reader))
        self.stack.enter_context(patch.object(mirror, 'run_lark', side_effect=self.lark))
        self.stack.enter_context(patch.object(remote, 'request', self.transport))
        self.stack.enter_context(patch.object(mirror.urllib.request, 'urlopen', side_effect=AssertionError))
        self.store = MirrorStore(self.root / 'store.db')
        self.store.initialize(self.config)
        self.store.initialize_cursor(1, 0)

    def reader(self, cmd, **kwargs):
        self.assertIn(cmd[1], ('media', 'image-resource'))
        data = {'resources': self.resources} if cmd[1] == 'media' else {}
        return SimpleNamespace(returncode=0, stdout=json.dumps({'data': data}), stderr='')

    def lark(self, config, args):
        self.sent.append(args)
        if '--image' in args:
            self.images.append(Path(args[args.index('--image') + 1]).read_bytes())
        return {'data': {'message_id': 'fixture-' + str(len(self.sent))}}

    def transport(self, origin, method, path, headers, body, limit, deadline):
        self.calls.append((origin, method, path, headers, body))
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return 200, None, GRANT if method == 'POST' else encrypt(image())

    def fetch(self, **settings):
        return plugin.upgrade({**self.config, **settings},
                              dict(self.row, _wxcdn_thumbnail=self.thumb), self.preview)

    def check_wire(self):
        for origin, method, path, headers, body in self.calls:
            wire = repr((origin, method, path, headers, body)).lower()
            for item in (SECRET.hex(), SECRET.decode(), 'aeskey', 'key=', '<msg'):
                self.assertNotIn(item, wire)
            if method == 'POST':
                self.assertEqual(path, '/token')
                self.assertEqual(set(headers), {'Content-Type'})
                self.assertNotIn(FILEID.encode(), body)
                for value in (b'weixinIDFolder', ACCOUNT.encode(), b'fixture-global_config\r\n',
                              b'fixture-global_config.crc\r\n'):
                    self.assertIn(value, body)
            else:
                self.assertEqual((method, path, headers, body),
                                 ('GET', f'/download?fileid={FILEID}&type=orig',
                                  {'Authorization': 'Bearer ' + TOKEN}, None))

    def deliver_pair(self):
        base = self.store.get_cursor(1)
        rows = [dict(self.row, local_id=base + 1, server_id=base + 101),
                dict(self.row, local_id=base + 2, server_id=base + 102, kind_name='text',
                     local_type=1, content='下一条', text='下一条')]
        page = dict(contract='ordered_sync_v1', messages=rows, has_more=False, through_local_id=base + 2)
        self.assertEqual(mirror.recover_once(self.config, self.store, lambda *args: page), 2)
        self.assertEqual(self.store.get_cursor(1), base + 2)
        self.assertIn('下一条', repr(self.sent[-1]))
        self.assertEqual(self.store.recovery(1)['phase'], 'idle')
        for row in rows:
            self.assertEqual(self.store.message_state(mirror.message_key(row)), 'sent')
        self.check_wire()

    @contextlib.contextmanager
    def loopback(self, handler):
        with HTTPServer(('127.0.0.1', 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                self.config['macos_wxcdn_base_url'] = 'http://127.0.0.1:' + str(server.server_port)
                with patch.object(remote, 'request', HTTP_REQUEST):
                    yield
            finally:
                server.shutdown()
                thread.join()


if sys.platform == 'darwin':
    class DarwinVarTmp(Synthetic, unittest.TestCase):
        def test_alias_directory_still_pins_every_component(self):
            with remote.directory(self.root) as fd:
                self.assertTrue(os.path.samestat(os.fstat(fd), self.root.stat()))
            linked = self.root / 'alias'
            linked.symlink_to(self.account)
            with self.assertRaises(OSError), remote.directory(linked / 'msg'):
                self.fail('nested symlink accepted')

        def test_alias_worker_delivery_and_shared_state(self):
            seen = []
            original = image('JPEG')

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    self.rfile.read(int(self.headers.get('Content-Length', 0)))
                    seen.append((self.command, self.path))
                    payload = GRANT if self.command == 'POST' else encrypt(original)
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

                do_POST = do_GET

            raw = self.root
            self.assertEqual(raw.parent, Path(self.tmpdir))
            private = Path('/private') / raw.relative_to('/')
            with self.loopback(Handler):
                for data, account, thumb in ((raw, raw, raw), (private, raw, private),
                                             (private, private, raw), (raw, private, private)):
                    with self.subTest(data=data, account=account, thumb=thumb):
                        self.config['data_dir'] = str(data)
                        self.config['macos_wxcdn_account_dir'] = str(account / self.account.relative_to(raw))
                        self.resources[0]['local_path'] = str(thumb / self.thumb.relative_to(raw))
                        before = len(seen)
                        self.deliver_pair()
                        expected = [('POST', '/token')] if not before else []
                        expected.append(('GET', '/download?fileid=' + FILEID + '&type=orig'))
                        self.assertEqual(seen[before:], expected)
                        self.assertEqual(self.images[-1], original)
                        self.assertNotIn('缩略图', repr(self.sent[-3]))
                        upload = self.sent[-2]
                        self.assertEqual(Path(upload[upload.index('--image') + 1]).parent, private / 'wxcdn')
            self.assertEqual(len(list(self.cache.glob('*.json'))), 1)
            self.assertEqual(self.store.list_media_failures(), [])

    class DarwinTmp(DarwinVarTmp):
        tmpdir = '/tmp'


# POSIX descriptor and flock behavior is exercised on both macOS and Linux CI.
if os.name == 'posix':
    class Worker(Synthetic, unittest.TestCase):
        def test_alias_matching_is_lexical_and_darwin_only(self):
            with patch.object(remote, 'sys', SimpleNamespace(platform='darwin')):
                for root in ('/var', '/tmp'):
                    self.assertEqual(remote.local_path(Path(root)), Path('/private' + root))
                for value in ('/various/a', '/tmp-old/b', '/root/tmp/c', '/private/var/tmp/d'):
                    self.assertEqual(remote.local_path(Path(value)), Path(value))
                for value in ('var/a', 'tmp/b', '//tmp/c', '/var/tmp/../d', '/tmp/a/../../e'):
                    with self.assertRaises(ValueError):
                        remote.local_path(Path(value))
            with patch.object(remote, 'sys', SimpleNamespace(platform='linux')):
                for value in ('/var/tmp/a', '/tmp/b'):
                    self.assertEqual(remote.local_path(Path(value)), Path(value))

        def test_success_private_dedup_receipts_and_redaction(self):
            with patch.object(remote, 'proof', wraps=remote.proof) as proof:
                self.deliver_pair()
                original = self.cache / (hashlib.md5(image()).hexdigest() + '.png')
                modified = original.stat().st_mtime_ns
                self.deliver_pair()
                self.assertEqual(proof.call_count, 1)
                self.assertEqual(modified, original.stat().st_mtime_ns)
            self.assertEqual(self.images, [image(), image()])
            self.assertEqual(self.thumb.read_bytes(), self.preview.read_bytes())
            self.assertEqual(self.store.list_media_failures(), [])
            self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o700)
            self.assertEqual(len(list(self.cache.iterdir())), 2)
            for path in self.cache.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual([c[1] for c in self.calls], ['POST', 'GET', 'GET'])
            shown = repr((self.sent, list(self.cache.iterdir()), self.store.status(1)))
            for item in (ACCOUNT, SECRET.hex(), TOKEN, FILEID, 'global_config'):
                self.assertNotIn(item, shown)

        def test_disabled_wrong_type_and_local_first(self):
            with patch.object(remote, 'read', side_effect=AssertionError) as read:
                del self.config['macos_wxcdn_enabled']
                self.deliver_pair()
                for flag in (False, 'true', 1, 1.0, None, ['image']):
                    self.config['macos_wxcdn_enabled'] = flag
                    self.deliver_pair()
                self.config['macos_wxcdn_enabled'] = True
                for wrong in ('3', 3.0, 43, 49):
                    self.row['local_type'] = wrong
                    self.deliver_pair()
                self.row['local_type'] = 3
                self.assertIsNone(self.fetch(macos_wxcdn_media_types=['video']))
                for filename in ('synthetic.dat', 'synthetic_h.dat'):
                    path = self.thumb.with_name(filename)
                    path.write_bytes(image())
                    self.assertIsNone(self.fetch())
                    self.resources.append(dict(local_path=str(path)))
                    self.deliver_pair()
                    self.assertEqual(self.images[-1], image())
                    self.resources.pop()
                    path.unlink()
                self.resources = [dict(local_path=str(self.preview), thumbnail_only=True)]
                self.deliver_pair()
                read.assert_not_called()
            self.assertEqual(self.calls, [])
            self.assertFalse(self.cache.exists())

        def test_failed_downloads_preserve_preview_next_message_and_local_recovery(self):
            for i, response in enumerate(((429, '90', b''), (403, None, b'account_frozen'),
                                          (404, None, b''), (401, None, b''), TimeoutError(),
                                          OSError(), (200, None, b''), (200, None, image()),
                                          (200, None, encrypt(b'garbage')), (200, None, encrypt(image()[:-5])),
                                          (200, None, encrypt(self.preview.read_bytes())),
                                          (200, None, encrypt(image(flat=True))))):
                with self.subTest(case=i):
                    self.config['macos_wxcdn_base_url'] = f'http://127.0.0.1:{1000+i}'
                    self.responses = [(200, None, GRANT), response]
                    self.deliver_pair()
                    self.assertEqual(len(self.calls), 2 * (i + 1))
                    self.assertEqual(self.images[-1], self.preview.read_bytes())
                    self.assertIn('缩略图', repr(self.sent[-3]))
                    jobs = self.store.list_media_failures()
                    self.assertEqual(len(jobs), i + 1)
                    self.assertEqual(jobs[0]['media_type'], 'image_original')
                    self.assertEqual(jobs[0]['state'], 'pending')
            path = self.thumb.with_name('synthetic.dat')
            path.write_bytes(image())
            self.resources.append(dict(local_path=str(path)))
            with self.store.connect() as db:
                db.execute("UPDATE media_jobs SET created_at=0 WHERE media_type='image_original'")
            mirror.retry_media_jobs(self.config, self.store)
            self.assertIn('+messages-reply', repr(self.sent[-1]))
            self.assertEqual(self.images[-1], image())
            self.assertEqual(len(self.calls), 24)

        def test_unknown_feishu_receipt_preserves_same_bytes(self):
            def uncertain(config, args):
                receipt = self.lark(config, args)
                if '--image' in args:
                    raise mirror.CliError('timeout', uncertain=True)
                return receipt
            with patch.object(mirror, 'run_lark', side_effect=uncertain), self.assertRaises(mirror.CliError):
                mirror.send_row(self.config, self.row, {}, self.store)
            mirror.send_row(self.config, self.row, {}, self.store)
            self.assertEqual(self.images, [image(), image()])
            self.assertEqual(self.sent[-1], self.sent[-2])
            self.assertEqual(len(self.calls), 2)

        def test_injection_missing_proof_and_wrong_account_fail_closed(self):
            for wrong in ('https://example.test/', FILEID + '&amp;key=leak', FILEID + SECRET.hex(),
                          'x' * 4096, 'aabb', 'fileid?x=1'):
                with patch.dict(self.row, content=self.row['content'].replace(FILEID, wrong)):
                    self.assertIsNone(self.fetch())
            for wrong in ('', 'a' * 31, 'z' * 32, 'ff' * 32):
                with patch.dict(self.row, content=self.row['content'].replace(SECRET.hex(), wrong)):
                    self.assertIsNone(self.fetch())
            self.assertIsNone(self.fetch(macos_wxcdn_source_account='other'))
            self.assertIsNone(self.fetch(macos_wxcdn_wxid='other'))
            self.assertIsNone(self.fetch(macos_wxcdn_account_dir=str(self.root / '..' / self.root.name)))
            (self.proof / 'global_config.crc').unlink()
            self.assertIsNone(self.fetch())
            self.assertFalse(self.calls)

        def test_no_secret_in_diagnostics_and_extra_auth_material_rejected(self):
            markers = [TOKEN, ACCOUNT, 'global_config', FILEID, SECRET.hex()]
            self.responses = [OSError(' '.join(markers))]
            with self.assertLogs(plugin._LOG, 'WARNING') as logs:
                self.deliver_pair()
                (self.proof / 'global_config').write_bytes(b'login_key=synthetic')
                self.assertIsNone(self.fetch(macos_wxcdn_base_url='http://127.0.0.1:2'))
            self.assertEqual(len(self.calls), 1)
            for marker in markers:
                self.assertNotIn(marker, repr((logs.output, self.sent, self.store.list_media_failures())))

        def test_secret_sentinel_in_proof_or_reflected_grant_never_leaves(self):
            source = self.proof / 'global_config'
            for port, secret in enumerate((SECRET, SECRET.hex().upper().encode()), 2):
                source.write_bytes(b'fixture-' + secret)
                self.assertIsNone(self.fetch(macos_wxcdn_base_url=f'http://127.0.0.1:{port}'))
            self.assertEqual(self.calls, [])
            source.write_bytes(b'fixture-global_config')
            self.responses = [(200, None, json.dumps({'token': SECRET.hex()}).encode())]
            self.assertIsNone(self.fetch())
            self.assertEqual([c[1] for c in self.calls], ['POST'])
            for state in self.cache.glob('*.json'):
                self.assertNotIn(SECRET.hex(), state.read_text())
            self.check_wire()

        def test_private_state_permissions_links_and_cache_collision(self):
            path = self.fetch()
            token = next(self.cache.glob('*.json'))
            self.assertIn(TOKEN, token.read_text())
            self.calls.clear()
            for item, mode, correct in ((token, 0o640, 0o600), (self.cache, 0o750, 0o700)):
                item.chmod(mode)
                self.assertIsNone(self.fetch())
                item.chmod(correct)
            for port, item in enumerate((token, self.cache, self.account / 'msg', self.proof,
                                         self.proof / 'global_config', self.proof / 'global_config.crc'), 2):
                moved = item.with_name(item.name + '.moved')
                item.rename(moved)
                item.symlink_to(moved)
                try:
                    self.assertIsNone(self.fetch(macos_wxcdn_base_url='http://127.0.0.1:1'
                                                 if item in (token, self.cache) else
                                                 f'http://127.0.0.1:{port}'))
                finally:
                    item.unlink()
                    moved.rename(item)
            self.assertFalse(self.calls)
            # Even a private, byte-identical target inside wxcdn must be rejected.
            moved = path.with_suffix('.moved')
            path.rename(moved)
            path.symlink_to(moved.name)
            try:
                self.assertIsNone(self.fetch())
                self.assertTrue(path.is_symlink())
                self.assertEqual(moved.read_bytes(), image())
                self.assertEqual([call[1] for call in self.calls], ['GET'])
            finally:
                path.unlink()
                moved.rename(path)
            path.write_bytes(b'existing-content')
            self.assertIsNone(self.fetch())
            self.assertEqual(path.read_bytes(), b'existing-content')
            path.unlink()
            path.symlink_to(self.preview)
            self.assertIsNone(self.fetch())
            self.assertEqual(self.preview.read_bytes(), image(size=(20, 15)))

        def test_account_and_origin_isolation(self):
            self.assertTrue(self.fetch())
            self.assertTrue(self.fetch(macos_wxcdn_base_url='http://127.0.0.1:2'))
            self.assertTrue(self.fetch(source_account='other', macos_wxcdn_source_account='other'))
            other = self.account.parent / 'fixture_other'
            self.account.rename(other)
            self.thumb = other / self.thumb.relative_to(self.account)
            self.assertTrue(self.fetch(macos_wxcdn_wxid=other.name, macos_wxcdn_account_dir=str(other)))
            self.assertEqual([c[1] for c in self.calls], ['POST', 'GET'] * 4)
            self.assertEqual(len(list(self.cache.glob('*.json'))), 4)

        def test_cached_401_refresh_once_and_minimum_issue_interval(self):
            with patch.object(remote.time, 'time', return_value=1000) as now:
                self.assertTrue(self.fetch())
                self.responses = [(401, None, b'')]
                self.assertIsNone(self.fetch())
                self.assertEqual([c[1] for c in self.calls], ['POST', 'GET', 'GET'])
                now.return_value += 5
                self.assertTrue(self.fetch())
                now.return_value += 5
                self.responses = [(401, None, b''), (200, None, GRANT), (401, None, b'')]
                self.assertIsNone(self.fetch())
                self.assertEqual([c[1] for c in self.calls[-3:]], ['GET', 'POST', 'GET'])
                self.assertIsNone(self.fetch())
                self.assertEqual(len(self.calls), 8)
                self.check_wire()

        def test_persistent_token_and_download_backoff_without_sleep(self):
            with patch.object(remote.time, 'time', return_value=1000) as now, \
                    patch.object(time, 'sleep', side_effect=AssertionError) as sleep:
                self.responses = [(429, '100', b'')]
                self.assertIsNone(self.fetch())
                now.return_value += 99
                self.assertIsNone(self.fetch())
                self.assertEqual(len(self.calls), 1)
                now.return_value += 2
                self.responses = [(200, None, GRANT), (429, '60', b'')]
                self.assertIsNone(self.fetch())
                now.return_value += 59
                self.assertIsNone(self.fetch())
                self.assertEqual(len(self.calls), 3)
                now.return_value += 2
                self.assertTrue(self.fetch())
                self.assertEqual(len(self.calls), 4)
                self.responses = [TimeoutError()]
                for _ in range(2):
                    self.assertIsNone(self.fetch(macos_wxcdn_base_url='http://127.0.0.1:9'))
                self.assertEqual(len(self.calls), 5)
                sleep.assert_not_called()

        def test_concurrent_gate_and_total_deadline(self):
            entered, release = threading.Event(), threading.Event()

            def stall(*args):
                entered.set()
                release.wait(4)
                return self.transport(*args)

            with patch.object(remote, 'request', stall):
                try:
                    start = time.monotonic()
                    self.assertIsNone(self.fetch(macos_wxcdn_timeout_seconds=0.15))
                    self.assertTrue(entered.is_set())
                    self.assertIsNone(self.fetch())
                    self.assertLess(time.monotonic() - start, 2)
                finally:
                    release.set()
                    self.assertTrue(plugin._GATE.acquire(timeout=3))
                    plugin._GATE.release()
            self.assertEqual([c[1] for c in self.calls], ['POST'])
            import fcntl
            with remote.directory(self.cache) as fd:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertIsNone(self.fetch())
            self.assertEqual(len(self.calls), 1)

        def test_wire_loopback_no_redirect_or_extra_read(self):
            seen = []
            replies = [(200, GRANT), (200, encrypt(image('JPEG'))),
                       (307, b''), (200, b'x' * 2049), (200, encrypt(b'invalid'))]

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                    seen.append((self.command, self.path, dict(self.headers), body))
                    code, payload = replies.pop(0)
                    self.send_response(code)
                    if code == 307:
                        self.send_header('Location', '/must-not-follow')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

                do_POST = do_GET

            with self.loopback(Handler):
                self.assertEqual(self.fetch().read_bytes(), image('JPEG'))
                for _ in range(3):
                    self.assertIsNone(self.fetch(macos_wxcdn_max_bytes=2048))
                    state = next(self.cache.glob('*.json'))
                    data = json.loads(state.read_text())
                    data.pop('pause', None)
                    state.write_text(json.dumps(data))
            self.assertFalse(replies)
            self.assertEqual(len(seen), 5)
            for method, path, headers, body in seen:
                for item in (SECRET.decode(), SECRET.hex(), 'key=', 'aeskey', '<msg'):
                    self.assertNotIn(item, repr((path, headers, body)).lower())
                if method == 'GET':
                    self.assertEqual(path, '/download?fileid=' + FILEID + '&type=orig')
                    self.assertEqual(set(headers), {'Host', 'Accept-Encoding', 'Authorization'})
                    self.assertEqual(headers['Authorization'], 'Bearer ' + TOKEN)
                    self.assertEqual(body, b'')
                else:
                    self.assertEqual(path, '/token')
                    self.assertEqual(set(headers), {'Host', 'Accept-Encoding', 'Content-Type', 'Content-Length'})
                    self.assertEqual(body.count(b'Content-Disposition:'), 3)
