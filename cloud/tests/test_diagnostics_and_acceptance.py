"""Unit and integration tests for cloud diagnostics, overview UI, and 6-criteria acceptance gate."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient

from cloud.admin_overview_ui import format_bytes, render_overview_page
from cloud.app import Settings, create_app
from cloud.applications import Applications
from cloud.delivery import Delivery, SAFE_RETRY_SECONDS
from cloud.diagnostics import (
    BUNDLE_VERSION,
    DiagnosticsService,
    REDACTED,
    collect_storage_summary,
    mask_app_id,
    sanitize_diagnostics_value,
)
from cloud.feishu import DeliveryError, Feishu
from cloud.tests._feishu_mock import FeishuMockServer
from cloud.tests._pg_sqlite import SqliteBackedStore
from w2f_protocol.ingest import VERSION

ROOT = Path(__file__).resolve().parents[2]


class _MutableClock:
    def __init__(self, initial: float = 1_750_000_000.0):
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _FaultTransport:
    def __init__(self, inner: Feishu, error: DeliveryError):
        self.inner = inner
        self.error = error

    def token(self, app_id: str, user_id: str) -> str:
        return self.inner.token(app_id, user_id)

    def send(self, payload: dict, token: str) -> str:
        raise self.error


class DiagnosticsHelpersTests(unittest.TestCase):
    def test_mask_app_id(self):
        self.assertIsNone(mask_app_id(None))
        self.assertIsNone(mask_app_id(''))
        self.assertIsNone(mask_app_id('   '))
        self.assertEqual(mask_app_id('cli_abcd'), 'cli_****')
        self.assertEqual(mask_app_id('cli_12345678'), 'cli_12****78')
        masked = mask_app_id('cli_verify_long_app_id_987')
        self.assertEqual(masked, 'cli_ver****987')
        self.assertNotIn('long_app_id', masked)
        other = mask_app_id('customappidvalue')
        self.assertEqual(other, 'cu****ue')

    def test_sanitize_diagnostics_value_redacts_all_classes_and_inline_secrets(self):
        sample_uid = uuid.uuid4()
        dt = datetime(2026, 10, 6, 12, 30, 0, tzinfo=timezone.utc)
        synth_sec = 'synthetic-' + uuid.uuid4().hex
        fernet_like = 'gAAAAA' + ('A' * 32) + '=='
        payload = {
            'app_secret': synth_sec,
            'SecretKey': 'should-hide',
            'access_token': 'tok-123456',
            'db_password': 'pw-123456',
            'session_cookie': 'sid=abc',
            'authorization': 'Bearer xyz-999',
            'message_content': '私密聊天正文1',
            'raw_text': '私密聊天正文2',
            'request_body': '私密聊天正文3',
            'nested_list': [
                {'bearer_token': 'secret-tok', 'safe_count': 42},
                f'Authorization: Bearer inline-tok-abc app_secret={synth_sec} app=cli_verify_nested_app',
                f'cipher={fernet_like} mock=mock-token-cli_verify_123',
            ],
            'id': sample_uid,
            'timestamp': dt,
            'path': Path('/var/lib/w2f/cloud_data_mount'),
            'status': 'healthy',
        }
        cleaned = sanitize_diagnostics_value(payload)
        for key in (
            'app_secret', 'SecretKey', 'access_token', 'db_password',
            'session_cookie', 'authorization', 'message_content', 'raw_text', 'request_body',
        ):
            self.assertEqual(cleaned[key], REDACTED)
        self.assertEqual(cleaned['nested_list'][0]['bearer_token'], REDACTED)
        self.assertEqual(cleaned['nested_list'][0]['safe_count'], 42)
        self.assertEqual(cleaned['id'], str(sample_uid))
        self.assertEqual(cleaned['timestamp'], '2026-10-06T12:30:00+00:00')
        self.assertEqual(cleaned['path'], 'cloud_data_mount')
        self.assertEqual(cleaned['status'], 'healthy')

        dumped = json.dumps(cleaned, ensure_ascii=False)
        for leaked in (synth_sec, 'should-hide', 'tok-123456', 'pw-123456', 'sid=abc',
                       'xyz-999', '私密聊天正文1', '私密聊天正文2', '私密聊天正文3',
                       'inline-tok-abc', 'cli_verify_nested_app', fernet_like, 'mock-token-'):
            self.assertNotIn(leaked, dumped)
        self.assertIn('cli_ver****app', dumped)

    def test_storage_summary_handles_valid_and_missing_paths(self):
        with tempfile.TemporaryDirectory(prefix='w2f-storage-test-') as tmp:
            root = Path(tmp)
            (root / 'sample.bin').write_bytes(b'x' * 2048)
            summary = collect_storage_summary(root, '2026-10-06T00:00:00+00:00')
            self.assertTrue(summary['available'])
            self.assertTrue(summary['writable'])
            self.assertIn(summary['status'], {'healthy', 'low_space'})
            self.assertGreaterEqual(summary['data_dir_bytes'], 2048)
            self.assertEqual(summary['path_label'], root.name)
            self.assertNotIn(str(root), json.dumps(summary))

            missing = collect_storage_summary(root / 'does-not-exist', '2026-10-06T00:00:00+00:00')
            self.assertFalse(missing['available'])
            self.assertFalse(missing['writable'])
            self.assertEqual(missing['status'], 'unavailable')
            self.assertEqual(missing['error'], 'storage_unavailable')

        self.assertEqual(format_bytes(None), '—')
        self.assertEqual(format_bytes(512), '512 B')
        self.assertEqual(format_bytes(2048), '2.0 KiB')


class DiagnosticsAndOverviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='w2f-diag-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / 'cloud-data'
        self.media_dir = self.root / 'cloud-media'
        self.data_dir.mkdir()
        self.media_dir.mkdir()
        self.db_path = self.root / 'cloud.sqlite3'
        self.clock = _MutableClock()
        self.settings = Settings(
            'v040-ci', 'a' * 40, self.data_dir,
            'admin', 'diag-test-admin-password-0001', 'diag-test-db-password-0001',
        )
        self.mock = FeishuMockServer().start()
        self.addCleanup(self.mock.stop)

        self.store = SqliteBackedStore(self.settings, str(self.db_path))
        self.store.migrate()
        self.diagnostics = DiagnosticsService(
            self.store,
            clock=self.clock,
            offline_threshold_seconds=300,
        )

        env_patch = patch.dict(os.environ, {
            'W2F_FEISHU_BASE_URL': self.mock.base_url,
            'W2F_MEDIA_DIR': str(self.media_dir),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)

        store_patch = patch('cloud.app.Store', side_effect=lambda s: SqliteBackedStore(s, str(self.db_path)))
        store_patch.start()
        self.addCleanup(store_patch.stop)

        pg_patch = patch('cloud.app.psycopg.connect')
        pg_patch.start()
        self.addCleanup(pg_patch.stop)

        self.app = self._make_app()
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.auth = (self.settings.admin_user, self.settings.admin_password)
        self.tracked_secrets = [self.settings.admin_password, self.settings.database_password]
        self.tracked_chat_bodies: list[str] = []

    def _make_app(self):
        return create_app(self.settings)

    def _assert_clean(self, payload_text: str, *, forbid_chat_bodies: bool = True):
        for s in self.tracked_secrets:
            self.assertNotIn(s, payload_text)
        for marker in ('secret_cipher', '"app_secret"', 'tenant_access_token', 'mock-token-', 'storage_relpath'):
            self.assertNotIn(marker, payload_text)
        if forbid_chat_bodies:
            for body in self.tracked_chat_bodies:
                if body:
                    self.assertNotIn(body, payload_text)

    def _post(self, path: str, body: dict, *, auth: bool = True):
        resp = self.client.post(path, json=body, auth=self.auth if auth else None)
        self._assert_clean(resp.text, forbid_chat_bodies=False)
        return resp

    def _get(self, path: str, *, auth: bool = True, forbid_chat_bodies: bool = True):
        resp = self.client.get(path, auth=self.auth if auth else None)
        self._assert_clean(resp.text, forbid_chat_bodies=forbid_chat_bodies)
        return resp

    def _create_user_and_device(self, name: str, account: str):
        uid = str(uuid.uuid4())
        r = self._post('/api/admin/users', dict(request_id=uid, display_name=name))
        self.assertEqual(r.status_code, 200, r.text)
        code = self._post(f'/api/admin/users/{uid}/codes', dict(request_id=str(uuid.uuid4()))).json()['code']
        dev_id = str(uuid.uuid4())
        dev_token = 'dev-tok-' + uuid.uuid4().hex + '-' + uuid.uuid4().hex
        self.tracked_secrets.append(dev_token)
        re_resp = self._post('/api/v1/enrollments', dict(
            code=code, device_id=dev_id, source_account=account,
            token=dev_token, client_version='0.4.0-test.2', platform='darwin',
        ), auth=False)
        self.assertEqual(re_resp.status_code, 200, re_resp.text)
        return uid, dev_id, dev_token

    def _create_app(self, user_id: str, app_id: str, display_name: str):
        secret = 'synthetic-' + uuid.uuid4().hex
        self.tracked_secrets.append(secret)
        self.mock.apps[app_id] = secret
        r = self._post(f'/api/admin/users/{user_id}/apps', dict(
            request_id=str(uuid.uuid4()), app_id=app_id, app_secret=secret, display_name=display_name,
        ))
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()['id'], app_id, secret

    def _ingest(self, dev_id: str, account: str, dev_token: str, stream_id: str,
                seq: int, local_id: int, talker: str, sender_wxid: str, sender_nick: str, text_body: str):
        ev_id = str(uuid.uuid4())
        self.tracked_chat_bodies.append(text_body)
        payload = dict(
            protocol=VERSION,
            device_id=dev_id,
            source_account=account,
            auth_version=1,
            events=[dict(
                sequence=seq, event_id=ev_id, stream_id=stream_id,
                message=dict(
                    talker=talker, local_id=local_id, create_time=1_750_000_000 + seq,
                    sender_wxid=sender_wxid, sender=sender_nick, local_type=1, kind_name='text', text=text_body,
                ),
            )],
        )
        r = self.client.post('/api/v1/events', json=payload, headers={'Authorization': f'Bearer {dev_token}'})
        self._assert_clean(r.text, forbid_chat_bodies=False)
        self.assertEqual(r.status_code, 200, r.text)
        return ev_id

    def _transport(self):
        return Feishu(
            'v040-ci', '/run/secrets/feishu_apps', self.mock.base_url,
            credentials_provider=Applications(self.store).credential,
        )

    def test_overview_accuracy_isolation_and_read_only_invariant(self):
        # User A: active device, sent + queued + failed + unknown delivery, internal/external/pending contacts, needs_reconcile chat
        user_a, dev_a, tok_a = self._create_user_and_device('总览租户甲', 'diag_acct_a')
        app_a_uuid, app_a_id, _ = self._create_app(user_a, 'cli_verify_diag_app_a', '甲应用')
        chat_ok = 'oc_verify_diag_ok_a'
        chat_fail = 'oc_verify_diag_fail_a'
        chat_unk = 'oc_verify_diag_unk_a'
        self.mock.chats[app_a_id] = {
            chat_ok: dict(chat_id=chat_ok, name='甲成功群', bot_in_chat=True, members=set(), chat_status='normal'),
            chat_fail: dict(chat_id=chat_fail, name='甲失败群', bot_in_chat=True, members=set(), chat_status='normal'),
            chat_unk: dict(chat_id=chat_unk, name='甲未知群', bot_in_chat=True, members=set(), chat_status='normal'),
        }
        self.mock.chat_modes[chat_fail] = 'reject'

        # Check app A so checked count increments
        self.assertEqual(self._post(f'/api/admin/users/{user_a}/apps/{app_a_uuid}/check', {}).status_code, 200)

        # Contacts for User A
        c_int = self._post(f'/api/admin/users/{user_a}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='甲内部', member_type='internal',
        )).json()
        self._post(f'/api/admin/users/{user_a}/contacts/{c_int["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_a_uuid, feishu_open_id='ou_verify_diag_a', source='manual',
        ))
        self._post(f'/api/admin/users/{user_a}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='甲外部', member_type='external',
        ))

        # Trigger one needs_reconcile chat creation for User A
        self.mock.app_modes[app_a_id] = 'create_503'
        self._post(f'/api/admin/users/{user_a}/apps/{app_a_uuid}/chats/create', dict(
            request_id=str(uuid.uuid4()), chat_name='甲核对群', contact_ids=[c_int['id']],
        ))
        self.mock.app_modes[app_a_id] = 'success'

        # Bindings for User A: sent, queued (delivery disabled), failed, unknown_expired
        b_sent = self._post(f'/api/admin/users/{user_a}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_a, talker='diag-sent-a@chatroom',
            application_id=app_a_uuid, chat_id=chat_ok, verify_target=True, enable_delivery=True,
        )).json()['binding']
        b_queued = self._post(f'/api/admin/users/{user_a}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_a, talker='diag-queued-a@chatroom',
            application_id=app_a_uuid, chat_id=chat_ok, verify_target=True, enable_delivery=False,
        )).json()['binding']
        b_fail = self._post(f'/api/admin/users/{user_a}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_a, talker='diag-fail-a@chatroom',
            application_id=app_a_uuid, chat_id=chat_fail, verify_target=True, enable_delivery=True,
        )).json()['binding']
        b_unk = self._post(f'/api/admin/users/{user_a}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_a, talker='diag-unk-a@chatroom',
            application_id=app_a_uuid, chat_id=chat_unk, verify_target=True, enable_delivery=True,
        )).json()['binding']

        # Ingest messages (unmapped sender creates 1 pending sender)
        self._ingest(dev_a, 'diag_acct_a', tok_a, b_sent['stream_id'], 1, 1, 'diag-sent-a@chatroom', 'wxid_diag_a1', '昵称A1', '隐私消息A1')
        self._ingest(dev_a, 'diag_acct_a', tok_a, b_queued['stream_id'], 1, 1, 'diag-queued-a@chatroom', 'wxid_diag_a1', '昵称A1', '隐私消息A2')
        self._ingest(dev_a, 'diag_acct_a', tok_a, b_fail['stream_id'], 1, 1, 'diag-fail-a@chatroom', 'wxid_diag_a1', '昵称A1', '隐私消息A3')
        Delivery(self.store, self._transport(), clock=self.clock).run_once(limit=10)

        self._ingest(dev_a, 'diag_acct_a', tok_a, b_unk['stream_id'], 1, 1, 'diag-unk-a@chatroom', 'wxid_diag_a1', '昵称A1', '隐私消息A4')
        unk_transport = _FaultTransport(self._transport(), DeliveryError('send_response_unknown', 'unknown'))
        Delivery(self.store, unk_transport, clock=self.clock).run_once(limit=10)
        self.clock.advance(SAFE_RETRY_SECONDS + 5)
        Delivery(self.store, self._transport(), clock=self.clock).run_once(limit=10)

        # User B: offline device (no messages) + disabled app; plus User C disabled
        user_b, dev_b, _ = self._create_user_and_device('总览租户乙', 'diag_acct_b')
        app_b_uuid, app_b_id, _ = self._create_app(user_b, 'cli_verify_diag_app_b', '乙应用')
        self._post(f'/api/admin/users/{user_b}/apps/{app_b_uuid}/state', dict(
            action='disable', expected_revision=1, reason='测试停用应用',
        ))

        user_c, _, _ = self._create_user_and_device('总览租户丙', 'diag_acct_c')
        self._post(f'/api/admin/users/{user_c}/disable', dict(reason='测试停用租户'))

        # Make dev_a active right now via heartbeat_provider while dev_b has no heartbeat (offline)
        now_iso = datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat()
        svc = DiagnosticsService(
            self.store,
            clock=self.clock,
            offline_threshold_seconds=300,
            heartbeat_provider=lambda ids: {dev_a: dict(last_heartbeat_at=now_iso, source='live_heartbeat')} if dev_a in ids else {},
        )

        # Snapshot DB before calling overview & export
        with self.store.connection() as db:
            snap_before = (
                db.execute('SELECT COUNT(*) AS c FROM w2f_messages').fetchone()['c'],
                db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_jobs').fetchone()['c'],
                db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_parts').fetchone()['c'],
                db.execute('SELECT COUNT(*) AS c FROM w2f_admin_audit').fetchone()['c'],
            )

        ov_global = svc.overview()
        self.assertEqual(ov_global['scope'], 'global')
        self.assertEqual(ov_global['observed_at'], now_iso)
        self.assertEqual(ov_global['users']['total'], 3)
        self.assertEqual(ov_global['users']['enabled'], 2)
        self.assertEqual(ov_global['users']['disabled'], 1)
        self.assertEqual(ov_global['devices']['enrolled'], 3)
        self.assertEqual(ov_global['devices']['active'], 1)
        self.assertEqual(ov_global['devices']['offline'], 1)
        self.assertEqual(ov_global['devices']['disabled'], 1)
        self.assertEqual(ov_global['applications']['total'], 2)
        self.assertEqual(ov_global['applications']['enabled'], 1)
        self.assertEqual(ov_global['applications']['disabled'], 1)
        self.assertEqual(ov_global['applications']['checked'], 1)
        self.assertEqual(ov_global['contacts']['internal'], 1)
        self.assertEqual(ov_global['contacts']['external'], 1)
        self.assertEqual(ov_global['contacts']['pending_unconfirmed'], 1)
        self.assertEqual(ov_global['contacts']['feishu_identities'], 1)
        self.assertEqual(ov_global['bindings']['total'], 4)
        self.assertEqual(ov_global['bindings']['collection_enabled'], 4)
        self.assertEqual(ov_global['bindings']['delivery_enabled'], 1)
        self.assertEqual(ov_global['bindings']['delivery_paused'], 3)
        self.assertEqual(ov_global['bindings']['paused_reconcile_required'], 1)
        self.assertEqual(ov_global['delivery']['messages_archived'], 4)
        self.assertEqual(ov_global['delivery']['queued'], 1)
        self.assertEqual(ov_global['delivery']['sent'], 1)
        self.assertEqual(ov_global['delivery']['failed'], 1)
        self.assertEqual(ov_global['delivery']['needs_reconcile'], 1)
        self.assertEqual(ov_global['delivery']['chat_creations_needs_reconcile'], 1)
        self.assertEqual(len(ov_global['per_user']), 3)
        self._assert_clean(json.dumps(ov_global, ensure_ascii=False))
        self.assertNotIn(app_a_id, json.dumps(ov_global))
        self.assertNotIn(app_b_id, json.dumps(ov_global))

        # Advancing clock past threshold transitions dev_a from active -> offline
        self.clock.advance(301)
        ov_stale = svc.overview(user_id=user_a)
        self.assertEqual(ov_stale['scope'], 'user')
        self.assertNotIn('per_user', ov_stale)
        self.assertEqual(ov_stale['devices']['active'], 0)
        self.assertEqual(ov_stale['devices']['offline'], 1)
        self.assertEqual(ov_stale['devices']['items'][0]['status_note'], 'heartbeat_stale')
        stale_text = json.dumps(ov_stale, ensure_ascii=False)
        for foreign in (user_b, '总览租户乙', dev_b, app_b_uuid, app_b_id, mask_app_id(app_b_id), user_c, '总览租户丙'):
            self.assertNotIn(foreign, stale_text)

        # Bundle export + JSON export
        bundle_a = svc.export_sanitized_bundle(user_id=user_a)
        self.assertEqual(bundle_a['bundle_version'], BUNDLE_VERSION)
        self.assertGreater(bundle_a['audit_summary']['total_events'], 0)
        bundle_json_a = svc.export_sanitized_json(user_id=user_a)
        self._assert_clean(bundle_json_a)
        for foreign in (user_b, '总览租户乙', dev_b, app_b_uuid, app_b_id, mask_app_id(app_b_id)):
            self.assertNotIn(foreign, bundle_json_a)

        # DB snapshot strictly unchanged
        with self.store.connection() as db:
            snap_after = (
                db.execute('SELECT COUNT(*) AS c FROM w2f_messages').fetchone()['c'],
                db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_jobs').fetchone()['c'],
                db.execute('SELECT COUNT(*) AS c FROM w2f_delivery_parts').fetchone()['c'],
                db.execute('SELECT COUNT(*) AS c FROM w2f_admin_audit').fetchone()['c'],
            )
        self.assertEqual(snap_after, snap_before)

        # HTTP overview routes: auth, 422, 404, isolation, CSP, download
        self.assertEqual(self._get('/admin/overview', auth=False).status_code, 401)
        self.assertEqual(self._get('/admin/api/overview', auth=False).status_code, 401)
        self.assertEqual(self._get('/admin/api/diagnostics', auth=False).status_code, 401)

        self.assertEqual(self._get('/admin/overview?user_id=not-a-uuid').status_code, 422)
        self.assertEqual(self._get('/admin/api/overview?user_id=not-a-uuid').status_code, 422)
        self.assertEqual(self._get('/admin/api/diagnostics?user_id=not-a-uuid').status_code, 422)

        missing_uid = str(uuid.uuid4())
        self.assertEqual(self._get(f'/admin/overview?user_id={missing_uid}').status_code, 404)
        self.assertEqual(self._get(f'/admin/api/overview?user_id={missing_uid}').status_code, 404)
        self.assertEqual(self._get(f'/admin/api/diagnostics?user_id={missing_uid}').status_code, 404)

        page_global = self._get('/admin/overview')
        self.assertEqual(page_global.status_code, 200)
        self.assertEqual(
            page_global.headers.get('content-security-policy'),
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
        )
        lowered = page_global.text.lower()
        self.assertNotIn('<script', lowered)
        self.assertIsNone(re.search(r'\son[a-z]+\s*=', lowered))
        self.assertNotIn('javascript:', lowered)
        self.assertIn(mask_app_id(app_a_id), page_global.text)
        self.assertNotIn(app_a_id, page_global.text)

        page_b = self._get(f'/admin/overview?user_id={user_b}')
        self.assertEqual(page_b.status_code, 200)
        for foreign in (user_a, '总览租户甲', dev_a, app_a_uuid, app_a_id, mask_app_id(app_a_id), 'diag-sent-a@chatroom'):
            self.assertNotIn(foreign, page_b.text)

        dl_resp = self._get(f'/admin/api/diagnostics?user_id={user_a}&download=true')
        self.assertEqual(dl_resp.status_code, 200)
        self.assertIn('attachment; filename="w2f-diagnostics-user.json"', dl_resp.headers.get('content-disposition', ''))

    def test_xss_escaping_and_optional_heartbeat_schema_probes(self):
        # XSS-hostile display name & talker must be HTML-escaped in render_overview_page
        xss_user = self._create_user_and_device('<script>alert(1)</script><svg/onload=alert(2)>', 'acct_xss')
        ov = self.diagnostics.overview(user_id=xss_user[0])
        rendered = render_overview_page(ov, selected_user_id=xss_user[0])
        self.assertNotIn('<script', rendered.lower())
        self.assertNotIn('<svg', rendered.lower())
        self.assertIsNone(re.search(r'\son[a-z]+\s*=', rendered.lower()))
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', rendered)

        # Optional heartbeat table & column forward-compatibility
        with sqlite3.connect(self.db_path) as conn:
            conn.execute('ALTER TABLE w2f_devices ADD COLUMN last_heartbeat_at TEXT')
            conn.execute('UPDATE w2f_devices SET last_heartbeat_at = ? WHERE id = ?', ('2025-06-15T10:00:00+00:00', xss_user[1]))
            conn.execute('''CREATE TABLE w2f_device_heartbeats(
                device_id TEXT NOT NULL, reported_at TEXT NOT NULL
            )''')
            hb_iso = datetime.fromtimestamp(self.clock() - 15, tz=timezone.utc).isoformat()
            conn.execute('INSERT INTO w2f_device_heartbeats(device_id, reported_at) VALUES (?, ?)', (xss_user[1], hb_iso))
            conn.commit()

        ov_hb = self.diagnostics.overview(user_id=xss_user[0])
        self.assertEqual(ov_hb['devices']['active'], 1)
        self.assertEqual(ov_hb['devices']['items'][0]['heartbeat_source'], 'heartbeat_table')
        self.assertEqual(ov_hb['devices']['items'][0]['last_heartbeat_at'], hb_iso)

    def test_wired_navigation_and_slice2_media_metrics(self):
        # Verify navigation links are wired on / and /admin/users without disturbing existing nav links
        for path in ('/', '/admin/users'):
            page = self._get(path)
            self.assertEqual(page.status_code, 200)
            for nav_href in ('/admin/overview', '/admin/users', '/admin/apps', '/admin/contacts', '/admin/chats'):
                self.assertIn(f'href="{nav_href}"', page.text)

        user_a, dev_a, tok_a = self._create_user_and_device('媒体指标甲', 'media_diag_a')
        user_b, dev_b, tok_b = self._create_user_and_device('媒体指标乙', 'media_diag_b')
        app_a_uuid, app_a_id, _ = self._create_app(user_a, 'cli_verify_media_diag_a', '媒体应用甲')
        chat_a = 'oc_verify_media_diag_a'
        self.mock.chats[app_a_id] = {
            chat_a: dict(chat_id=chat_a, name='媒体诊断群甲', bot_in_chat=True, members=set(), chat_status='normal')
        }
        bind_a = self._post(f'/api/admin/users/{user_a}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_a, talker='media-diag-a@chatroom',
            application_id=app_a_uuid, chat_id=chat_a, verify_target=True, enable_delivery=False,
        )).json()['binding']
        bind_b = self._post(f'/api/admin/users/{user_b}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_b, talker='media-diag-b@chatroom',
            application_id=app_a_uuid, chat_id=chat_a, verify_target=False, enable_delivery=False,
        ))
        self.assertEqual(bind_b.status_code, 404)

        app_b_uuid, app_b_id, _ = self._create_app(user_b, 'cli_verify_media_diag_b', '媒体应用乙')
        chat_b = 'oc_verify_media_diag_b'
        self.mock.chats[app_b_id] = {
            chat_b: dict(chat_id=chat_b, name='媒体诊断群乙', bot_in_chat=True, members=set(), chat_status='normal')
        }
        bind_b_ok = self._post(f'/api/admin/users/{user_b}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_b, talker='media-diag-b@chatroom',
            application_id=app_b_uuid, chat_id=chat_b, verify_target=True, enable_delivery=False,
        )).json()['binding']

        thumb_bytes = b'\xff\xd8\xff' + b'THUMB-DIAG-' * 12
        thumb_sha = hashlib.sha256(thumb_bytes).hexdigest()
        secret_fname = '机密财务附件-仅内部测试.png'
        self.tracked_chat_bodies.append(secret_fname)

        ev_a1 = str(uuid.uuid4())
        ev_a2 = str(uuid.uuid4())
        ev_b1 = str(uuid.uuid4())
        batch_a = dict(
            protocol=VERSION,
            device_id=dev_a,
            source_account='media_diag_a',
            auth_version=1,
            events=[
                dict(
                    sequence=1, event_id=ev_a1, stream_id=bind_a['stream_id'],
                    message=dict(
                        talker='media-diag-a@chatroom', local_id=1, create_time=1750000201,
                        sender_wxid='wxid_ma1', sender='甲发图', local_type=3, kind_name='image',
                        text='[图片]', event_type='image',
                        attachments=[dict(
                            part_index=0, kind='image', filename=secret_fname, content_type='image/jpeg',
                            byte_size=len(thumb_bytes), sha256=thumb_sha, thumbnail_only=True,
                            status='pending_upload', reason='',
                        )],
                    ),
                ),
                dict(
                    sequence=2, event_id=ev_a2, stream_id=bind_a['stream_id'],
                    message=dict(
                        talker='media-diag-a@chatroom', local_id=2, create_time=1750000202,
                        sender_wxid='wxid_ma1', sender='甲缺失', local_type=3, kind_name='image',
                        text='[图片]', event_type='image',
                        attachments=[dict(
                            part_index=0, kind='image', filename='missing_secret.png', content_type='image/png',
                            byte_size=0, sha256='', thumbnail_only=False,
                            status='missing', reason='resource_missing',
                        )],
                    ),
                ),
            ],
        )
        r_a = self.client.post('/api/v1/events', json=batch_a, headers={'Authorization': f'Bearer {tok_a}'})
        self.assertEqual(r_a.status_code, 200, r_a.text)
        self.assertEqual(r_a.json()['receipts'][0]['state'], 'awaiting_media')

        batch_b = dict(
            protocol=VERSION,
            device_id=dev_b,
            source_account='media_diag_b',
            auth_version=1,
            events=[dict(
                sequence=1, event_id=ev_b1, stream_id=bind_b_ok['stream_id'],
                message=dict(
                    talker='media-diag-b@chatroom', local_id=1, create_time=1750000203,
                    sender_wxid='wxid_mb1', sender='乙发图', local_type=3, kind_name='image',
                    text='[图片]', event_type='image',
                    attachments=[dict(
                        part_index=0, kind='image', filename='b_only.png', content_type='image/png',
                        byte_size=len(thumb_bytes), sha256=thumb_sha, thumbnail_only=False,
                        status='pending_upload', reason='',
                    )],
                ),
            )],
        )
        self.assertEqual(
            self.client.post('/api/v1/events', json=batch_b, headers={'Authorization': f'Bearer {tok_b}'}).status_code,
            200,
        )

        # Before uploading ev_a1 binary: awaiting_upload and awaiting_media job visible in scoped overview
        ov_a_before = self._get(f'/admin/api/overview?user_id={user_a}').json()
        self.assertEqual(ov_a_before['media']['awaiting_upload'], 1)
        self.assertEqual(ov_a_before['media']['missing'], 1)
        self.assertEqual(ov_a_before['media']['jobs']['placeholder'], 1)
        self.assertEqual(ov_a_before['delivery']['jobs']['awaiting_media'], 1)
        self.assertEqual(ov_a_before['delivery']['queued'], 2)

        # Upload ev_a1 binary -> transitions to stored + thumbnail_only=1 + stored_bytes=len(thumb_bytes)
        put_a = self.client.put(
            f'/api/v1/events/{ev_a1}/media/0',
            content=thumb_bytes,
            headers={'Authorization': f'Bearer {tok_a}', 'X-W2F-SHA256': thumb_sha},
        )
        self.assertEqual(put_a.status_code, 200, put_a.text)

        ov_a_after = self._get(f'/admin/api/overview?user_id={user_a}').json()
        self.assertEqual(ov_a_after['media']['stored'], 1)
        self.assertEqual(ov_a_after['media']['awaiting_upload'], 0)
        self.assertEqual(ov_a_after['media']['thumbnail_only'], 1)
        self.assertEqual(ov_a_after['media']['stored_bytes'], len(thumb_bytes))
        self.assertEqual(ov_a_after['media']['missing'], 1)
        self.assertEqual(ov_a_after['media']['jobs']['placeholder'], 1)
        self.assertEqual(ov_a_after['delivery']['jobs']['awaiting_media'], 0)

        # Tenant B overview must remain strictly isolated (no stored media from A)
        ov_b = self._get(f'/admin/api/overview?user_id={user_b}').json()
        self.assertEqual(ov_b['media']['stored'], 0)
        self.assertEqual(ov_b['media']['awaiting_upload'], 1)
        self.assertEqual(ov_b['media']['stored_bytes'], 0)

        # Global overview & HTML page include combined media metrics under strict CSP without leaking filename/relpath
        ov_global = self._get('/admin/api/overview').json()
        self.assertEqual(ov_global['media']['stored'], 1)
        self.assertEqual(ov_global['media']['awaiting_upload'], 1)
        self.assertEqual(ov_global['media']['missing'], 1)
        self.assertEqual(ov_global['media']['stored_bytes'], len(thumb_bytes))
        diag_a = self._get(f'/admin/api/diagnostics?user_id={user_a}').json()
        self.assertEqual(diag_a['overview']['media']['stored'], 1)
        html_a = self._get(f'/admin/overview?user_id={user_a}')
        self.assertEqual(html_a.status_code, 200)
        self.assertIn('富媒体与附件', html_a.text)
        self.assertIn(f'/admin/users/{user_a}', html_a.text)


class AcceptanceGateScriptTests(unittest.TestCase):
    def test_verify_v040_acceptance_script_end_to_end(self):
        with tempfile.TemporaryDirectory(prefix='w2f-accept-cli-') as tmp:
            out_json = Path(tmp) / 'acceptance-report.json'
            out_md = Path(tmp) / 'acceptance-report.md'
            proc = subprocess.run(
                [sys.executable, str(ROOT / 'scripts' / 'verify_v040_acceptance.py'), '--output', str(out_json)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, f'stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}')
            self.assertTrue(out_json.is_file())
            self.assertTrue(out_md.is_file())
            report = json.loads(out_json.read_text(encoding='utf-8'))
            self.assertEqual(report['overall'], 'PASS')
            self.assertEqual(report['total'], 6)
            self.assertEqual(report['passed'], 6)
            self.assertEqual(report['failed'], 0)
            self.assertEqual([c['status'] for c in report['criteria']], ['PASS'] * 6)
            md_text = out_md.read_text(encoding='utf-8')
            self.assertIn('6/6 PASS', md_text)
            for marker in ('secret_cipher', 'tenant_access_token', 'mock-token-', 'accept-admin-password-0001-keep'):
                self.assertNotIn(marker, out_json.read_text(encoding='utf-8'))
                self.assertNotIn(marker, md_text)


if __name__ == '__main__':
    unittest.main()
