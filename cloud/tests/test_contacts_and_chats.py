"""Comprehensive L1 + L2 tests for multi-tenant contacts, directory lookup, idempotent chat creation, and Admin UI."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import html
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient

from cloud.app import Settings, create_app
from cloud.applications import Applications
from cloud.chats import Chats
from cloud.contacts import Contacts
from cloud.delivery import Delivery
from cloud.feishu import Feishu
from cloud.tests._feishu_mock import FeishuMockServer
from cloud.tests._pg_sqlite import SqliteBackedStore
from w2f_protocol.ingest import VERSION


class ContactsAndChatsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='w2f-cloud-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / 'cloud.sqlite3'
        self.settings = Settings(
            'v040-ci', 'a' * 40, self.root,
            'admin', 'independent-admin-password-0001', 'independent-db-password-0001',
        )
        self.mock = FeishuMockServer().start()
        self.addCleanup(self.mock.stop)

        self.store = SqliteBackedStore(self.settings, str(self.db_path))
        self.store.migrate()

        env_patch = patch.dict(os.environ, {'W2F_FEISHU_BASE_URL': self.mock.base_url})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        store_patch = patch('cloud.app.Store', side_effect=lambda s: SqliteBackedStore(s, str(self.db_path)))
        store_patch.start()
        self.addCleanup(store_patch.stop)

        pg_patch = patch('cloud.app.psycopg.connect')
        pg_patch.start()
        self.addCleanup(pg_patch.stop)

        self.client = TestClient(create_app(self.settings))
        self.addCleanup(self.client.close)
        self.auth = (self.settings.admin_user, self.settings.admin_password)
        self.tracked_secrets: list[str] = [self.settings.admin_password, self.settings.database_password]

    def _assert_no_secrets(self, payload_text: str):
        for s in self.tracked_secrets:
            self.assertNotIn(s, payload_text)
        self.assertNotIn('secret_cipher', payload_text)
        self.assertNotIn('"app_secret"', payload_text)
        self.assertNotIn('tenant_access_token', payload_text)
        self.assertNotIn('mock-token-', payload_text)

    def _get(self, path: str, auth=True):
        resp = self.client.get(path, auth=self.auth if auth else None)
        self._assert_no_secrets(resp.text)
        return resp

    def _post(self, path: str, body: dict, auth=True, origin=None):
        headers = {}
        if origin is not None:
            headers['Origin'] = origin
        resp = self.client.post(path, json=body, headers=headers, auth=self.auth if auth else None)
        self._assert_no_secrets(resp.text)
        return resp

    def _create_user_and_device(self, name: str, account: str):
        uid = str(uuid.uuid4())
        r = self._post('/api/admin/users', dict(request_id=uid, display_name=name))
        self.assertEqual(r.status_code, 200, r.text)
        rc = self._post(f'/api/admin/users/{uid}/codes', dict(request_id=str(uuid.uuid4())))
        self.assertEqual(rc.status_code, 200, rc.text)
        code = rc.json()['code']
        dev_id = str(uuid.uuid4())
        dev_token = 'dev-tok-' + uuid.uuid4().hex + '-' + uuid.uuid4().hex
        self.tracked_secrets.append(dev_token)
        re_resp = self._post('/api/v1/enrollments', dict(
            code=code, device_id=dev_id, source_account=account,
            token=dev_token, client_version='0.4.0-test.1', platform='darwin',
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

    def _ingest_text(self, device_id: str, account: str, dev_token: str, stream_id: str,
                     seq: int, local_id: int, talker: str, sender_wxid: str, sender_nick: str, text_body: str):
        event_id = str(uuid.uuid4())
        payload = dict(
            protocol=VERSION,
            device_id=device_id,
            source_account=account,
            auth_version=1,
            events=[dict(
                sequence=seq,
                event_id=event_id,
                stream_id=stream_id,
                message=dict(
                    talker=talker,
                    local_id=local_id,
                    create_time=1700000000 + seq,
                    sender_wxid=sender_wxid,
                    sender=sender_nick,
                    local_type=1,
                    kind_name='text',
                    text=text_body,
                ),
            )],
        )
        r = self.client.post('/api/v1/events', json=payload, headers={'Authorization': f'Bearer {dev_token}'})
        self._assert_no_secrets(r.text)
        return r, event_id

    def _transport(self):
        return Feishu(
            'v040-ci', '/run/secrets/feishu_apps', self.mock.base_url,
            credentials_provider=Applications(self.store).credential,
        )

    def test_01_multi_tenant_isolation_and_zero_secret_leakage(self):
        user_a, dev_a, _ = self._create_user_and_device('租户A', 'acct_a')
        user_b, dev_b, _ = self._create_user_and_device('租户B', 'acct_b')
        app_a_uuid, app_a_id, _ = self._create_app(user_a, 'cli_verify_app_iso_a', '应用A')
        app_b_uuid, app_b_id, _ = self._create_app(user_b, 'cli_verify_app_iso_b', '应用B')

        # Unauthenticated & bad-origin checks
        self.assertEqual(self._get(f'/api/admin/users/{user_a}/contacts', auth=False).status_code, 401)
        self.assertEqual(self._post(
            f'/api/admin/users/{user_a}/contacts',
            dict(request_id=str(uuid.uuid4()), confirmed_name='越源', member_type='internal'),
            origin='https://evil.invalid',
        ).status_code, 403)

        # User A creates internal contact & links Feishu & creates chat & binding
        c_a = self._post(f'/api/admin/users/{user_a}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='A同事', member_type='internal', notes='研发',
        ))
        self.assertEqual(c_a.status_code, 200)
        cid_a = c_a.json()['id']

        fs_a = self._post(f'/api/admin/users/{user_a}/contacts/{cid_a}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_a_uuid,
            feishu_open_id='ou_verify_colleague_a', feishu_name='A同事', source='manual',
        ))
        self.assertEqual(fs_a.status_code, 200)

        cr_a = self._post(f'/api/admin/users/{user_a}/apps/{app_a_uuid}/chats/create', dict(
            request_id=str(uuid.uuid4()), chat_name='A租户群', contact_ids=[cid_a],
        ))
        self.assertEqual(cr_a.status_code, 200)
        creation_a_id = cr_a.json()['id']
        chat_a_id = cr_a.json()['chat_id']

        bind_a = self._post(f'/api/admin/users/{user_a}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_a, talker='room-iso-a@chatroom',
            application_id=app_a_uuid, chat_id=chat_a_id, verify_target=True, enable_delivery=False,
        ))
        self.assertEqual(bind_a.status_code, 200)
        binding_a_id = bind_a.json()['binding']['id']

        # User B cannot read or mutate ANY of User A's resources or use User A's app
        self.assertEqual(self._get(f'/api/admin/users/{user_b}/contacts/{cid_a}').status_code, 404)
        self.assertEqual(self._post(f'/api/admin/users/{user_b}/contacts/{cid_a}', dict(
            expected_revision=1, confirmed_name='篡改', member_type='internal',
        )).status_code, 404)
        self.assertEqual(self._post(f'/api/admin/users/{user_b}/contacts/{cid_a}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_b_uuid, feishu_open_id='ou_verify_hack',
        )).status_code, 404)

        # User B creating contact and trying to use User A's application
        c_b = self._post(f'/api/admin/users/{user_b}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='B同事', member_type='internal',
        )).json()
        self.assertEqual(self._post(f'/api/admin/users/{user_b}/contacts/{c_b["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_a_uuid, feishu_open_id='ou_verify_hack',
        )).status_code, 404)

        self.assertEqual(self._get(f'/api/admin/users/{user_b}/apps/{app_a_uuid}/directory').status_code, 404)
        self.assertEqual(self._get(f'/api/admin/users/{user_b}/apps/{app_a_uuid}/chats').status_code, 404)
        self.assertEqual(self._post(f'/api/admin/users/{user_b}/apps/{app_a_uuid}/chats/create', dict(
            request_id=str(uuid.uuid4()), chat_name='越权建群',
        )).status_code, 404)
        self.assertEqual(self._get(f'/api/admin/users/{user_b}/chat-creations/{creation_a_id}').status_code, 404)
        self.assertEqual(self._post(f'/api/admin/users/{user_b}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_b, talker='room-b@chatroom',
            application_id=app_a_uuid, chat_id=chat_a_id,
        )).status_code, 404)
        self.assertEqual(self._post(f'/api/admin/users/{user_b}/bindings/{binding_a_id}/delivery', dict(
            enabled=True, reason='越权开启',
        )).status_code, 404)

        # Cross-user contact list / audit isolation
        self.assertEqual(len(self._get(f'/api/admin/users/{user_b}/contacts').json()['contacts']), 1)
        self.assertEqual(self._get(f'/api/admin/users/{user_b}/chat-creations').json()['creations'], [])
        self.assertEqual(self._get(f'/api/admin/users/{user_b}/bindings').json()['bindings'], [])
        self._get(f'/api/admin/users/{user_a}/audit')
        self._get(f'/admin/users/{user_a}/contacts')
        self._get(f'/admin/users/{user_a}/chats')

    def test_02_contacts_pending_senders_and_confirmed_name_forwarding(self):
        user_id, dev_id, dev_token = self._create_user_and_device('实名验证用户', 'acct_names')
        app_uuid, app_id, _ = self._create_app(user_id, 'cli_verify_app_names', '实名应用')
        chat_id = 'oc_verify_chat_names'
        self.mock.chats[app_id] = {
            chat_id: dict(chat_id=chat_id, name='实名验证群', bot_in_chat=True, members=set(), chat_status='normal')
        }

        talker = 'verify-room-names@chatroom'
        bind_res = self._post(f'/api/admin/users/{user_id}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_id, talker=talker,
            application_id=app_uuid, chat_id=chat_id, verify_target=True, enable_delivery=True,
        ))
        self.assertEqual(bind_res.status_code, 200, bind_res.text)
        stream_id = bind_res.json()['binding']['stream_id']

        # Temporary / invalid / chatroom identifiers must never be linked or queued
        c_tmp = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='无效测试', member_type='external',
        )).json()
        for bad_wx in ('', '   ', 'unidentified:room:1:forward:2', 'some_group@chatroom', 'unknown', '未知发言人'):
            r_bad = self._post(f'/api/admin/users/{user_id}/contacts/{c_tmp["id"]}/wechat', dict(
                request_id=str(uuid.uuid4()), wechat_sender_id=bad_wx,
            ))
            self.assertEqual(r_bad.status_code, 422)

        # Ingest invalid sender ID -> no pending sender created, falls back to nickname
        r0, _ = self._ingest_text(dev_id, 'acct_names', dev_token, stream_id, 1, 1,
                                  talker, 'unidentified:room:1', '匿名引用', '消息零')
        self.assertEqual(r0.status_code, 200)
        self.assertEqual(self._get(f'/api/admin/users/{user_id}/pending-senders').json()['pending_senders'], [])
        delivery = Delivery(self.store, self._transport())
        delivery.run_once()
        self.assertEqual(self.mock.sent_messages[-1]['text'], '匿名引用：消息零')

        # Ingest message 1 from unmapped wx_bob -> creates pending sender AND delivers using raw nickname
        r1, ev1 = self._ingest_text(dev_id, 'acct_names', dev_token, stream_id, 2, 2,
                                    talker, 'wxid_verify_bob_1', 'Bob原昵称', '第一条消息')
        self.assertEqual(r1.status_code, 200)
        pending = self._get(f'/api/admin/users/{user_id}/pending-senders').json()['pending_senders']
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['wechat_sender_id'], 'wxid_verify_bob_1')
        self.assertEqual(pending[0]['raw_nickname'], 'Bob原昵称')
        self.assertEqual(pending[0]['message_count'], 1)

        delivery.run_once()
        self.assertEqual(self.mock.sent_messages[-1]['text'], 'Bob原昵称：第一条消息')

        # Confirm pending sender as external contact -> message 2 uses confirmed_name[外部], message 1 unchanged
        conf = self._post(f'/api/admin/users/{user_id}/pending-senders/{pending[0]["id"]}/confirm', dict(
            request_id=str(uuid.uuid4()), confirmed_name='鲍勃', member_type='external', notes='客户方',
        ))
        self.assertEqual(conf.status_code, 200, conf.text)
        bob_contact = conf.json()['contact']
        self.assertEqual(bob_contact['member_type'], 'external')
        self.assertEqual(self._get(f'/api/admin/users/{user_id}/pending-senders').json()['pending_senders'], [])

        r2, _ = self._ingest_text(dev_id, 'acct_names', dev_token, stream_id, 3, 3,
                                    talker, 'wxid_verify_bob_1', 'Bob新昵称', '第二条消息')
        self.assertEqual(r2.status_code, 200)
        delivery.run_once()
        self.assertEqual(self.mock.sent_messages[-1]['text'], '鲍勃[外部]：第二条消息')
        self.assertEqual(self.mock.sent_messages[-2]['text'], 'Bob原昵称：第一条消息')

        # Same confirmed_name on a second contact must NOT auto-merge
        dup = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='鲍勃', member_type='internal',
        ))
        self.assertEqual(dup.status_code, 200)
        self.assertNotEqual(dup.json()['id'], bob_contact['id'])

        # Update bob_contact name and type -> internal, and link a second WeChat ID to same contact
        upd = self._post(f'/api/admin/users/{user_id}/contacts/{bob_contact["id"]}', dict(
            expected_revision=bob_contact['revision'], confirmed_name='鲍勃已转正', member_type='internal', notes='转内部',
        ))
        self.assertEqual(upd.status_code, 200, upd.text)
        self.assertEqual(upd.json()['revision'], 2)

        link2 = self._post(f'/api/admin/users/{user_id}/contacts/{bob_contact["id"]}/wechat', dict(
            request_id=str(uuid.uuid4()), wechat_sender_id='wxid_verify_bob_2',
            raw_nickname='Bob小号', talker=talker, source_account='acct_names',
        ))
        self.assertEqual(link2.status_code, 200, link2.text)

        # Ingest message 3 from wx_bob_2 -> uses updated confirmed_name; previous deliveries untouched!
        r3, _ = self._ingest_text(dev_id, 'acct_names', dev_token, stream_id, 4, 4,
                                    talker, 'wxid_verify_bob_2', 'Bob小号', '第三条消息')
        self.assertEqual(r3.status_code, 200)
        delivery.run_once()
        self.assertEqual(self.mock.sent_messages[-1]['text'], '鲍勃已转正：第三条消息')
        self.assertEqual(self.mock.sent_messages[-2]['text'], '鲍勃[外部]：第二条消息')
        self.assertEqual(self.mock.sent_messages[-3]['text'], 'Bob原昵称：第一条消息')

        # Verify historical delivery parts for ev1 were not mutated
        with self.store.connection() as db:
            p1 = db.execute('SELECT payload FROM w2f_delivery_parts WHERE event_id=%s', (ev1,)).fetchone()
            self.assertIn('Bob原昵称', json.dumps(p1['payload'], ensure_ascii=False))

        # Unlink wxid_verify_bob_1 and send message 4 -> reopens pending sender and falls back to raw nickname
        wx1_id = bob_contact['wechat_identities'][0]['id']
        unl = self._post(f'/api/admin/users/{user_id}/contacts/{bob_contact["id"]}/wechat/{wx1_id}/unlink', dict(
            reason='更换微信账号',
        ))
        self.assertEqual(unl.status_code, 200)
        r4, _ = self._ingest_text(dev_id, 'acct_names', dev_token, stream_id, 5, 5,
                                    talker, 'wxid_verify_bob_1', 'Bob旧号回归', '第四条消息')
        self.assertEqual(r4.status_code, 200)
        delivery.run_once()
        self.assertEqual(self.mock.sent_messages[-1]['text'], 'Bob旧号回归：第四条消息')
        reopened = self._get(f'/api/admin/users/{user_id}/pending-senders').json()['pending_senders']
        self.assertEqual(len(reopened), 1)
        self.assertEqual(reopened[0]['wechat_sender_id'], 'wxid_verify_bob_1')

        # Ignore pending sender
        ign = self._post(f'/api/admin/users/{user_id}/pending-senders/{reopened[0]["id"]}/ignore', dict(
            reason='历史停用微信号',
        ))
        self.assertEqual(ign.status_code, 200)
        self.assertEqual(ign.json()['status'], 'ignored')
        self.assertEqual(self._get(f'/api/admin/users/{user_id}/pending-senders').json()['pending_senders'], [])

        # Archive & restore contact
        arc = self._post(f'/api/admin/users/{user_id}/contacts/{bob_contact["id"]}/archive', dict(
            expected_revision=2, archived=True, reason='离职归档',
        ))
        self.assertEqual(arc.status_code, 200)
        self.assertTrue(arc.json()['archived'])
        # Archived contact stops resolving wxid_verify_bob_2
        r5, _ = self._ingest_text(dev_id, 'acct_names', dev_token, stream_id, 6, 6,
                                    talker, 'wxid_verify_bob_2', '小号未归档前昵称', '第五条消息')
        self.assertEqual(r5.status_code, 200)
        delivery.run_once()
        self.assertEqual(self.mock.sent_messages[-1]['text'], '小号未归档前昵称：第五条消息')

    def test_03_directory_lookup_permission_fallback_and_manual_open_id(self):
        user_id, _, _ = self._create_user_and_device('通讯录用户', 'acct_dir')
        app_uuid, app_id, secret = self._create_app(user_id, 'cli_verify_app_dir', '通讯录应用')

        self.mock.departments[app_id] = {
            '0': dict(
                children=['od_eng'],
                users=[dict(
                    open_id='ou_verify_alice', name='Alice Zhang', en_name='Alice',
                    department_ids=['0'], mobile='13812345678', email='alice@example.com',
                )],
            ),
            'od_eng': dict(
                children=[],
                users=[dict(
                    open_id='ou_verify_charlie', name='Charlie Li', en_name='Charlie',
                    department_ids=['od_eng'], mobile='13987654321', email='charlie@example.com',
                )],
            ),
        }

        # 1. Directory traversal across root + child departments + masking
        dir_all = self._get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?query=Charlie')
        self.assertEqual(dir_all.status_code, 200, dir_all.text)
        body = dir_all.json()
        self.assertTrue(body['ok'])
        self.assertFalse(body['permission_denied'])
        self.assertEqual(len(body['candidates']), 1)
        self.assertEqual(body['candidates'][0]['open_id'], 'ou_verify_charlie')
        self.assertEqual(body['candidates'][0]['masked_mobile'], '139****4321')
        self.assertEqual(body['candidates'][0]['masked_email'], 'c***@example.com')

        # 2. batch_get_id by mobile
        by_mob = self._get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?mobile=13812345678')
        self.assertEqual(by_mob.status_code, 200)
        self.assertEqual(by_mob.json()['candidates'][0]['open_id'], 'ou_verify_alice')

        # Create internal and external contacts
        alice_c = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='Alice', member_type='internal',
        )).json()
        ext_c = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='外部顾问', member_type='external',
        )).json()

        # Confirm-link directory candidate to internal contact
        linked = self._post(f'/api/admin/users/{user_id}/contacts/{alice_c["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_uuid,
            feishu_open_id='ou_verify_alice', feishu_name='Alice Zhang', source='directory',
        ))
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertEqual(linked.json()['source'], 'directory')

        # External contact MUST NOT be linked to Feishu identity
        ext_link = self._post(f'/api/admin/users/{user_id}/contacts/{ext_c["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_uuid,
            feishu_open_id='ou_verify_ext', feishu_name='外部', source='manual',
        ))
        self.assertEqual(ext_link.status_code, 409)
        self.assertEqual(ext_link.json()['error'], 'external_contact_not_allowed')

        # 3. Missing-scope graceful fallback (99991672 with secret embedded in mock msg -> must not leak!)
        self.mock.app_modes[app_id] = 'permission_dir'
        denied = self._get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?query=Alice')
        self.assertEqual(denied.status_code, 200, denied.text)
        dj = denied.json()
        self.assertFalse(dj['ok'])
        self.assertTrue(dj['permission_denied'])
        self.assertIn('contact:contact.base:readonly', dj['missing_scopes'])
        self.assertTrue(dj['manual_fallback_allowed'])
        self.assertNotIn(secret, denied.text)

        # Manual open_id fallback succeeds even when directory permission is missing
        charlie_c = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='Charlie', member_type='internal',
        )).json()
        manual_link = self._post(f'/api/admin/users/{user_id}/contacts/{charlie_c["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_uuid,
            feishu_open_id='ou_verify_charlie', feishu_name='Charlie Manual', source='manual',
        ))
        self.assertEqual(manual_link.status_code, 200, manual_link.text)
        self.assertEqual(manual_link.json()['source'], 'manual')

        # Switching internal contact -> external clears its Feishu identity link
        self.assertEqual(self._post(f'/api/admin/users/{user_id}/contacts/{charlie_c["id"]}', dict(
            expected_revision=1, confirmed_name='Charlie外部', member_type='external',
        )).status_code, 200)
        reloaded = self._get(f'/api/admin/users/{user_id}/contacts/{charlie_c["id"]}').json()
        self.assertEqual(reloaded['feishu_identities'], [])

    def test_03b_directory_lookup_40004_scopes_fallback_and_manual_fallback(self):
        user_id, _, _ = self._create_user_and_device('部分范围通讯录用户', 'acct_dir_40004')
        app_uuid, app_id, secret = self._create_app(user_id, 'cli_verify_app_scope', '部分范围应用')

        # 1. Partial-member app: find_by_department?department_id=0 returns code=40004,
        #    while /contact/v3/scopes returns 2 open_ids (one per-user denied, one readable).
        self.mock.app_modes[app_id] = 'dept_40004'
        self.mock.scopes[app_id] = dict(
            user_ids=['ou_verify_scope_denied', 'ou_verify_scope_colleague'],
            department_ids=[],
        )
        self.mock.user_modes[(app_id, 'ou_verify_scope_denied')] = 'permission_denied'
        self.mock.users[app_id] = {
            'ou_verify_scope_colleague': dict(
                open_id='ou_verify_scope_colleague',
                name='张研发',
                en_name='Devon Zhang',
                nickname='Devon',
                department_ids=['od_part'],
                mobile='13700008899',
                email='devon@example.com',
            ),
        }

        for q in ('张研发', 'Devon', 'devon@example.com'):
            res = self._get(
                f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?query='
                + q
            )
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertTrue(body['ok'], body)
            self.assertFalse(body['permission_denied'])
            self.assertEqual(body['lookup_mode'], 'app_scopes_fallback')
            self.assertTrue(body['manual_fallback_allowed'])
            self.assertEqual(len(body['candidates']), 1)
            self.assertEqual(body['candidates'][0]['open_id'], 'ou_verify_scope_colleague')
            self.assertEqual(body['candidates'][0]['masked_mobile'], '137****8899')
            self.assertEqual(body['candidates'][0]['masked_email'], 'd***@example.com')
            self.assertNotIn('devon@example.com', res.text)
            self.assertNotIn('13700008899', res.text)
            self.assertNotIn(secret, res.text)

        # 2. Exact L3 live case: scopes returns only an out-of-target colleague -> HTTP 200 manual fallback (never 403)
        miss = self._get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?query=不在范围的同事')
        self.assertEqual(miss.status_code, 200, miss.text)
        mj = miss.json()
        self.assertFalse(mj['ok'])
        self.assertTrue(mj['permission_denied'])
        self.assertTrue(mj['manual_fallback_allowed'])
        self.assertEqual(mj['lookup_mode'], 'app_scopes_fallback')
        self.assertIn('contact:user.base:readonly', mj['missing_scopes'])
        self.assertIn('contact:contact.base:readonly', mj['missing_scopes'])
        self.assertIn('可用范围', mj['actionable_message'])
        self.assertNotIn(secret, miss.text)

        # 3. code=40004 + /users/{open_id} permission denied (99991672) -> HTTP 200 manual fallback
        self.mock.app_modes[app_id] = 'dept_40004_user_denied'
        user_denied = self._get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?query=张研发')
        self.assertEqual(user_denied.status_code, 200, user_denied.text)
        udj = user_denied.json()
        self.assertFalse(udj['ok'])
        self.assertTrue(udj['permission_denied'])
        self.assertTrue(udj['manual_fallback_allowed'])
        self.assertEqual(udj['lookup_mode'], 'app_scopes_fallback')
        self.assertIn('contact:user.base:readonly', udj['missing_scopes'])
        self.assertIn('contact:contact.base:readonly', udj['missing_scopes'])
        self.assertNotIn(secret, user_denied.text)

        # 4. code=40004 + /contact/v3/scopes permission denied (99991672) -> HTTP 200 manual fallback
        self.mock.app_modes[app_id] = 'dept_40004_scopes_denied'
        scopes_denied = self._get(f'/api/admin/users/{user_id}/apps/{app_uuid}/directory?query=张研发')
        self.assertEqual(scopes_denied.status_code, 200, scopes_denied.text)
        sdj = scopes_denied.json()
        self.assertFalse(sdj['ok'])
        self.assertTrue(sdj['permission_denied'])
        self.assertTrue(sdj['manual_fallback_allowed'])
        self.assertEqual(sdj['lookup_mode'], 'app_scopes_fallback')
        self.assertIn('contact:contact.base:readonly', sdj['missing_scopes'])
        self.assertIn('contact:user.base:readonly', sdj['missing_scopes'])
        self.assertNotIn(secret, scopes_denied.text)

    def test_04_idempotent_group_creation_external_rejection_reconcile_and_binding(self):
        user_id, dev_id, _ = self._create_user_and_device('建群用户', 'acct_chats')
        app_uuid, app_id, secret = self._create_app(user_id, 'cli_verify_app_chats', '建群应用')

        alice = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='Alice内部', member_type='internal',
        )).json()
        bob = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='Bob内部', member_type='internal',
        )).json()
        ext = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='外部客户', member_type='external',
        )).json()

        self._post(f'/api/admin/users/{user_id}/contacts/{alice["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_uuid, feishu_open_id='ou_verify_alice', source='manual',
        ))
        self._post(f'/api/admin/users/{user_id}/contacts/{bob["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_uuid, feishu_open_id='ou_verify_bob', source='manual',
        ))

        # 1. Hard rejection of pulling external contact on create_chat
        before_create_calls = self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id)
        ext_create = self._post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', dict(
            request_id=str(uuid.uuid4()), chat_name='禁止外部入群',
            contact_ids=[alice['id'], ext['id']],
        ))
        self.assertEqual(ext_create.status_code, 409)
        self.assertEqual(ext_create.json()['error'], 'external_contact_not_allowed')
        self.assertEqual(self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id), before_create_calls)

        # 2. Idempotent group creation + owner_id + batch pull internal colleagues
        req_id = str(uuid.uuid4())
        create_payload = dict(
            request_id=req_id, chat_name='内部协作群', description='Slice 1 test',
            owner_contact_id=alice['id'], contact_ids=[alice['id'], bob['id']],
        )
        created = self._post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', create_payload)
        self.assertEqual(created.status_code, 200, created.text)
        cj = created.json()
        self.assertEqual(cj['status'], 'created')
        self.assertTrue(cj['chat_id'].startswith('oc_verify_created_'))
        self.assertEqual(cj['owner_open_id'], 'ou_verify_alice')
        self.assertEqual(cj['members_result']['status'], 'succeeded')
        self.assertTrue(cj['target_check']['ok'])
        chat_id = cj['chat_id']
        self.assertEqual(self.mock.chats[app_id][chat_id]['owner_id'], 'ou_verify_alice')
        self.assertEqual(self.mock.chats[app_id][chat_id]['members'], {'ou_verify_alice', 'ou_verify_bob'})
        calls_after_create = self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id)

        # Duplicate request_id + identical inputs -> returns saved record without calling Feishu again
        dup = self._post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', create_payload)
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(dup.json()['chat_id'], chat_id)
        self.assertEqual(self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id), calls_after_create)

        # Repeat request_id with mutated inputs -> 409 conflict
        conflict = self._post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', {
            **create_payload, 'chat_name': '改了群名',
        })
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['error'], 'chat_creation_conflict')

        # Hard rejection on pull_members with external contact
        ext_pull = self._post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/{chat_id}/members', dict(
            contact_ids=[ext['id']],
        ))
        self.assertEqual(ext_pull.status_code, 409)
        self.assertEqual(ext_pull.json()['error'], 'external_contact_not_allowed')

        # 3. Pre-flight missing scope error -> 403 + missing_scopes without secret leak
        self.mock.app_modes[app_id] = 'permission_create'
        denied = self._post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', dict(
            request_id=str(uuid.uuid4()), chat_name='缺权限群',
        ))
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()['error'], 'permission_denied')
        self.assertIn('im:chat:create', denied.json()['missing_scopes'])
        self.assertNotIn(secret, denied.text)

        # 4. Ambiguous / dropped failure -> needs_reconcile, survives restart, never auto-retried
        self.mock.app_modes[app_id] = 'create_drop'
        drop_req_id = str(uuid.uuid4())
        drop_payload = dict(request_id=drop_req_id, chat_name='丢包待核对群', contact_ids=[alice['id']])
        dropped = self._post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', drop_payload)
        self.assertEqual(dropped.status_code, 202, dropped.text)
        self.assertEqual(dropped.json()['status'], 'needs_reconcile')
        self.assertIsNone(dropped.json()['chat_id'])

        # Simulate process restart with fresh TestClient + fresh Store pointing to same db_path
        calls_before_retry = self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id)
        with TestClient(create_app(self.settings)) as restarted:
            re_get = restarted.get(f'/api/admin/users/{user_id}/chat-creations/{drop_req_id}', auth=self.auth)
            self.assertEqual(re_get.status_code, 200)
            self.assertEqual(re_get.json()['status'], 'needs_reconcile')
            re_post = restarted.post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create',
                                     json=drop_payload, auth=self.auth)
            self.assertEqual(re_post.status_code, 202)
            self.assertEqual(re_post.json()['status'], 'needs_reconcile')
        self.assertEqual(self.mock.count_requests('POST', '/open-apis/im/v1/chats', app_id), calls_before_retry)

        # Reconcile rejects chat where bot is NOT in chat, then succeeds on bot-visible chat
        self.mock.app_modes[app_id] = 'success'
        not_in_chat_id = 'oc_verify_not_in_chat'
        self.mock.chats[app_id][not_in_chat_id] = dict(
            chat_id=not_in_chat_id, name='未入群', bot_in_chat=False, members=set(), chat_status='normal',
        )
        bad_rec = self._post(f'/api/admin/users/{user_id}/chat-creations/{drop_req_id}/reconcile', dict(
            chat_id=not_in_chat_id, reason='尝试核对未入群目标',
        ))
        self.assertEqual(bad_rec.status_code, 409)
        self.assertEqual(bad_rec.json()['error'], 'bot_not_in_chat')

        existing_chat_id = 'oc_verify_existing_ok'
        self.mock.chats[app_id][existing_chat_id] = dict(
            chat_id=existing_chat_id, name='丢包待核对群', bot_in_chat=True, members=set(), chat_status='normal',
        )
        ok_rec = self._post(f'/api/admin/users/{user_id}/chat-creations/{drop_req_id}/reconcile', dict(
            chat_id=existing_chat_id, reason='已在飞书可见群列表核对确认',
        ))
        self.assertEqual(ok_rec.status_code, 200, ok_rec.text)
        self.assertEqual(ok_rec.json()['status'], 'reconciled')
        self.assertEqual(ok_rec.json()['chat_id'], existing_chat_id)

        # 5. List visible chats & bind both created and existing chats; reject binding bot_not_in_chat & target mutation
        visible = self._get(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats?query=内部协作').json()
        self.assertEqual([c['chat_id'] for c in visible['items']], [chat_id])

        bad_bind = self._post(f'/api/admin/users/{user_id}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_id, talker='room-1@chatroom',
            application_id=app_uuid, chat_id=not_in_chat_id, verify_target=True,
        ))
        self.assertEqual(bad_bind.status_code, 409)
        self.assertEqual(bad_bind.json()['error'], 'bot_not_in_chat')

        b_ok = self._post(f'/api/admin/users/{user_id}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_id, talker='room-1@chatroom',
            application_id=app_uuid, chat_id=chat_id, verify_target=True, enable_delivery=False,
        ))
        self.assertEqual(b_ok.status_code, 200, b_ok.text)
        self.assertFalse(b_ok.json()['binding']['delivery_enabled'])

        # Mutating bound chat target is rejected (409 target_immutable)
        b_mut = self._post(f'/api/admin/users/{user_id}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_id, talker='room-1@chatroom',
            application_id=app_uuid, chat_id=existing_chat_id, verify_target=True,
        ))
        self.assertEqual(b_mut.status_code, 409)
        self.assertEqual(b_mut.json()['error'], 'target_immutable')

    def test_05_dual_client_concurrent_e2e_and_admin_web_ui(self):
        # Setup Tenant A & Tenant B
        user_a, dev_a, tok_a = self._create_user_and_device('客户甲', 'wx_acct_a')
        user_b, dev_b, tok_b = self._create_user_and_device('客户乙', 'wx_acct_b')
        app_a_uuid, app_a_id, _ = self._create_app(user_a, 'cli_verify_dual_a', '甲机器人')
        app_b_uuid, app_b_id, _ = self._create_app(user_b, 'cli_verify_dual_b', '乙机器人')

        # Existing bot-visible group for Tenant B; created group for Tenant A
        chat_b_id = 'oc_verify_dual_b'
        self.mock.chats[app_b_id] = {
            chat_b_id: dict(chat_id=chat_b_id, name='乙目标群', bot_in_chat=True, members=set(), chat_status='normal')
        }
        self.mock.departments[app_a_id] = {
            '0': dict(children=[], users=[dict(open_id='ou_verify_a1', name='甲同事', en_name='A1', department_ids=['0'])])
        }

        # Admin Web UI flow for Tenant A: contacts + directory + create chat + bind group
        ui_contacts = self._get(f'/admin/users/{user_a}/contacts?app_id={app_a_uuid}&search=1&dir_q=A1')
        self.assertEqual(ui_contacts.status_code, 200)
        self.assertEqual(ui_contacts.headers['content-security-policy'],
                         "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        self.assertNotIn('<script', ui_contacts.text.lower())
        self.assertIn('ou_verify_a1', ui_contacts.text)

        csrf = re.search(r'name="csrf" value="([^"]+)"', ui_contacts.text).group(1)
        # CSRF negative check
        bad_csrf = self.client.post('/admin/contacts/action', data=dict(
            csrf='wrong-csrf', action='create_contact', user_id=user_a,
            request_id=str(uuid.uuid4()), confirmed_name='非法', member_type='internal', notes='',
        ), auth=self.auth)
        self.assertEqual(bad_csrf.status_code, 403)

        # Create internal & external contacts for Tenant A via Web UI POST form
        req_c_a = str(uuid.uuid4())
        r_ui_c = self.client.post('/admin/contacts/action', data=dict(
            csrf=csrf, action='create_contact', user_id=user_a,
            request_id=req_c_a, confirmed_name='甲张三', member_type='internal', notes='内部成员',
        ), auth=self.auth, follow_redirects=False)
        self.assertEqual(r_ui_c.status_code, 303)

        # Link WeChat IDs (shared sender_wxid across tenants!) and Feishu open_id for Tenant A
        self._post(f'/api/admin/users/{user_a}/contacts/{req_c_a}/wechat', dict(
            request_id=str(uuid.uuid4()), wechat_sender_id='wxid_shared_person', source_account='wx_acct_a',
        ))
        self._post(f'/api/admin/users/{user_a}/contacts/{req_c_a}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_a_uuid,
            feishu_open_id='ou_verify_a1', feishu_name='甲同事', source='directory',
        ))
        ext_a = self._post(f'/api/admin/users/{user_a}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='甲外联', member_type='external',
        )).json()
        self._post(f'/api/admin/users/{user_a}/contacts/{ext_a["id"]}/wechat', dict(
            request_id=str(uuid.uuid4()), wechat_sender_id='wxid_ext_a', source_account='wx_acct_a',
        ))

        # Create Group A via Admin Chats Web UI POST form
        ui_chats = self._get(f'/admin/users/{user_a}/chats?app_id={app_a_uuid}')
        self.assertEqual(ui_chats.status_code, 200)
        self.assertNotIn('甲外联', ui_chats.text.split('勾选要批量拉入的内部同事')[1].split('配置微信源群绑定')[0])
        chat_create_req = str(uuid.uuid4())
        r_ui_chat = self.client.post('/admin/chats/action', data=dict(
            csrf=csrf, action='create_chat', user_id=user_a,
            application_id=app_a_uuid, request_id=chat_create_req,
            chat_name='甲项目群', description='Web UI 建群',
            owner_contact_id=req_c_a, contact_ids=[req_c_a], manual_open_ids='',
        ), auth=self.auth, follow_redirects=False)
        self.assertEqual(r_ui_chat.status_code, 303)
        qs = urllib_parse_query(r_ui_chat.headers['location'])
        chat_a_id = qs['selected_chat_id'][0]
        self.assertTrue(chat_a_id.startswith('oc_verify_created_'))

        # Bind Group A via Web UI POST form (with delivery enabled)
        r_ui_bind = self.client.post('/admin/chats/action', data=dict(
            csrf=csrf, action='bind_group', user_id=user_a, request_id=str(uuid.uuid4()),
            device_id=dev_a, talker='room-dual-a@chatroom', application_id=app_a_uuid,
            chat_id=chat_a_id, verify_target='true', enable_delivery='true',
        ), auth=self.auth, follow_redirects=False)
        self.assertEqual(r_ui_bind.status_code, 303)
        bindings_a = self._get(f'/api/admin/users/{user_a}/bindings').json()['bindings']
        stream_a = bindings_a[0]['stream_id']

        # Setup Tenant B contact (different confirmed_name for the SAME wxid_shared_person!) + binding
        c_b = self._post(f'/api/admin/users/{user_b}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='乙王五', member_type='internal',
        )).json()
        self._post(f'/api/admin/users/{user_b}/contacts/{c_b["id"]}/wechat', dict(
            request_id=str(uuid.uuid4()), wechat_sender_id='wxid_shared_person', source_account='wx_acct_b',
        ))
        bind_b = self._post(f'/api/admin/users/{user_b}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_b, talker='room-dual-b@chatroom',
            application_id=app_b_uuid, chat_id=chat_b_id, verify_target=True, enable_delivery=True,
        ))
        self.assertEqual(bind_b.status_code, 200)
        stream_b = bind_b.json()['binding']['stream_id']

        # Concurrent dual-client ingestion
        def send_a():
            r1, _ = self._ingest_text(dev_a, 'wx_acct_a', tok_a, stream_a, 1, 1,
                                      'room-dual-a@chatroom', 'wxid_shared_person', '共同昵称', '来自客户甲内部')
            r2, _ = self._ingest_text(dev_a, 'wx_acct_a', tok_a, stream_a, 2, 2,
                                      'room-dual-a@chatroom', 'wxid_ext_a', '外联昵称', '来自客户甲外部')
            return r1.status_code, r2.status_code

        def send_b():
            r1, _ = self._ingest_text(dev_b, 'wx_acct_b', tok_b, stream_b, 1, 1,
                                      'room-dual-b@chatroom', 'wxid_shared_person', '共同昵称', '来自客户乙内部')
            return r1.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(send_a)
            fb = pool.submit(send_b)
            self.assertEqual(fa.result(), (200, 200))
            self.assertEqual(fb.result(), 200)

        # Deliver all pending jobs across both bindings
        delivery = Delivery(self.store, self._transport())
        delivery.run_once(limit=10)
        delivery.run_once(limit=10)

        msgs_a = [m for m in self.mock.sent_messages if m['app_id'] == app_a_id and m['receive_id'] == chat_a_id]
        msgs_b = [m for m in self.mock.sent_messages if m['app_id'] == app_b_id and m['receive_id'] == chat_b_id]
        self.assertEqual([m['text'] for m in msgs_a], ['甲张三：来自客户甲内部', '甲外联[外部]：来自客户甲外部'])
        self.assertEqual([m['text'] for m in msgs_b], ['乙王五：来自客户乙内部'])
        # Ensure zero cross-tenant messages leaked into wrong chat
        self.assertEqual(len(self.mock.sent_messages), 3)

        # Verify top-level navigation pages and audit render cleanly
        for nav_path in ('/', '/admin/contacts', '/admin/chats', f'/admin/users/{user_a}'):
            page = self._get(nav_path)
            self.assertEqual(page.status_code, 200, nav_path)
            self.assertNotIn('<script', page.text.lower())
            self.assertIn('/admin/contacts', page.text)
            self.assertIn('/admin/chats', page.text)

    def test_06_partial_member_pull_and_extra_ui_forms(self):
        user_id, dev_id, dev_token = self._create_user_and_device('补充表单验证', 'acct_extra')
        app_uuid, app_id, _ = self._create_app(user_id, 'cli_verify_app_extra', '补充应用')

        c1 = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='内1', member_type='internal',
        )).json()
        c2 = self._post(f'/api/admin/users/{user_id}/contacts', dict(
            request_id=str(uuid.uuid4()), confirmed_name='内2', member_type='internal',
        )).json()
        self._post(f'/api/admin/users/{user_id}/contacts/{c1["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_uuid, feishu_open_id='ou_verify_ok_one', source='manual',
        ))
        self._post(f'/api/admin/users/{user_id}/contacts/{c2["id"]}/feishu', dict(
            request_id=str(uuid.uuid4()), application_id=app_uuid, feishu_open_id='ou_verify_bad_two', source='manual',
        ))
        self.mock.invalid_open_ids.add('ou_verify_bad_two')

        # Partial member pull preserves created chat_id and records invalid_id_list
        cr = self._post(f'/api/admin/users/{user_id}/apps/{app_uuid}/chats/create', dict(
            request_id=str(uuid.uuid4()), chat_name='部分拉人测试群', contact_ids=[c1['id'], c2['id']],
        ))
        self.assertEqual(cr.status_code, 200, cr.text)
        cj = cr.json()
        self.assertEqual(cj['status'], 'created')
        self.assertTrue(cj['chat_id'].startswith('oc_verify_created_'))
        self.assertEqual(cj['members_result']['status'], 'partial')
        self.assertEqual(cj['members_result']['invalid_id_list'], ['ou_verify_bad_two'])

        # Web UI: create chat with NO checkboxes checked (zero contact_ids in form)
        ui_chats = self._get(f'/admin/users/{user_id}/chats?app_id={app_uuid}')
        csrf = re.search(r'name="csrf" value="([^"]+)"', ui_chats.text).group(1)
        r_empty = self.client.post('/admin/chats/action', data=dict(
            csrf=csrf, action='create_chat', user_id=user_id,
            application_id=app_uuid, request_id=str(uuid.uuid4()),
            chat_name='纯机器人空群', description='',
            owner_contact_id='', manual_open_ids='ou_verify_manual_extra',
        ), auth=self.auth, follow_redirects=False)
        self.assertEqual(r_empty.status_code, 303)
        qs = urllib_parse_query(r_empty.headers['location'])
        empty_chat_id = qs['selected_chat_id'][0]
        self.assertIn('ou_verify_manual_extra', self.mock.chats[app_id][empty_chat_id]['members'])

        # Web UI: pull_members into existing chat & toggle_delivery
        r_pull = self.client.post('/admin/chats/action', data=dict(
            csrf=csrf, action='pull_members', user_id=user_id,
            application_id=app_uuid, chat_id=empty_chat_id, contact_ids=[c1['id']],
        ), auth=self.auth, follow_redirects=False)
        self.assertEqual(r_pull.status_code, 303)
        self.assertIn('ou_verify_ok_one', self.mock.chats[app_id][empty_chat_id]['members'])

        # Bind without verify_target & ingest pending sender & confirm via Web UI
        b_res = self._post(f'/api/admin/users/{user_id}/bindings', dict(
            request_id=str(uuid.uuid4()), device_id=dev_id, talker='room-extra@chatroom',
            application_id=app_uuid, chat_id=empty_chat_id, verify_target=False, enable_delivery=False,
        ))
        self.assertEqual(b_res.status_code, 200)
        bid = b_res.json()['binding']['id']
        stream_id = b_res.json()['binding']['stream_id']

        tog_on = self._post(f'/api/admin/users/{user_id}/bindings/{bid}/delivery', dict(
            enabled=True, reason='接口开启投递',
        ))
        self.assertEqual(tog_on.status_code, 200)
        self.assertTrue(tog_on.json()['delivery_enabled'])

        r_ing, _ = self._ingest_text(dev_id, 'acct_extra', dev_token, stream_id, 1, 1,
                                     'room-extra@chatroom', 'wxid_extra_pending', '待UI确认昵称', '测试UI待确认')
        self.assertEqual(r_ing.status_code, 200)
        pending = self._get(f'/api/admin/users/{user_id}/pending-senders').json()['pending_senders']
        self.assertEqual(len(pending), 1)

        r_conf = self.client.post('/admin/contacts/action', data=dict(
            csrf=csrf, action='confirm_pending_existing', user_id=user_id,
            pending_id=pending[0]['id'], request_id=str(uuid.uuid4()), contact_id=c1['id'],
        ), auth=self.auth, follow_redirects=False)
        self.assertEqual(r_conf.status_code, 303)
        self.assertEqual(self._get(f'/api/admin/users/{user_id}/pending-senders').json()['pending_senders'], [])
        c1_after = self._get(f'/api/admin/users/{user_id}/contacts/{c1["id"]}').json()
        self.assertEqual([w['wechat_sender_id'] for w in c1_after['wechat_identities']], ['wxid_extra_pending'])


def urllib_parse_query(url: str) -> dict[str, list[str]]:
    import urllib.parse
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)


if __name__ == '__main__':
    unittest.main()
