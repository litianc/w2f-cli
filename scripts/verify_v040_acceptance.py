#!/usr/bin/env python3
"""Automated L1/L2 6-criteria acceptance verification for w2f-cli v0.4.0 cloud, media, Mac & diagnostics."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
import uvicorn  # noqa: E402

from client.collector import Collector  # noqa: E402
from client.mac_service import install_service  # noqa: E402
from client.upload import Uploader  # noqa: E402
from cloud.app import Settings, create_app  # noqa: E402
from cloud.applications import Applications  # noqa: E402
from cloud.delivery import Delivery, SAFE_RETRY_SECONDS  # noqa: E402
from cloud.diagnostics import DiagnosticsService, REDACTED, mask_app_id  # noqa: E402
from cloud.feishu import DeliveryError, Feishu  # noqa: E402
from cloud.runtime import certificate_files  # noqa: E402
from cloud.tests._feishu_mock import FeishuMockServer  # noqa: E402
from cloud.tests._pg_sqlite import SqliteBackedStore  # noqa: E402
from w2f_protocol.ingest import VERSION  # noqa: E402

SYNTHETIC_READER = '''
import json, sys
from pathlib import Path
args = sys.argv[1:]
def arg(name, default=None):
    return args[args.index(name) + 1] if name in args else default

cmd = args[0] if args else ''
if cmd == 'doctor':
    print(json.dumps({'ok': True, 'checks': [{'name': 'synthetic', 'ok': True}]}, ensure_ascii=False))
elif cmd == 'sync-page':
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


class _MemoryLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[str] = []

    def emit(self, record):
        try:
            self.records.append(self.format(record))
        except Exception:
            self.records.append(str(record.getMessage()))


class _MutableClock:
    def __init__(self, initial: float = 1_750_000_000.0):
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _FaultInjectingTransport:
    """Thin wrapper around Feishu transport for deterministic retry/unknown testing."""

    def __init__(self, inner: Feishu):
        self.inner = inner
        self.fail_send_with: DeliveryError | None = None

    def token(self, app_id: str, user_id: str) -> str:
        return self.inner.token(app_id, user_id)

    def send(self, payload: dict, token: str) -> str:
        if self.fail_send_with is not None:
            raise self.fail_send_with
        return self.inner.send(payload, token)


def _assert(cond: bool, message: str, counter: list[int]) -> None:
    counter[0] += 1
    if not cond:
        raise AssertionError(message)


class AcceptanceHarness:
    """Isolated mock-Feishu + SQLite/PG-compat cloud test environment."""

    def __init__(self):
        self._temp = tempfile.TemporaryDirectory(prefix='w2f-v040-accept-')
        self.root = Path(self._temp.name).resolve()
        self.data_dir = self.root / 'cloud-data'
        self.media_dir = self.root / 'cloud-media'
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / 'cloud.sqlite3'
        self.clock = _MutableClock()
        self.settings = Settings(
            'v040-ci',
            'a' * 40,
            self.data_dir,
            'admin',
            'accept-admin-password-0001-keep',
            'accept-db-password-0001-keep',
        )
        self.mock = FeishuMockServer().start()
        self.store = SqliteBackedStore(self.settings, str(self.db_path))
        self.store.migrate()
        self.diagnostics = DiagnosticsService(self.store, clock=self.clock)

        self._env_patch = patch.dict(os.environ, {
            'W2F_FEISHU_BASE_URL': self.mock.base_url,
            'W2F_MEDIA_DIR': str(self.media_dir),
        })
        self._env_patch.start()
        self._store_patch = patch('cloud.app.Store', side_effect=lambda s: SqliteBackedStore(s, str(self.db_path)))
        self._store_patch.start()
        self._pg_patch = patch('cloud.app.psycopg.connect')
        self._pg_patch.start()

        self.app = self._build_app()
        self.client = TestClient(self.app)
        self._tls_server = None
        self._tls_thread = None
        self._tls_url = ''
        self._ca_file = None
        self.auth = (self.settings.admin_user, self.settings.admin_password)
        self.tracked_secrets: list[str] = [
            self.settings.admin_password,
            self.settings.database_password,
        ]
        self.tracked_chat_bodies: list[str] = []

        self._log_handler = _MemoryLogHandler()
        self._log_handler.setFormatter(logging.Formatter('%(levelname)s %(name)s %(message)s'))
        self._root_logger = logging.getLogger()
        self._root_logger.addHandler(self._log_handler)

    def _build_app(self):
        return create_app(self.settings)

    def _start_tls_server(self) -> tuple[str, Path]:
        if self._tls_server is not None and self._ca_file is not None:
            return self._tls_url, self._ca_file
        tls_root = self.root / 'tls-state'
        tls_root.mkdir(parents=True, exist_ok=True)
        certificate_files(tls_root, '127.0.0.1')
        self._ca_file = tls_root / 'pki/ca.crt'
        port = _free_port()
        self._tls_url = f'https://127.0.0.1:{port}'
        config = uvicorn.Config(
            self.app,
            host='127.0.0.1',
            port=port,
            ssl_keyfile=str(tls_root / 'tls/server.key'),
            ssl_certfile=str(tls_root / 'tls/server.crt'),
            log_level='error',
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self._tls_server = server
        self._tls_thread = thread
        ctx = ssl.create_default_context(cafile=str(self._ca_file))
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ctx),
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with opener.open(f'{self._tls_url}/health/live', timeout=1) as resp:
                    if resp.status == 200:
                        return self._tls_url, self._ca_file
            except Exception:
                time.sleep(0.05)
        raise RuntimeError('Local TLS cloud server failed to become ready')

    def _stop_tls_server(self) -> None:
        if self._tls_server is not None:
            self._tls_server.should_exit = True
            if self._tls_thread is not None:
                self._tls_thread.join(timeout=5)
            self._tls_server = None
            self._tls_thread = None

    def close(self) -> None:
        self._root_logger.removeHandler(self._log_handler)
        self._stop_tls_server()
        self.client.close()
        self._pg_patch.stop()
        self._store_patch.stop()
        self._env_patch.stop()
        self.mock.stop()
        self._temp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def assert_no_secrets(
        self,
        text_payload: str,
        *,
        forbid_chat_bodies: bool = False,
        allow_redacted_secret_keys: bool = False,
    ) -> None:
        for secret in self.tracked_secrets:
            if secret in text_payload:
                raise AssertionError('Tracked secret leaked into output')
        markers = ('secret_cipher', 'tenant_access_token', 'mock-token-', 'storage_relpath')
        if not allow_redacted_secret_keys:
            markers = markers + ('"app_secret"',)
        for marker in markers:
            if marker in text_payload:
                raise AssertionError(f'Sensitive marker {marker!r} leaked into output')
        if forbid_chat_bodies:
            for body in self.tracked_chat_bodies:
                if body and body in text_payload:
                    raise AssertionError('Private chat body leaked into diagnostics/overview output')

    def get(self, path: str, *, auth: bool = True, forbid_chat_bodies: bool = False):
        resp = self.client.get(path, auth=self.auth if auth else None)
        self.assert_no_secrets(resp.text, forbid_chat_bodies=forbid_chat_bodies)
        return resp

    def post(self, path: str, body: dict, *, auth: bool = True, origin: str | None = None):
        headers = {}
        if origin is not None:
            headers['Origin'] = origin
        resp = self.client.post(path, json=body, headers=headers, auth=self.auth if auth else None)
        self.assert_no_secrets(resp.text)
        return resp

    def create_user_and_device(self, name: str, account: str) -> tuple[str, str, str]:
        uid = str(uuid.uuid4())
        r = self.post('/api/admin/users', dict(request_id=uid, display_name=name))
        if r.status_code != 200:
            raise AssertionError(f'create_user failed: {r.status_code} {r.text}')
        rc = self.post(f'/api/admin/users/{uid}/codes', dict(request_id=str(uuid.uuid4())))
        if rc.status_code != 200:
            raise AssertionError(f'create_code failed: {rc.status_code} {rc.text}')
        code = rc.json()['code']
        dev_id = str(uuid.uuid4())
        dev_token = 'dev-tok-' + uuid.uuid4().hex + '-' + uuid.uuid4().hex
        self.tracked_secrets.append(dev_token)
        re_resp = self.post(
            '/api/v1/enrollments',
            dict(
                code=code,
                device_id=dev_id,
                source_account=account,
                token=dev_token,
                client_version='0.4.0-accept.1',
                platform='darwin',
            ),
            auth=False,
        )
        if re_resp.status_code != 200:
            raise AssertionError(f'enroll failed: {re_resp.status_code} {re_resp.text}')
        return uid, dev_id, dev_token

    def create_app(self, user_id: str, app_id: str, display_name: str) -> tuple[str, str, str]:
        secret = 'synthetic-' + uuid.uuid4().hex
        self.tracked_secrets.append(secret)
        self.mock.apps[app_id] = secret
        r = self.post(
            f'/api/admin/users/{user_id}/apps',
            dict(
                request_id=str(uuid.uuid4()),
                app_id=app_id,
                app_secret=secret,
                display_name=display_name,
            ),
        )
        if r.status_code != 200:
            raise AssertionError(f'create_app failed: {r.status_code} {r.text}')
        return r.json()['id'], app_id, secret

    def ingest_text(
        self,
        device_id: str,
        account: str,
        dev_token: str,
        stream_id: str,
        seq: int,
        local_id: int,
        talker: str,
        sender_wxid: str,
        sender_nick: str,
        text_body: str,
        *,
        event_id: str | None = None,
    ):
        ev_id = event_id or str(uuid.uuid4())
        self.tracked_chat_bodies.append(text_body)
        payload = dict(
            protocol=VERSION,
            device_id=device_id,
            source_account=account,
            auth_version=1,
            events=[dict(
                sequence=seq,
                event_id=ev_id,
                stream_id=stream_id,
                message=dict(
                    talker=talker,
                    local_id=local_id,
                    create_time=1_750_000_000 + seq,
                    sender_wxid=sender_wxid,
                    sender=sender_nick,
                    local_type=1,
                    kind_name='text',
                    text=text_body,
                ),
            )],
        )
        r = self.client.post('/api/v1/events', json=payload, headers={'Authorization': f'Bearer {dev_token}'})
        self.assert_no_secrets(r.text)
        return r, ev_id

    def transport(self) -> Feishu:
        return Feishu(
            'v040-ci',
            '/run/secrets/feishu_apps',
            self.mock.base_url,
            credentials_provider=Applications(self.store).credential,
        )

    # ------------------------------------------------------------------
    # Criterion 1: Multi-tenant isolation & zero app_secret leakage
    # ------------------------------------------------------------------
    def criterion_1_isolation_and_secret_redaction(self) -> dict:
        checks = [0]
        user_a, dev_a, _ = self.create_user_and_device('验收租户甲', 'accept_acct_a')
        user_b, dev_b, _ = self.create_user_and_device('验收租户乙', 'accept_acct_b')
        app_a_uuid, app_a_id, secret_a = self.create_app(user_a, 'cli_verify_accept_iso_a', '甲专用应用')
        app_b_uuid, app_b_id, _ = self.create_app(user_b, 'cli_verify_accept_iso_b', '乙专用应用')

        _assert(self.get(f'/api/admin/users/{user_a}/contacts', auth=False).status_code == 401, 'unauthenticated API must return 401', checks)
        _assert(self.get('/admin/overview', auth=False).status_code == 401, 'unauthenticated overview UI must return 401', checks)
        _assert(self.get('/admin/api/overview', auth=False).status_code == 401, 'unauthenticated overview API must return 401', checks)
        _assert(self.get('/admin/api/diagnostics', auth=False).status_code == 401, 'unauthenticated diagnostics API must return 401', checks)
        _assert(
            self.post(
                f'/api/admin/users/{user_a}/contacts',
                dict(request_id=str(uuid.uuid4()), confirmed_name='跨源请求', member_type='internal'),
                origin='https://evil.invalid',
            ).status_code == 403,
            'cross-origin POST must return 403',
            checks,
        )

        c_a = self.post(
            f'/api/admin/users/{user_a}/contacts',
            dict(request_id=str(uuid.uuid4()), confirmed_name='甲独有联系人', member_type='internal'),
        ).json()
        self.post(
            f'/api/admin/users/{user_a}/contacts/{c_a["id"]}/feishu',
            dict(
                request_id=str(uuid.uuid4()),
                application_id=app_a_uuid,
                feishu_open_id='ou_verify_accept_a1',
                feishu_name='甲独有同事',
                source='manual',
            ),
        )
        cr_a = self.post(
            f'/api/admin/users/{user_a}/apps/{app_a_uuid}/chats/create',
            dict(request_id=str(uuid.uuid4()), chat_name='甲独有目标群', contact_ids=[c_a['id']]),
        ).json()
        chat_a_id = cr_a['chat_id']
        bind_a = self.post(
            f'/api/admin/users/{user_a}/bindings',
            dict(
                request_id=str(uuid.uuid4()),
                device_id=dev_a,
                talker='accept-iso-a@chatroom',
                application_id=app_a_uuid,
                chat_id=chat_a_id,
                verify_target=True,
                enable_delivery=False,
            ),
        ).json()['binding']

        # Cross-tenant rejections (all must return 404)
        _assert(self.get(f'/api/admin/users/{user_b}/contacts/{c_a["id"]}').status_code == 404, 'User B cannot read User A contact', checks)
        _assert(
            self.post(
                f'/api/admin/users/{user_b}/contacts/{c_a["id"]}',
                dict(expected_revision=1, confirmed_name='篡改', member_type='internal'),
            ).status_code == 404,
            'User B cannot mutate User A contact',
            checks,
        )
        _assert(self.get(f'/api/admin/users/{user_b}/apps/{app_a_uuid}').status_code == 404, 'User B cannot read User A app', checks)
        _assert(self.get(f'/api/admin/users/{user_b}/apps/{app_a_uuid}/directory').status_code == 404, 'User B cannot use User A directory', checks)
        _assert(self.get(f'/api/admin/users/{user_b}/apps/{app_a_uuid}/chats').status_code == 404, 'User B cannot list User A chats', checks)
        _assert(
            self.post(
                f'/api/admin/users/{user_b}/apps/{app_a_uuid}/chats/create',
                dict(request_id=str(uuid.uuid4()), chat_name='越权建群'),
            ).status_code == 404,
            'User B cannot create chat with User A app',
            checks,
        )
        _assert(self.get(f'/api/admin/users/{user_b}/chat-creations/{cr_a["id"]}').status_code == 404, 'User B cannot read User A chat creation', checks)
        _assert(
            self.post(
                f'/api/admin/users/{user_b}/bindings',
                dict(
                    request_id=str(uuid.uuid4()),
                    device_id=dev_b,
                    talker='accept-iso-b@chatroom',
                    application_id=app_a_uuid,
                    chat_id=chat_a_id,
                ),
            ).status_code == 404,
            'User B cannot bind User A app',
            checks,
        )
        _assert(
            self.post(
                f'/api/admin/users/{user_b}/bindings/{bind_a["id"]}/delivery',
                dict(enabled=True, reason='越权控制'),
            ).status_code == 404,
            'User B cannot toggle User A binding delivery',
            checks,
        )

        # Raw secret embedded in upstream Feishu error message must never leak
        self.mock.app_modes[app_a_id] = 'permission_dir'
        dir_denied = self.get(f'/api/admin/users/{user_a}/apps/{app_a_uuid}/directory?query=test')
        _assert(dir_denied.status_code == 200 and dir_denied.json()['permission_denied'], 'directory denial handled cleanly', checks)
        _assert(secret_a not in dir_denied.text, 'app_secret did not leak in directory denial', checks)

        self.mock.app_modes[app_a_id] = 'permission_create'
        create_denied = self.post(
            f'/api/admin/users/{user_a}/apps/{app_a_uuid}/chats/create',
            dict(request_id=str(uuid.uuid4()), chat_name='无权限群'),
        )
        _assert(create_denied.status_code == 403, 'missing create permission returns 403', checks)
        _assert(secret_a not in create_denied.text, 'app_secret did not leak in chat create denial', checks)
        self.mock.app_modes[app_a_id] = 'success'

        # Per-user overview & diagnostics isolation
        ov_b = self.get(f'/admin/api/overview?user_id={user_b}', forbid_chat_bodies=True)
        _assert(ov_b.status_code == 200, 'per-user overview API returns 200', checks)
        ov_b_text = ov_b.text
        for forbidden in (user_a, '验收租户甲', dev_a, app_a_uuid, app_a_id, mask_app_id(app_a_id), 'accept-iso-a@chatroom', chat_a_id):
            _assert(forbidden not in ov_b_text, f'User B overview must not expose User A identifier {forbidden}', checks)
        _assert('per_user' not in ov_b.json(), 'scoped overview omits global per_user list', checks)

        diag_b = self.get(f'/admin/api/diagnostics?user_id={user_b}', forbid_chat_bodies=True)
        _assert(diag_b.status_code == 200, 'per-user diagnostics API returns 200', checks)
        for forbidden in (user_a, '验收租户甲', dev_a, app_a_uuid, app_a_id, mask_app_id(app_a_id), 'accept-iso-a@chatroom', chat_a_id):
            _assert(forbidden not in diag_b.text, f'User B diagnostics must not expose User A identifier {forbidden}', checks)

        ov_html_b = self.get(f'/admin/overview?user_id={user_b}', forbid_chat_bodies=True)
        _assert(ov_html_b.status_code == 200, 'per-user overview HTML returns 200', checks)
        for forbidden in (user_a, '验收租户甲', dev_a, app_a_uuid, app_a_id, mask_app_id(app_a_id), 'accept-iso-a@chatroom', chat_a_id):
            _assert(forbidden not in ov_html_b.text, f'User B overview HTML must not expose User A identifier {forbidden}', checks)

        # Global overview & apps API must mask app_id or omit secrets
        ov_global = self.get('/admin/api/overview', forbid_chat_bodies=True)
        _assert(app_a_id not in ov_global.text and app_b_id not in ov_global.text, 'global overview masks raw app_ids', checks)
        _assert(mask_app_id(app_a_id) in ov_global.text and mask_app_id(app_b_id) in ov_global.text, 'global overview displays masked app_ids', checks)

        return dict(assertions_checked=checks[0], users_tested=2)

    # ------------------------------------------------------------------
    # Criterion 2: Contacts tagging, directory lookup, fallback & external block
    # ------------------------------------------------------------------
    def criterion_2_contacts_directory_and_external_block(self) -> dict:
        checks = [0]
        user_id, dev_id, dev_token = self.create_user_and_device('验收通讯录租户', 'accept_acct_dir')
        app_uuid, app_id, secret = self.create_app(user_id, 'cli_verify_accept_dir', '通讯录验收应用')

        chat_id = 'oc_verify_accept_dir_chat'
        self.mock.chats[app_id] = {
            chat_id: dict(chat_id=chat_id, name='实名与目录验收群', bot_in_chat=True, members=set(), chat_status='normal')
        }
        self.mock.departments[app_id] = {
            '0': dict(
                children=['od_product'],
                users=[dict(
                    open_id='ou_verify_accept_zhang', name='张研发', en_name='Zhang',
                    department_ids=['0'], mobile='13800001234', email='zhang@example.com',
                )],
            ),
            'od_product': dict(
                children=[],
                users=[dict(
                    open_id='ou_verify_accept_li', name='李产品', en_name='Li',
                    department_ids=['od_product'], mobile='13900005678', email='li@example.com',
                )],
            ),
        }

        talker = 'accept-dir-room@chatroom'
        bind_res = self.post(
            f'/api/admin/users/{user_id}/bindings',
            dict(
                request_id=str(uuid.uuid4()),
                device_id=dev_id,
                talker=talker,
                application_id=app_uuid,
                chat_id=chat_id,
                verify_target=True,
                enable_delivery=True,
            ),
        ).json()
        stream_id = bind_res['binding']['stream_id']

        # Unmapped sender -> pending sender + raw nickname delivery
        r_ing, _ = self.ingest_text(
            dev_id, 'accept_acct_dir', dev_token, stream_id, 1, 1,
            talker, 'wxid_accept_unmapped', '未确认小王', '目录验收首条消息',
        )
        _assert(r_ing.status_code == 200, 'ingest unmapped sender succeeded', checks)
        pending = self.get(f'/api/admin/users/{user_id}/pending-senders').json()['pending_senders']
        _assert(len(pending) == 1 and pending[0]['wechat_sender_id'] == 'wxid_accept_unmapped', 'pending sender queued', checks)
        Delivery(self.store, self.transport(), clock=self.clock).run_once()
        _assert(self.mock.sent_messages[-1]['text'] == '未确认小王：目录验收首条消息', 'unmapped sender uses raw nickname', checks)

        # Confirm pending sender as external contact
        ext_contact = self.post(
            f'/api/admin/users/{user_id}/pending-senders/{pending[0]["id"]}/confirm',
            dict(request_id=str(uuid.uuid4()), confirmed_name='王外部', member_type='external', notes='合作方'),
        ).json()['contact']
        _assert(ext_contact['member_type'] == 'external', 'pending sender confirmed as external', checks)

        # Create internal contacts
        c_zhang = self.post(
            f'/api/admin/users/{user_id}/contacts',
            dict(request_id=str(uuid.uuid4()), confirmed_name='张研发', member_type='internal'),
        ).json()
        c_li = self.post(
            f'/api/admin/users/{user_id}/contacts',
            dict(request_id=str(uuid.uuid4()), confirmed_name='李产品', member_type='internal'),
        ).json()

        # Directory search (root + nested dept) + mobile exact search
        d_sub = self.get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?query=李产品').json()
        _assert(d_sub['ok'] and not d_sub['permission_denied'], 'directory search succeeded', checks)
        _assert(len(d_sub['candidates']) == 1 and d_sub['candidates'][0]['open_id'] == 'ou_verify_accept_li', 'nested department lookup matched', checks)
        _assert(d_sub['candidates'][0]['masked_mobile'] == '139****5678', 'mobile is masked', checks)

        d_mob = self.get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?mobile=13800001234').json()
        _assert(d_mob['ok'] and d_mob['candidates'][0]['open_id'] == 'ou_verify_accept_zhang', 'batch_get_id mobile lookup matched', checks)

        # Link directory candidate to internal contact
        link_dir = self.post(
            f'/api/admin/users/{user_id}/contacts/{c_li["id"]}/feishu',
            dict(
                request_id=str(uuid.uuid4()),
                application_id=app_uuid,
                feishu_open_id='ou_verify_accept_li',
                feishu_name='李产品',
                source='directory',
            ),
        )
        _assert(link_dir.status_code == 200 and link_dir.json()['source'] == 'directory', 'directory Feishu link succeeded', checks)

        # Missing directory scope -> graceful manual open_id fallback
        self.mock.app_modes[app_id] = 'permission_dir'
        d_denied = self.get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?query=张研发')
        _assert(d_denied.status_code == 200, 'missing directory scope returns structured 200 fallback payload', checks)
        dj = d_denied.json()
        _assert(not dj['ok'] and dj['permission_denied'] and dj['manual_fallback_allowed'], 'manual fallback enabled on permission_denied', checks)
        _assert('contact:contact.base:readonly' in dj['missing_scopes'], 'missing scope surfaced', checks)
        _assert(secret not in d_denied.text, 'secret scrubbed from directory denial', checks)

        link_manual = self.post(
            f'/api/admin/users/{user_id}/contacts/{c_zhang["id"]}/feishu',
            dict(
                request_id=str(uuid.uuid4()),
                application_id=app_uuid,
                feishu_open_id='ou_verify_accept_zhang',
                feishu_name='张研发',
                source='manual',
            ),
        )
        _assert(link_manual.status_code == 200 and link_manual.json()['source'] == 'manual', 'manual open_id fallback link succeeded', checks)
        self.mock.app_modes[app_id] = 'success'

        # Hard blocks against external contacts
        ext_link = self.post(
            f'/api/admin/users/{user_id}/contacts/{ext_contact["id"]}/feishu',
            dict(request_id=str(uuid.uuid4()), application_id=app_uuid, feishu_open_id='ou_verify_ext_blocked', source='manual'),
        )
        _assert(ext_link.status_code == 409 and ext_link.json()['error'] == 'external_contact_not_allowed', 'external Feishu link blocked', checks)

        before_create_calls = self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id)
        ext_create = self.post(
            f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create',
            dict(request_id=str(uuid.uuid4()), chat_name='含外部禁建群', contact_ids=[c_zhang['id'], ext_contact['id']]),
        )
        _assert(ext_create.status_code == 409 and ext_create.json()['error'] == 'external_contact_not_allowed', 'external contact blocked on create_chat', checks)
        _assert(self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id) == before_create_calls, 'zero Feishu create calls on external rejection', checks)

        ext_pull = self.post(
            f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/{chat_id}/members',
            dict(contact_ids=[ext_contact['id']]),
        )
        _assert(ext_pull.status_code == 409 and ext_pull.json()['error'] == 'external_contact_not_allowed', 'external contact blocked on pull_members', checks)

        # Converting internal -> external clears existing Feishu identity
        conv = self.post(
            f'/api/admin/users/{user_id}/contacts/{c_zhang["id"]}',
            dict(expected_revision=c_zhang['revision'], confirmed_name='张研发(外协)', member_type='external'),
        )
        _assert(conv.status_code == 200, 'convert internal to external succeeded', checks)
        c_zhang_after = self.get(f'/api/admin/users/{user_id}/contacts/{c_zhang["id"]}').json()
        _assert(c_zhang_after['feishu_identities'] == [], 'converting to external clears Feishu identities', checks)

        return dict(assertions_checked=checks[0])

    # ------------------------------------------------------------------
    # Criterion 3: Idempotent group creation & batch colleague pull
    # ------------------------------------------------------------------
    def criterion_3_idempotent_chat_create_and_pull(self) -> dict:
        checks = [0]
        user_id, _, _ = self.create_user_and_device('验收建群租户', 'accept_acct_chats')
        app_uuid, app_id, _ = self.create_app(user_id, 'cli_verify_accept_chats', '建群验收应用')

        c1 = self.post(f'/api/admin/users/{user_id}/contacts', dict(request_id=str(uuid.uuid4()), confirmed_name='同事甲', member_type='internal')).json()
        c2 = self.post(f'/api/admin/users/{user_id}/contacts', dict(request_id=str(uuid.uuid4()), confirmed_name='同事乙', member_type='internal')).json()
        c3 = self.post(f'/api/admin/users/{user_id}/contacts', dict(request_id=str(uuid.uuid4()), confirmed_name='同事丙', member_type='internal')).json()

        self.post(f'/api/admin/users/{user_id}/contacts/{c1["id"]}/feishu', dict(request_id=str(uuid.uuid4()), application_id=app_uuid, feishu_open_id='ou_verify_accept_c1', source='manual'))
        self.post(f'/api/admin/users/{user_id}/contacts/{c2["id"]}/feishu', dict(request_id=str(uuid.uuid4()), application_id=app_uuid, feishu_open_id='ou_verify_accept_c2', source='manual'))
        self.post(f'/api/admin/users/{user_id}/contacts/{c3["id"]}/feishu', dict(request_id=str(uuid.uuid4()), application_id=app_uuid, feishu_open_id='ou_verify_accept_c3', source='manual'))

        # 1. Create group + batch pull c1, c2
        req_id = str(uuid.uuid4())
        create_payload = dict(
            request_id=req_id,
            chat_name='验收内部协作群',
            description='Track 3B acceptance',
            owner_contact_id=c1['id'],
            contact_ids=[c1['id'], c2['id']],
        )
        cr = self.post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', create_payload)
        _assert(cr.status_code == 200, f'create_chat succeeded: {cr.text}', checks)
        cj = cr.json()
        _assert(cj['status'] == 'created' and cj['chat_id'].startswith('oc_verify_created_'), 'chat created cleanly', checks)
        _assert(cj['members_result']['status'] == 'succeeded', 'initial batch members pulled', checks)
        chat_id = cj['chat_id']
        _assert(self.mock.chats[app_id][chat_id]['members'] == {'ou_verify_accept_c1', 'ou_verify_accept_c2'}, 'mock chat has initial colleagues', checks)
        calls_after_create = self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id)

        # 2. Duplicate request_id identical payload -> 200 no-op
        dup = self.post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', create_payload)
        _assert(dup.status_code == 200 and dup.json()['chat_id'] == chat_id, 'duplicate request_id returns saved chat', checks)
        _assert(self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id) == calls_after_create, 'duplicate request_id makes zero extra Feishu calls', checks)

        # 3. Mutated request_id -> 409 conflict
        conflict = self.post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', {**create_payload, 'chat_name': '篡改群名'})
        _assert(conflict.status_code == 409 and conflict.json()['error'] == 'chat_creation_conflict', 'mutated request_id returns 409', checks)

        # 4. Batch pull additional colleague c3 into created chat
        pull = self.post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/{chat_id}/members', dict(contact_ids=[c3['id']]))
        _assert(pull.status_code == 200 and pull.json()['status'] == 'succeeded', 'batch pull_members succeeded', checks)
        _assert('ou_verify_accept_c3' in self.mock.chats[app_id][chat_id]['members'], 'c3 added to mock chat', checks)

        # 5. Timeout / dropped response -> 202 needs_reconcile & zero auto-retry on restart
        self.mock.app_modes[app_id] = 'create_503'
        timeout_req = str(uuid.uuid4())
        timeout_payload = dict(request_id=timeout_req, chat_name='超时待核对群', contact_ids=[c1['id']])
        r_to = self.post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', timeout_payload)
        _assert(r_to.status_code == 202 and r_to.json()['status'] == 'needs_reconcile', '503 triggers needs_reconcile', checks)

        self.mock.app_modes[app_id] = 'create_drop'
        drop_req = str(uuid.uuid4())
        drop_payload = dict(request_id=drop_req, chat_name='断连待核对群', contact_ids=[c1['id']])
        r_drop = self.post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', drop_payload)
        _assert(r_drop.status_code == 202 and r_drop.json()['status'] == 'needs_reconcile', 'dropped connection triggers needs_reconcile', checks)

        calls_before_restart = self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id)
        with TestClient(self._build_app()) as restarted:
            re_check = restarted.get(f'/api/admin/users/{user_id}/chat-creations/{drop_req}', auth=self.auth)
            _assert(re_check.status_code == 200 and re_check.json()['status'] == 'needs_reconcile', 'needs_reconcile survives restart', checks)
            re_post = restarted.post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', json=drop_payload, auth=self.auth)
            _assert(re_post.status_code == 202 and re_post.json()['status'] == 'needs_reconcile', 'retry of needs_reconcile does not auto-recreate', checks)
        _assert(self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id) == calls_before_restart, 'zero extra Feishu calls on restart retry', checks)

        # Reconcile rejects bot_not_in_chat and accepts bot-visible chat
        self.mock.app_modes[app_id] = 'success'
        bad_chat = 'oc_verify_accept_no_bot'
        ok_chat = 'oc_verify_accept_reconciled'
        self.mock.chats[app_id][bad_chat] = dict(chat_id=bad_chat, name='未入群', bot_in_chat=False, members=set(), chat_status='normal')
        self.mock.chats[app_id][ok_chat] = dict(chat_id=ok_chat, name='断连待核对群', bot_in_chat=True, members=set(), chat_status='normal')

        bad_rec = self.post(f'/api/admin/users/{user_id}/chat-creations/{drop_req}/reconcile', dict(chat_id=bad_chat, reason='测试未入群'))
        _assert(bad_rec.status_code == 409 and bad_rec.json()['error'] == 'bot_not_in_chat', 'reconcile rejects bot_not_in_chat', checks)

        ok_rec = self.post(f'/api/admin/users/{user_id}/chat-creations/{drop_req}/reconcile', dict(chat_id=ok_chat, reason='已在可见群核对确认'))
        _assert(ok_rec.status_code == 200 and ok_rec.json()['status'] == 'reconciled' and ok_rec.json()['chat_id'] == ok_chat, 'reconcile succeeds', checks)

        return dict(assertions_checked=checks[0], chat_id=chat_id, needs_reconcile_kept=timeout_req)

    # ------------------------------------------------------------------
    # Criterion 4: Dual-client concurrent ingestion & forwarding
    # ------------------------------------------------------------------
    def criterion_4_dual_client_concurrent_forwarding(self) -> dict:
        checks = [0]
        user_a, dev_a, tok_a = self.create_user_and_device('并发租户A', 'accept_concurrent_a')
        user_b, dev_b, tok_b = self.create_user_and_device('并发租户B', 'accept_concurrent_b')
        app_a_uuid, app_a_id, _ = self.create_app(user_a, 'cli_verify_accept_dual_a', '并发应用A')
        app_b_uuid, app_b_id, _ = self.create_app(user_b, 'cli_verify_accept_dual_b', '并发应用B')

        chat_a = 'oc_verify_accept_dual_a'
        chat_b = 'oc_verify_accept_dual_b'
        self.mock.chats[app_a_id] = {chat_a: dict(chat_id=chat_a, name='并发群A', bot_in_chat=True, members=set(), chat_status='normal')}
        self.mock.chats[app_b_id] = {chat_b: dict(chat_id=chat_b, name='并发群B', bot_in_chat=True, members=set(), chat_status='normal')}

        # Shared wxid mapped differently per tenant + external contact for A
        ca_int = self.post(f'/api/admin/users/{user_a}/contacts', dict(request_id=str(uuid.uuid4()), confirmed_name='甲·赵六', member_type='internal')).json()
        self.post(f'/api/admin/users/{user_a}/contacts/{ca_int["id"]}/wechat', dict(request_id=str(uuid.uuid4()), wechat_sender_id='wxid_accept_shared', source_account='accept_concurrent_a'))
        ca_ext = self.post(f'/api/admin/users/{user_a}/contacts', dict(request_id=str(uuid.uuid4()), confirmed_name='甲·客户', member_type='external')).json()
        self.post(f'/api/admin/users/{user_a}/contacts/{ca_ext["id"]}/wechat', dict(request_id=str(uuid.uuid4()), wechat_sender_id='wxid_accept_ext', source_account='accept_concurrent_a'))

        cb_int = self.post(f'/api/admin/users/{user_b}/contacts', dict(request_id=str(uuid.uuid4()), confirmed_name='乙·钱七', member_type='internal')).json()
        self.post(f'/api/admin/users/{user_b}/contacts/{cb_int["id"]}/wechat', dict(request_id=str(uuid.uuid4()), wechat_sender_id='wxid_accept_shared', source_account='accept_concurrent_b'))

        bind_a = self.post(f'/api/admin/users/{user_a}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_a, talker='accept-dual-a@chatroom',
            application_id=app_a_uuid, chat_id=chat_a, verify_target=True, enable_delivery=True,
        )).json()['binding']
        bind_b = self.post(f'/api/admin/users/{user_b}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_b, talker='accept-dual-b@chatroom',
            application_id=app_b_uuid, chat_id=chat_b, verify_target=True, enable_delivery=True,
        )).json()['binding']

        before_idx = len(self.mock.sent_messages)

        def push_a():
            r1, _ = self.ingest_text(dev_a, 'accept_concurrent_a', tok_a, bind_a['stream_id'], 1, 1, 'accept-dual-a@chatroom', 'wxid_accept_shared', '昵称X', '双端并发甲1')
            r2, _ = self.ingest_text(dev_a, 'accept_concurrent_a', tok_a, bind_a['stream_id'], 2, 2, 'accept-dual-a@chatroom', 'wxid_accept_ext', '昵称Y', '双端并发甲2')
            return r1.status_code, r2.status_code

        def push_b():
            r1, _ = self.ingest_text(dev_b, 'accept_concurrent_b', tok_b, bind_b['stream_id'], 1, 1, 'accept-dual-b@chatroom', 'wxid_accept_shared', '昵称X', '双端并发乙1')
            return r1.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(push_a)
            fb = pool.submit(push_b)
            _assert(fa.result() == (200, 200), 'concurrent ingestion A succeeded', checks)
            _assert(fb.result() == 200, 'concurrent ingestion B succeeded', checks)

        delivery = Delivery(self.store, self.transport(), clock=self.clock)
        for _ in range(5):
            res = delivery.run_once(limit=20)
            if not res['results']:
                break

        new_msgs = self.mock.sent_messages[before_idx:]
        msgs_a = [m['text'] for m in new_msgs if m['app_id'] == app_a_id and m['receive_id'] == chat_a]
        msgs_b = [m['text'] for m in new_msgs if m['app_id'] == app_b_id and m['receive_id'] == chat_b]
        _assert(msgs_a == ['甲·赵六：双端并发甲1', '甲·客户[外部]：双端并发甲2'], f'Group A messages mismatched: {msgs_a}', checks)
        _assert(msgs_b == ['乙·钱七：双端并发乙1'], f'Group B messages mismatched: {msgs_b}', checks)
        _assert(len(new_msgs) == 3, 'zero cross-talk messages delivered', checks)

        return dict(assertions_checked=checks[0], delivered_a=len(msgs_a), delivered_b=len(msgs_b))

    # ------------------------------------------------------------------
    # Criterion 5: Offline retry & duplicate upload idempotency
    # ------------------------------------------------------------------
    def criterion_5_offline_retry_and_idempotency(self) -> dict:
        checks = [0]
        user_id, dev_id, dev_token = self.create_user_and_device('重传幂等租户', 'accept_acct_retry')
        app_uuid, app_id, _ = self.create_app(user_id, 'cli_verify_accept_retry', '重传幂等应用')

        chat_retry = 'oc_verify_accept_retry'
        chat_unknown = 'oc_verify_accept_unknown'
        self.mock.chats[app_id] = {
            chat_retry: dict(chat_id=chat_retry, name='重试幂等群', bot_in_chat=True, members=set(), chat_status='normal'),
            chat_unknown: dict(chat_id=chat_unknown, name='未知核对群', bot_in_chat=True, members=set(), chat_status='normal'),
        }

        b_retry = self.post(f'/api/admin/users/{user_id}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_id, talker='accept-retry@chatroom',
            application_id=app_uuid, chat_id=chat_retry, verify_target=True, enable_delivery=True,
        )).json()['binding']
        stream_retry = b_retry['stream_id']

        ev1 = str(uuid.uuid4())
        ev2 = str(uuid.uuid4())
        batch_payload = dict(
            protocol=VERSION,
            device_id=dev_id,
            source_account='accept_acct_retry',
            auth_version=1,
            events=[
                dict(
                    sequence=1, event_id=ev1, stream_id=stream_retry,
                    message=dict(talker='accept-retry@chatroom', local_id=1, create_time=1750000101,
                                 sender_wxid='wxid_accept_r1', sender='重试甲', local_type=1, kind_name='text', text='离线重试消息1'),
                ),
                dict(
                    sequence=2, event_id=ev2, stream_id=stream_retry,
                    message=dict(talker='accept-retry@chatroom', local_id=2, create_time=1750000102,
                                 sender_wxid='wxid_accept_r1', sender='重试甲', local_type=1, kind_name='text', text='离线重试消息2'),
                ),
            ],
        )
        self.tracked_chat_bodies.extend(['离线重试消息1', '离线重试消息2'])

        r_first = self.client.post('/api/v1/events', json=batch_payload, headers={'Authorization': f'Bearer {dev_token}'})
        _assert(r_first.status_code == 200 and len(r_first.json()['receipts']) == 2, 'initial batch ingest succeeded', checks)

        # Replay exact batch -> idempotent 200 receipts, zero duplicate rows
        r_dup = self.client.post('/api/v1/events', json=batch_payload, headers={'Authorization': f'Bearer {dev_token}'})
        _assert(r_dup.status_code == 200 and r_dup.json()['receipts'] == r_first.json()['receipts'], 'duplicate batch upload idempotent', checks)

        # Mutated payload for existing event_id -> 409 identity_conflict
        mutated = json.loads(json.dumps(batch_payload))
        mutated['events'][0]['message']['text'] = '篡改正文'
        r_mut = self.client.post('/api/v1/events', json=mutated, headers={'Authorization': f'Bearer {dev_token}'})
        _assert(r_mut.status_code == 409 and r_mut.json()['error'] == 'identity_conflict', 'mutated event_id rejected 409', checks)

        # Stale sequence -> 409 source_order_conflict
        r_stale, _ = self.ingest_text(
            dev_id, 'accept_acct_retry', dev_token, stream_retry, 2, 3,
            'accept-retry@chatroom', 'wxid_accept_r1', '重试甲', '旧序号消息',
        )
        _assert(r_stale.status_code == 409 and r_stale.json()['error'] == 'source_order_conflict', 'stale sequence rejected 409', checks)

        # Simulate rate limit (429) -> retry state, zero sent
        self.mock.chat_modes[chat_retry] = 'rate'
        delivery = Delivery(self.store, self.transport(), clock=self.clock)
        res_rate = delivery.run_once(limit=10)
        _assert(res_rate['results'][0]['outcome'] == 'rate_limited', '429 rate_limited sets retry state', checks)
        sent_before_restore = len([m for m in self.mock.sent_messages if m['receive_id'] == chat_retry])
        _assert(sent_before_restore == 0, 'zero messages sent while rate limited', checks)

        # Restore Feishu, advance clock past backoff, deliver both once
        self.mock.chat_modes[chat_retry] = 'success'
        self.clock.advance(20)
        delivery.run_once(limit=10)
        delivery.run_once(limit=10)
        delivered = [m for m in self.mock.sent_messages if m['receive_id'] == chat_retry]
        _assert([m['text'] for m in delivered] == ['重试甲：离线重试消息1', '重试甲：离线重试消息2'], 'retry delivered cleanly in order', checks)

        # Duplicate batch upload AFTER delivery + rerun Delivery -> zero duplicate Feishu deliveries
        r_post_dup = self.client.post('/api/v1/events', json=batch_payload, headers={'Authorization': f'Bearer {dev_token}'})
        _assert(r_post_dup.status_code == 200, 'post-delivery batch replay still 200', checks)
        delivery.run_once(limit=10)
        delivered_after = [m for m in self.mock.sent_messages if m['receive_id'] == chat_retry]
        _assert(len(delivered_after) == 2, 'zero duplicate Feishu deliveries after batch replay', checks)

        # Unknown receipt expiry -> binding pauses with unknown_expired (needs_reconcile)
        b_unk = self.post(f'/api/admin/users/{user_id}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_id, talker='accept-unknown@chatroom',
            application_id=app_uuid, chat_id=chat_unknown, verify_target=True, enable_delivery=True,
        )).json()['binding']
        self.ingest_text(
            dev_id, 'accept_acct_retry', dev_token, b_unk['stream_id'], 1, 1,
            'accept-unknown@chatroom', 'wxid_accept_u1', '未知测试', '触发未知状态消息',
        )
        fault_transport = _FaultInjectingTransport(self.transport())
        fault_transport.fail_send_with = DeliveryError('send_response_unknown', 'unknown')
        fault_delivery = Delivery(self.store, fault_transport, clock=self.clock)
        out_unk = fault_delivery.run_once(limit=10)
        _assert(out_unk['results'][0]['outcome'] == 'send_response_unknown', 'unknown outcome recorded', checks)

        # Advance past SAFE_RETRY_SECONDS so retry window expires without blind resending
        self.clock.advance(SAFE_RETRY_SECONDS + 30)
        fault_transport.fail_send_with = None
        before_exp_sends = len([m for m in self.mock.sent_messages if m['receive_id'] == chat_unknown])
        fault_delivery.run_once(limit=10)
        after_exp_sends = len([m for m in self.mock.sent_messages if m['receive_id'] == chat_unknown])
        _assert(after_exp_sends == before_exp_sends == 0, 'expired unknown window never blind-resends', checks)

        st_unk = fault_delivery.status(b_unk['id'])
        _assert(not st_unk['delivery_enabled'] and st_unk['pause_reason'] == 'unknown_expired', 'binding paused with unknown_expired', checks)
        _assert(st_unk['parts'][0]['state'] == 'unknown' and st_unk['parts'][0]['failure_code'] == 'unknown_expired', 'part marked unknown_expired', checks)
        r_resume = self.post(f'/api/admin/users/{user_id}/bindings/{b_unk["id"]}/delivery', dict(enabled=True, reason='尝试强行恢复'))
        _assert(r_resume.status_code == 409 and r_resume.json()['error'] == 'reconciliation_required', 'unknown_expired blocks resume until reconciled', checks)

        # Slice 2 real Collector -> Loopback TLS Uploader -> Delivery E2E rich-media & reply pipeline
        tls_url, ca_file = self._start_tls_server()
        chat_media = 'oc_verify_accept_media'
        self.mock.chats[app_id][chat_media] = dict(
            chat_id=chat_media, name='媒体与引用验收群', bot_in_chat=True, members=set(), chat_status='normal',
        )
        c_alice = self.post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='林小满', member_type='internal',
        )).json()
        self.post(f'/api/admin/users/{user_id}/contacts/{c_alice["id"]}/wechat', dict(
            request_id=str(uuid.uuid4()), wechat_sender_id='wxid_accept_alice', source_account='accept_acct_media',
        ))
        c_bob = self.post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='陈外协', member_type='external',
        )).json()
        self.post(f'/api/admin/users/{user_id}/contacts/{c_bob["id"]}/wechat', dict(
            request_id=str(uuid.uuid4()), wechat_sender_id='wxid_accept_bob', source_account='accept_acct_media',
        ))

        media_work = self.root / 'accept-media-client'
        media_work.mkdir(parents=True, exist_ok=True)
        src_json = media_work / 'source.json'
        res_json = media_work / 'resources.json'
        src_json.write_text('[]', encoding='utf-8')
        res_json.write_text('{}', encoding='utf-8')
        reader_path = media_work / 'synthetic-reader'
        reader_body = (
            SYNTHETIC_READER
            .replace('__SOURCE_FILE__', repr(str(src_json)))
            .replace('__RES_FILE__', repr(str(res_json)))
        )
        reader_path.write_text(f'#!{sys.executable}\n' + reader_body, encoding='utf-8')
        reader_path.chmod(0o700)

        collector = Collector(media_work / 'state')
        collector.initialize(str(reader_path), 'accept_acct_media')
        media_talker = 'accept-media@chatroom'
        media_stream = collector.enable(media_talker)
        media_dev_id = collector.status()['device_id']
        media_tok = 'dev-tok-media-' + uuid.uuid4().hex + '-' + uuid.uuid4().hex
        self.tracked_secrets.append(media_tok)
        media_code = self.post(f'/api/admin/users/{user_id}/codes', dict(request_id=str(uuid.uuid4()))).json()['code']
        r_media_enroll = self.post('/api/v1/enrollments', dict(
            code=media_code, device_id=media_dev_id, source_account='accept_acct_media',
            token=media_tok, client_version='0.4.0-accept.2', platform='darwin',
        ), auth=False)
        _assert(r_media_enroll.status_code == 200, 'media client enrolled cleanly', checks)

        b_media = self.post(f'/api/admin/users/{user_id}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=media_dev_id, talker=media_talker,
            application_id=app_uuid, chat_id=chat_media, stream_id=media_stream['id'],
            verify_target=True, enable_delivery=True,
        )).json()['binding']

        creds_file = media_work / 'creds.json'
        creds_fd = os.open(creds_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(creds_fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps(dict(
                protocol=VERSION, device_id=media_dev_id, source_account='accept_acct_media',
                auth_version=1, token=media_tok,
            )))
        uploader = Uploader(collector, clock=self.clock)
        uploader.connect(creds_file, tls_url, ca_file)

        orig_bytes = b'\x89PNG\r\n\x1a\n' + b'ACCEPT-ORIG-IMAGE-' * 10
        big_thumb_bytes = b'\xff\xd8\xff' + b'ACCEPT-BIG-THUMB-' * 40
        pdf_bytes = b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n' + b'ACCEPT-PDF-' * 20
        media_assets = media_work / 'assets'
        media_assets.mkdir()
        (media_assets / 'orig.png').write_bytes(orig_bytes)
        (media_assets / 'big_thumb.jpg').write_bytes(big_thumb_bytes)
        (media_assets / 'report.pdf').write_bytes(pdf_bytes)

        article_url = 'https://mp.weixin.qq.com/s?__biz=MzA1&mid=2650&idx=1&sn=accept123'
        media_rows = [
            dict(talker=media_talker, local_id=1, server_id='9501', sender_wxid='wxid_accept_alice', sender='Alice',
                 create_time=1001, local_type=3, kind_name='image', text='[图片]'),
            dict(talker=media_talker, local_id=2, server_id='9502', sender_wxid='wxid_accept_alice', sender='Alice',
                 create_time=1002, local_type=49, kind_name='file', filename='2026验收报告.pdf',
                 text=f'<appmsg><type>6</type><title>2026验收报告.pdf</title><appattach><totallen>{len(pdf_bytes)}</totallen></appattach><md5>{hashlib.md5(pdf_bytes).hexdigest()}</md5></appmsg>'),
            dict(talker=media_talker, local_id=3, server_id='9503', sender_wxid='wxid_accept_alice', sender='Alice',
                 create_time=1003, local_type=49, kind_name='text',
                 text=f'<msg><appmsg><type>5</type><title>端云验收周报</title><des>富媒体与可靠投递</des><url>{article_url.replace("&", "&amp;")}</url></appmsg></msg>'),
            dict(talker=media_talker, local_id=4, server_id='9504', sender_wxid='wxid_accept_bob', sender='Bob',
                 create_time=1004, local_type=1, kind_name='text', text='请核对验收原话'),
            dict(talker=media_talker, local_id=5, server_id='9505', sender_wxid='wxid_accept_alice', sender='Alice',
                 create_time=1005, local_type=49, kind_name='text',
                 text='<msg><appmsg><type>57</type><title>收到，按原话推进</title><refermsg><svrid>9504</svrid><chatusr>wxid_accept_bob</chatusr><displayname>Bob</displayname><content>请核对验收原话</content></refermsg></appmsg></msg>'),
            dict(talker=media_talker, local_id=6, server_id='9506', sender_wxid='wxid_accept_alice', sender='Alice',
                 create_time=1006, local_type=49, kind_name='text',
                 text='<msg><appmsg><type>57</type><title>补充会前结论</title><refermsg><svrid>8888</svrid><chatusr>wxid_accept_bob</chatusr><displayname>Bob旧昵称</displayname><content>启用群同步前的会前结论</content></refermsg></appmsg></msg>'),
        ]
        self.tracked_chat_bodies.extend([
            '请核对验收原话',
            '收到，按原话推进',
            '补充会前结论',
            '启用群同步前的会前结论',
            '端云验收周报',
            '富媒体与可靠投递',
            '2026验收报告.pdf',
        ])
        src_json.write_text(json.dumps(media_rows, ensure_ascii=False), encoding='utf-8')
        res_json.write_text(json.dumps({
            '1': [
                {'local_paths': [str(media_assets / 'big_thumb.jpg')], 'thumbnail_only': True},
                {'local_paths': [str(media_assets / 'orig.png')], 'thumbnail_only': False},
            ],
            '2': [{'local_paths': [str(media_assets / 'report.pdf')]}],
        }), encoding='utf-8')

        collected = collector.collect()
        _assert(collected['pending_count'] == 6 and collected['pending_media_count'] == 2, 'collected 6 events and 2 staged media items', checks)

        # Simulate offline mid-upload drop on first PUT /media/ -> strict ack invariant holds
        real_build_opener = urllib.request.build_opener
        put_attempts = []

        class _MidUploadDropOpener:
            def __init__(self, inner):
                self._inner = inner

            def open(self, req, timeout=15):
                if req.get_method() == 'PUT' and '/media/' in req.full_url:
                    put_attempts.append(req.full_url)
                    if len(put_attempts) == 1:
                        raise urllib.error.URLError('simulated mid-upload offline drop')
                return self._inner.open(req, timeout=timeout)

        with patch('client.upload.urllib.request.build_opener', side_effect=lambda *a: _MidUploadDropOpener(real_build_opener(*a))):
            first_up = uploader.upload()
        _assert(len(put_attempts) == 1, 'mid-upload failure triggered on first PUT', checks)
        _assert(first_up['errors'] == [dict(stream_id=media_stream['id'], code='cloud_retryable')], 'mid-upload drop surfaces cloud_retryable', checks)
        pending_media_ev = collector.pending()['events']
        _assert([e['message']['local_id'] for e in pending_media_ev] == [1, 2], 'media events stay un-acked while binary upload incomplete', checks)
        img_ev_id = pending_media_ev[0]['event_id']

        msg_waiting = self.client.get(
            f'/api/v1/messages/{img_ev_id}',
            headers={'Authorization': f'Bearer {media_tok}'},
        )
        _assert(msg_waiting.status_code == 200 and msg_waiting.json()['receive_state'] == 'awaiting_media', 'cloud reports awaiting_media before PUT completes', checks)
        _assert(msg_waiting.json()['delivery_state'] == 'awaiting_media', 'delivery job stays awaiting_media', checks)

        # Delivery must NOT send later messages out of order while head-of-line awaits media
        Delivery(self.store, self.transport(), clock=self.clock).run_once(limit=10)
        _assert(not [m for m in self.mock.sent_messages if m['receive_id'] == chat_media], 'zero out-of-order deliveries during awaiting_media', checks)

        ov_mid = self.get(f'/admin/api/overview?user_id={user_id}', forbid_chat_bodies=True).json()
        _assert(ov_mid['media']['awaiting_upload'] >= 2 and ov_mid['delivery']['jobs']['awaiting_media'] >= 2, 'overview tracks awaiting_upload & awaiting_media', checks)

        # Retry upload unpatched -> completes cleanly and unlocks ordered delivery
        second_up = uploader.upload()
        _assert(second_up['errors'] == [] and second_up['pending_count'] == 0 and second_up['acknowledged_count'] == 2, 'offline retry completes media uploads cleanly', checks)

        media_delivery = Delivery(self.store, self.transport(), clock=self.clock)
        for _ in range(25):
            if not media_delivery.run_once(limit=20)['results']:
                break

        media_sent = [m for m in self.mock.sent_messages if m['receive_id'] == chat_media]
        _assert(len(media_sent) == 8, f'expected 8 Feishu messages for rich media & replies, got {len(media_sent)}', checks)
        _assert(media_sent[0]['text'] == '林小满：[图片]', 'image header delivered', checks)
        _assert(
            media_sent[1]['msg_type'] == 'image'
            and self.mock.uploaded_images[media_sent[1]['image_key']]['sha256'] == hashlib.sha256(orig_bytes).hexdigest(),
            'original-first image SHA-256 preferred over larger thumbnail',
            checks,
        )
        _assert(media_sent[2]['text'] == '林小满：[文件] 2026验收报告.pdf', 'file header delivered', checks)
        up_file = self.mock.uploaded_files[media_sent[3]['file_key']]
        _assert(
            media_sent[3]['msg_type'] == 'file'
            and up_file['file_type'] == 'pdf'
            and up_file['file_name'] == '2026验收报告.pdf'
            and up_file['sha256'] == hashlib.sha256(pdf_bytes).hexdigest(),
            'file attachment uploaded with exact metadata and SHA-256',
            checks,
        )
        _assert(
            media_sent[4]['msg_type'] == 'post'
            and media_sent[4]['parsed_content']['zh_cn']['content'][0][1]['href'] == article_url,
            'link share formatted as Feishu post with exact URL',
            checks,
        )
        parent_mid = media_sent[5]['message_id']
        _assert(media_sent[5]['text'] == '陈外协[外部]：请核对验收原话', 'parent message attributed cleanly', checks)
        _assert(
            media_sent[6]['parent_message_id'] == parent_mid and media_sent[6]['text'] == '林小满：收到，按原话推进',
            'native Feishu reply threaded onto parent message_id',
            checks,
        )
        _assert(
            media_sent[7]['parent_message_id'] == ''
            and media_sent[7]['text'] == '林小满：> 引用 陈外协[外部]：启用群同步前的会前结论\n补充会前结论',
            'missing parent falls back to formatted quote block',
            checks,
        )

        # Re-uploading and re-running Delivery produce zero duplicates
        _assert(uploader.upload()['acknowledged_count'] == 0, 'post-ack media upload retry is zero-op', checks)
        _assert(media_delivery.run_once(limit=10)['results'] == [], 'post-delivery run_once is zero-op', checks)
        _assert(len([m for m in self.mock.sent_messages if m['receive_id'] == chat_media]) == 8, 'zero duplicate rich-media deliveries after retries', checks)

        return dict(assertions_checked=checks[0], media_messages_delivered=len(media_sent), binding_id=b_media['id'])

    # ------------------------------------------------------------------
    # Criterion 6: Sanitized diagnostics overview & secret redaction
    # ------------------------------------------------------------------
    def criterion_6_sanitized_diagnostics_and_overview(self) -> dict:
        checks = [0]

        # Snapshot DB cursor/row state to prove overview & diagnostics are strictly read-only
        with self.store.connection() as db:
            before_counts = dict(
                messages=db.execute('SELECT COUNT(*) AS c FROM w2f_messages').fetchone()['c'],
                jobs=db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_jobs').fetchone()['c'],
                parts=db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_parts').fetchone()['c'],
                audit=db.execute('SELECT COUNT(*) AS c FROM w2f_admin_audit').fetchone()['c'],
                cursors=[
                    (str(r['id']), r['last_sequence'], r['last_local_id'])
                    for r in db.execute('SELECT id, last_sequence, last_local_id FROM w2f_bindings ORDER BY id').fetchall()
                ],
            )

        # Create one more user with an offline device (no heartbeat/messages) + disabled device + queued & failed delivery
        u_obs, dev_off, tok_off = self.create_user_and_device('诊断观测租户', 'accept_acct_diag')
        app_obs_uuid, app_obs_id, _ = self.create_app(u_obs, 'cli_verify_accept_diag', '诊断观测应用')
        chat_fail = 'oc_verify_accept_diag_fail'
        chat_q = 'oc_verify_accept_diag_queued'
        self.mock.chats[app_obs_id] = {
            chat_fail: dict(chat_id=chat_fail, name='投递失败群', bot_in_chat=True, members=set(), chat_status='normal'),
            chat_q: dict(chat_id=chat_q, name='排队等待群', bot_in_chat=True, members=set(), chat_status='normal'),
        }
        self.mock.chat_modes[chat_fail] = 'reject'

        b_fail = self.post(f'/api/admin/users/{u_obs}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_off, talker='accept-fail@chatroom',
            application_id=app_obs_uuid, chat_id=chat_fail, verify_target=True, enable_delivery=True,
        )).json()['binding']
        b_queued = self.post(f'/api/admin/users/{u_obs}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_off, talker='accept-queued@chatroom',
            application_id=app_obs_uuid, chat_id=chat_q, verify_target=True, enable_delivery=False,
        )).json()['binding']

        # Ingest 1 message to b_fail and trigger definite rejection ('failed'), plus 1 message to b_queued ('queued')
        self.ingest_text(dev_off, 'accept_acct_diag', tok_off, b_fail['stream_id'], 1, 1, 'accept-fail@chatroom', 'wxid_diag_1', '诊断人', '诊断失败测试消息')
        Delivery(self.store, self.transport(), clock=self.clock).run_once(limit=10)
        self.ingest_text(dev_off, 'accept_acct_diag', tok_off, b_queued['stream_id'], 1, 1, 'accept-queued@chatroom', 'wxid_diag_2', '诊断人2', '诊断排队测试消息')

        # Advance clock beyond offline threshold so existing devices become offline, then register one fresh active device
        self.clock.advance(600)
        u_active, dev_active, tok_active = self.create_user_and_device('在线心跳租户', 'accept_acct_active')
        app_act_uuid, app_act_id, _ = self.create_app(u_active, 'cli_verify_accept_act', '活跃应用')
        chat_act = 'oc_verify_accept_act'
        self.mock.chats[app_act_id] = {chat_act: dict(chat_id=chat_act, name='活跃群', bot_in_chat=True, members=set(), chat_status='normal')}
        b_act = self.post(f'/api/admin/users/{u_active}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_active, talker='accept-act@chatroom',
            application_id=app_act_uuid, chat_id=chat_act, verify_target=True, enable_delivery=False,
        )).json()['binding']
        self.ingest_text(dev_active, 'accept_acct_active', tok_active, b_act['stream_id'], 1, 1, 'accept-act@chatroom', 'wxid_act_1', '在线人', '活跃心跳消息')

        # Snapshot counts AFTER setting up Criterion 6 fixtures, then assert overview/diagnostics don't mutate anything
        with self.store.connection() as db:
            snap_before = dict(
                messages=db.execute('SELECT COUNT(*) AS c FROM w2f_messages').fetchone()['c'],
                jobs=db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_jobs').fetchone()['c'],
                parts=db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_parts').fetchone()['c'],
                media_attachments=db.execute('SELECT COUNT(*) AS c FROM w2f_media_attachments').fetchone()['c'],
                media_jobs=db.execute('SELECT COUNT(*) AS c FROM w2f_media_jobs').fetchone()['c'],
                audit=db.execute('SELECT COUNT(*) AS c FROM w2f_admin_audit').fetchone()['c'],
                cursors=[
                    (str(r['id']), r['last_sequence'], r['last_local_id'])
                    for r in db.execute('SELECT id, last_sequence, last_local_id FROM w2f_bindings ORDER BY id').fetchall()
                ],
            )

        global_ov_resp = self.get('/admin/api/overview', forbid_chat_bodies=True)
        _assert(global_ov_resp.status_code == 200, 'global overview API returns 200', checks)
        ov = global_ov_resp.json()
        _assert(bool(ov.get('observed_at')), 'overview includes observed_at', checks)
        _assert(ov['users']['total'] >= 7 and ov['users']['total'] == ov['users']['enabled'] + ov['users']['disabled'], 'users count consistent', checks)
        _assert(ov['devices']['enrolled'] == ov['devices']['active'] + ov['devices']['offline'] + ov['devices']['disabled'], 'device state counts partition enrolled', checks)
        _assert(ov['devices']['active'] >= 1 and ov['devices']['offline'] >= 1, 'both active and offline devices observed', checks)
        _assert(ov['delivery']['queued'] >= 2, 'queued delivery parts/jobs reflected', checks)
        _assert(ov['delivery']['sent'] >= 6, 'sent delivery parts reflected', checks)
        _assert(ov['delivery']['failed'] >= 1, 'failed delivery parts reflected', checks)
        _assert(ov['delivery']['needs_reconcile'] >= 1, 'needs_reconcile delivery parts reflected', checks)
        _assert(ov['delivery']['chat_creations_needs_reconcile'] >= 1, 'chat_creations needs_reconcile reflected', checks)
        _assert(ov['media']['stored'] >= 2 and ov['media']['stored_bytes'] > 0, 'Slice 2 stored media metrics reflected', checks)
        _assert(ov['storage']['available'] and ov['storage']['writable'] and ov['storage']['total_bytes'] > 0, 'storage summary populated', checks)
        _assert(str(self.root) not in json.dumps(ov), 'host data_dir absolute path never exposed', checks)

        # HTML page CSP & navigation structure checks
        html_resp = self.get('/admin/overview', forbid_chat_bodies=True)
        _assert(html_resp.status_code == 200, '/admin/overview returns 200', checks)
        _assert(
            html_resp.headers.get('content-security-policy') == "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
            'strict CSP header present',
            checks,
        )
        lowered_html = html_resp.text.lower()
        _assert('<script' not in lowered_html, 'zero <script tags in overview HTML', checks)
        _assert(not re.search(r'\son[a-z]+\s*=', lowered_html), 'zero inline on* handlers in overview HTML', checks)
        _assert('javascript:' not in lowered_html, 'zero javascript: URLs in overview HTML', checks)
        _assert('富媒体与附件' in html_resp.text, 'overview HTML displays rich-media metrics row', checks)
        for nav_path in ('/', '/admin/users'):
            nav_page = self.get(nav_path, forbid_chat_bodies=True)
            _assert(nav_page.status_code == 200, f'{nav_path} returns 200', checks)
            for href in ('/admin/overview', '/admin/users', '/admin/apps', '/admin/contacts', '/admin/chats'):
                _assert(f'href="{href}"' in nav_page.text, f'{nav_path} contains navigation link {href}', checks)

        # Poisoned supplemental bundle redaction verification
        poison_secret = 'synthetic-' + uuid.uuid4().hex
        self.tracked_secrets.append(poison_secret)
        poisoned_extra = {
            'app_secret': poison_secret,
            'access_token': 'tok-poison-123456',
            'db_password': 'pw-poison-123456',
            'session_cookie': 'sid=cookie-poison',
            'authorization': 'Bearer poisoned-bearer-token-xyz',
            'message_content': '私密微信聊天内容',
            'raw_text': '私密文本正文',
            'request_body': '私密请求体',
            'diagnostic_note': f'Authorization: Bearer inline-bearer-999999 secret={poison_secret} app=cli_verify_accept_diag',
            'safe_code': 'E_OK',
        }
        bundle = self.diagnostics.export_sanitized_bundle(extra=poisoned_extra)
        bundle_json = json.dumps(bundle, ensure_ascii=False)
        self.assert_no_secrets(bundle_json, forbid_chat_bodies=True, allow_redacted_secret_keys=True)
        sup = bundle['supplemental']
        for key in ('app_secret', 'access_token', 'db_password', 'session_cookie', 'authorization', 'message_content', 'raw_text', 'request_body'):
            _assert(sup[key] == REDACTED, f'redacted key {key}', checks)
        _assert(poison_secret not in bundle_json and 'inline-bearer-999999' not in bundle_json, 'inline secret scrubbed', checks)
        _assert('cli_verify_accept_diag' not in bundle_json, 'raw app_id masked in supplemental note', checks)
        _assert(sup['safe_code'] == 'E_OK', 'non-sensitive value preserved', checks)

        # Verify HTTP /admin/api/diagnostics endpoint matches bundle hygiene
        diag_http = self.get('/admin/api/diagnostics', forbid_chat_bodies=True)
        _assert(diag_http.status_code == 200 and diag_http.json()['bundle_version'] == 'w2f-diagnostics-v1', 'diagnostics HTTP endpoint returns bundle', checks)
        _assert(diag_http.json()['overview']['media']['stored'] >= 2, 'diagnostics bundle includes Slice 2 media metrics', checks)

        # Mac resident doctor --json and install_mac_client.sh --dry-run (strictly in isolated temp dir)
        mac_base = self.root / 'mac-accept'
        mac_base.mkdir(parents=True, exist_ok=True)
        mac_state = mac_base / 'state'
        mac_service = mac_base / 'state-service'
        mac_plist = mac_base / 'LaunchAgents'
        mac_src = mac_base / 'source.json'
        mac_res = mac_base / 'resources.json'
        mac_src.write_text('[]', encoding='utf-8')
        mac_res.write_text('{}', encoding='utf-8')
        mac_reader = mac_base / 'synthetic-reader'
        mac_reader.write_text(
            f'#!{sys.executable}\n'
            + SYNTHETIC_READER.replace('__SOURCE_FILE__', repr(str(mac_src))).replace('__RES_FILE__', repr(str(mac_res))),
            encoding='utf-8',
        )
        mac_reader.chmod(0o700)
        Collector(mac_state).initialize(str(mac_reader), 'accept_mac_acct')
        mac_ca = mac_state / 'cloud-ca-accept.pem'
        mac_ca.write_text('-----BEGIN CERTIFICATE-----\nACCEPT-CA\n-----END CERTIFICATE-----\n', encoding='utf-8')
        mac_canary_tok = 'tok-mac-accept-' + uuid.uuid4().hex + '-' + uuid.uuid4().hex
        self.tracked_secrets.append(mac_canary_tok)
        mac_cloud_fd = os.open(mac_state / 'cloud.json', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(mac_cloud_fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps({
                'url': 'https://cloud.example:8443',
                'ca': mac_ca.name,
                'credentials': {
                    'protocol': VERSION,
                    'device_id': 'accept-mac-dev',
                    'source_account': 'accept_mac_acct',
                    'auth_version': 1,
                    'token': mac_canary_tok,
                },
            }))
        install_service(
            mac_state,
            profile='accept-mac',
            service_dir=mac_service,
            plist_dir=mac_plist,
            python_executable=sys.executable,
            working_dir=ROOT,
        )
        doc_proc = subprocess.run(
            [
                sys.executable, '-m', 'client',
                '--state-dir', str(mac_state),
                'mac', 'doctor',
                '--profile', 'accept-mac',
                '--service-dir', str(mac_service),
                '--plist-dir', str(mac_plist),
                '--reader', str(mac_reader),
                '--live-reader-probe',
                '--json',
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=30,
        )
        _assert(doc_proc.returncode == 0, f'mac doctor --json failed: {doc_proc.stdout} {doc_proc.stderr}', checks)
        self.assert_no_secrets(doc_proc.stdout, forbid_chat_bodies=True)
        doc_report = json.loads(doc_proc.stdout)
        _assert(doc_report['ok'] is True, 'mac doctor --json ok is True', checks)
        for key in ('python', 'platform', 'reader', 'state_dir', 'database', 'enrollment', 'launch_agent', 'instance_lock', 'cloud_https'):
            _assert(key in doc_report['checks'], f'mac doctor includes check {key}', checks)
        _assert(doc_report['checks']['reader']['probe_ok'] is True, 'mac doctor live reader probe passed', checks)
        _assert(doc_report['checks']['launch_agent']['plist_installed'] is True, 'mac doctor sees isolated plist', checks)

        installer_sh = ROOT / 'scripts' / 'install_mac_client.sh'
        sh_syntax = subprocess.run(['/bin/bash', '-n', str(installer_sh)], capture_output=True, text=True, timeout=15)
        _assert(sh_syntax.returncode == 0, f'install_mac_client.sh bash -n failed: {sh_syntax.stderr}', checks)
        dry_base = mac_base / 'dry-run'
        dry_state = dry_base / 'state'
        dry_venv = dry_base / 'venv'
        dry_plist = dry_base / 'LaunchAgents'
        sh_dry = subprocess.run(
            [
                '/bin/bash', str(installer_sh),
                '--dry-run',
                '--profile', 'accept-dry',
                '--state-dir', str(dry_state),
                '--venv-dir', str(dry_venv),
                '--plist-dir', str(dry_plist),
                '--python', sys.executable,
                '--reader', str(mac_reader),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=30,
        )
        _assert(sh_dry.returncode == 0, f'install_mac_client.sh --dry-run failed: {sh_dry.stdout} {sh_dry.stderr}', checks)
        _assert('com.w2f.client.accept-dry' in sh_dry.stdout and '[dry-run]' in sh_dry.stdout, 'install_mac_client.sh --dry-run emitted planned LaunchAgent', checks)
        _assert(not dry_state.exists() and not dry_venv.exists() and not dry_plist.exists(), 'install_mac_client.sh --dry-run wrote zero files', checks)
        self.assert_no_secrets(sh_dry.stdout, forbid_chat_bodies=True)

        # Confirm strictly read-only DB invariant
        with self.store.connection() as db:
            snap_after = dict(
                messages=db.execute('SELECT COUNT(*) AS c FROM w2f_messages').fetchone()['c'],
                jobs=db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_jobs').fetchone()['c'],
                parts=db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_parts').fetchone()['c'],
                media_attachments=db.execute('SELECT COUNT(*) AS c FROM w2f_media_attachments').fetchone()['c'],
                media_jobs=db.execute('SELECT COUNT(*) AS c FROM w2f_media_jobs').fetchone()['c'],
                audit=db.execute('SELECT COUNT(*) AS c FROM w2f_admin_audit').fetchone()['c'],
                cursors=[
                    (str(r['id']), r['last_sequence'], r['last_local_id'])
                    for r in db.execute('SELECT id, last_sequence, last_local_id FROM w2f_bindings ORDER BY id').fetchall()
                ],
            )
        _assert(snap_after == snap_before, 'overview and diagnostics made zero DB mutations or cursor advances', checks)
        _assert(before_counts['messages'] < snap_after['messages'], 'sanity check snapshot active', checks)

        # Confirm zero secrets in captured logs
        logs_joined = '\n'.join(self._log_handler.records)
        self.assert_no_secrets(logs_joined)

        return dict(
            assertions_checked=checks[0],
            global_users=ov['users']['total'],
            global_devices=ov['devices']['enrolled'],
            global_sent=ov['delivery']['sent'],
            global_media_stored=ov['media']['stored'],
            global_needs_reconcile=ov['delivery']['needs_reconcile'],
        )


def run_acceptance_suite() -> dict:
    """Execute all 6 core v0.4.0 acceptance criteria and return a sanitized report dict."""
    started_at = datetime.now(timezone.utc).isoformat()
    criteria_defs = [
        (1, 'multi_tenant_isolation_and_zero_secret_leakage', 'Multi-tenant isolation & zero app_secret leakage across APIs, diagnostics, and logs'),
        (2, 'contacts_tagging_directory_fallback_and_external_block', 'Contact internal/external tagging, owned-app Feishu directory lookup & manual open_id fallback, and hard external group block'),
        (3, 'idempotent_group_creation_and_batch_colleague_pull', 'Idempotent group creation & batch colleague pull (success, duplicate request_id, 409 conflict, timeout -> needs_reconcile)'),
        (4, 'dual_client_concurrent_ingestion_and_forwarding', 'Dual-client concurrent ingestion & forwarding with zero cross-talk and confirmed-name attribution'),
        (5, 'offline_retry_and_duplicate_upload_idempotency', 'Offline retry / duplicate upload idempotency (zero duplicate Feishu deliveries)'),
        (6, 'sanitized_diagnostics_overview_and_secret_redaction', 'Sanitized diagnostics overview accuracy & recursive secret-redaction check'),
    ]
    results = []
    with AcceptanceHarness() as harness:
        method_map = {
            1: harness.criterion_1_isolation_and_secret_redaction,
            2: harness.criterion_2_contacts_directory_and_external_block,
            3: harness.criterion_3_idempotent_chat_create_and_pull,
            4: harness.criterion_4_dual_client_concurrent_forwarding,
            5: harness.criterion_5_offline_retry_and_idempotency,
            6: harness.criterion_6_sanitized_diagnostics_and_overview,
        }
        for cid, key, title in criteria_defs:
            t0 = time.perf_counter()
            try:
                details = method_map[cid]()
                status = 'PASS'
                error_msg = None
            except Exception as exc:
                details = {}
                status = 'FAIL'
                error_msg = f'{type(exc).__name__}: {exc}'
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            results.append(dict(
                id=cid,
                key=key,
                title=title,
                status=status,
                duration_ms=elapsed_ms,
                details=details,
                error=error_msg,
            ))

        logs_joined = '\n'.join(harness._log_handler.records)
        harness.assert_no_secrets(logs_joined)
        tracked_secrets = list(harness.tracked_secrets)
        tracked_bodies = list(harness.tracked_chat_bodies)

    passed = sum(1 for r in results if r['status'] == 'PASS')
    failed = len(results) - passed
    report = dict(
        suite='w2f-v040-acceptance',
        started_at=started_at,
        finished_at=datetime.now(timezone.utc).isoformat(),
        overall='PASS' if failed == 0 else 'FAIL',
        total=len(results),
        passed=passed,
        failed=failed,
        criteria=results,
    )
    report_json = json.dumps(report, ensure_ascii=False)
    for sec in tracked_secrets:
        if sec in report_json:
            raise AssertionError('Tracked secret found in acceptance report')
    for body in tracked_bodies:
        if body and body in report_json:
            raise AssertionError('Private chat body found in acceptance report')
    return report


def render_markdown_report(report: dict) -> str:
    """Format an acceptance report dict into a crisp Markdown summary."""
    lines = [
        f'# w2f-cli v0.4.0 Acceptance Gate Report ({report["overall"]})',
        '',
        f'- **Started**: `{report["started_at"]}`',
        f'- **Finished**: `{report["finished_at"]}`',
        f'- **Result**: **{report["passed"]}/{report["total"]} PASS** (`{report["failed"]}` failed)',
        '',
        '| # | Criterion | Status | Duration (ms) | Assertions | Notes |',
        '| --- | --- | --- | ---: | ---: | --- |',
    ]
    for item in report['criteria']:
        assertions = item.get('details', {}).get('assertions_checked', 0)
        note = item.get('error') or 'All assertions passed'
        lines.append(
            f'| {item["id"]} | {item["title"]} | **{item["status"]}** | {item["duration_ms"]} | {assertions} | {note} |'
        )
    lines.append('')
    return '\n'.join(lines)


def _resolve_output_paths(output_arg: str) -> tuple[Path, Path]:
    p = Path(output_arg)
    if p.suffix.lower() == '.json':
        return p, p.with_suffix('.md')
    if p.suffix.lower() == '.md':
        return p.with_suffix('.json'), p
    return p / 'acceptance-report.json', p / 'acceptance-report.md'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', help='Path for JSON+Markdown report output (e.g. report.json or output dir)')
    parser.add_argument('--json-only', action='store_true', help='Print full JSON report to stdout')
    args = parser.parse_args(argv)

    report = run_acceptance_suite()
    md = render_markdown_report(report)

    if args.output:
        json_path, md_path = _resolve_output_paths(args.output)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        md_path.write_text(md, encoding='utf-8')

    if args.json_only:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(md)
        if args.output:
            json_path, md_path = _resolve_output_paths(args.output)
            print(f'Saved JSON report: {json_path.name}')
            print(f'Saved Markdown report: {md_path.name}')

    return 0 if report['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
