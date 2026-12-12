"""Owned-app Feishu directory lookup, idempotent group creation, member pull, and group bindings."""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid

from psycopg.types.json import Jsonb

from cloud.applications import Applications
from cloud.contacts import validate_optional_text, valid_open_id
from cloud.delivery import Delivery
from cloud.enrollment import audit, user_row
from cloud.feishu import DeliveryError, Feishu
from cloud.store import StoreError
from w2f_protocol.ingest import ProtocolError, identifier, text

MIGRATION = '''
CREATE TABLE w2f_chat_creations(
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES w2f_users(id),
    application_id uuid NOT NULL REFERENCES w2f_applications(id),
    app_id text NOT NULL,
    chat_name text NOT NULL,
    description text NOT NULL DEFAULT '',
    owner_open_id text,
    member_open_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    member_contact_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    input_digest text NOT NULL,
    status text NOT NULL CHECK (status IN ('creating','created','failed','needs_reconcile','reconciled')),
    chat_id text,
    error_code text,
    missing_scopes jsonb NOT NULL DEFAULT '[]'::jsonb,
    members_result jsonb,
    target_check jsonb,
    actor text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX w2f_chat_creations_user ON w2f_chat_creations(user_id, created_at DESC);

CREATE TABLE w2f_chats_schema(version integer PRIMARY KEY);
INSERT INTO w2f_chats_schema VALUES(1);
'''

_CHAT_ID_RE = re.compile(r'oc_[A-Za-z0-9_]{1,128}')


def migrate(db):
    if not db.execute("SELECT to_regclass('public.w2f_chats_schema') AS name").fetchone()['name']:
        db.execute(MIGRATION)
    elif db.execute('SELECT version FROM w2f_chats_schema').fetchall() != [{'version': 1}]:
        raise StoreError('chats_schema_version', 503)


def valid_chat_id(value):
    if not isinstance(value, str) or not _CHAT_ID_RE.fullmatch(value):
        raise ProtocolError('Invalid Feishu chat_id')
    return value


def _input_digest(payload):
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


class Chats:
    """Multi-tenant owned-app Feishu directory, chat creation, member pull, and binding service."""

    def __init__(self, store, transport_factory=None):
        self.store = store
        self.applications = Applications(store)
        self._transport_factory = transport_factory

    def _transport(self):
        if self._transport_factory is not None:
            return self._transport_factory()
        return Feishu(
            self.store.settings.environment,
            '/run/secrets/feishu_apps',
            os.environ.get('W2F_FEISHU_BASE_URL', 'https://open.feishu.cn'),
            credentials_provider=self.applications.credential,
        )

    def _owned_app(self, db, user_id, application_id, require_enabled=True):
        identifier(application_id)
        user_row(db, user_id, enabled=require_enabled)
        app = db.execute(
            '''SELECT id, user_id, app_id, display_name, enabled, removed
               FROM w2f_applications WHERE id = %s AND user_id = %s''',
            (application_id, user_id),
        ).fetchone()
        if not app:
            raise StoreError('not_found', 404)
        if require_enabled and (not app['enabled'] or app['removed']):
            raise StoreError('application_unavailable', 409)
        return app

    def _resolve_internal_members(
        self,
        db,
        user_id,
        app_id,
        contact_ids=(),
        member_open_ids=(),
        owner_contact_id=None,
        owner_open_id=None,
    ):
        if not isinstance(contact_ids, (list, tuple)) or not isinstance(member_open_ids, (list, tuple)):
            raise ProtocolError('Invalid member lists')
        clean_contact_ids = []
        for cid in contact_ids:
            identifier(cid)
            if cid not in clean_contact_ids:
                clean_contact_ids.append(cid)
        clean_open_ids = []
        for oid in member_open_ids:
            valid_open_id(oid)
            if oid not in clean_open_ids:
                clean_open_ids.append(oid)

        resolved_owner_open_id = None
        if owner_contact_id is not None and owner_contact_id != '':
            identifier(owner_contact_id)
        else:
            owner_contact_id = None
        if owner_open_id is not None and owner_open_id != '':
            valid_open_id(owner_open_id)
            resolved_owner_open_id = owner_open_id

        all_contact_ids = list(clean_contact_ids)
        if owner_contact_id and owner_contact_id not in all_contact_ids:
            all_contact_ids.append(owner_contact_id)

        rejected_external = []
        contact_rows = {}
        for cid in all_contact_ids:
            row = db.execute(
                'SELECT id, user_id, confirmed_name, member_type, archived FROM w2f_contacts WHERE id = %s AND user_id = %s',
                (cid, user_id),
            ).fetchone()
            if not row:
                raise StoreError('not_found', 404)
            if row['archived']:
                raise StoreError('contact_archived', 409)
            if row['member_type'] != 'internal':
                rejected_external.append(str(cid))
            contact_rows[str(cid)] = row

        if rejected_external:
            raise StoreError(
                'external_contact_not_allowed', 409,
                details=dict(
                    rejected_contact_ids=rejected_external,
                    actionable_message='仅内部同事可被拉入飞书群，外部联系人禁止入群。',
                ),
            )

        contact_open_ids = {}
        for cid in all_contact_ids:
            feishu_row = db.execute(
                '''SELECT feishu_open_id FROM w2f_contact_feishu_identities
                   WHERE contact_id = %s AND user_id = %s AND feishu_app_id = %s''',
                (cid, user_id, app_id),
            ).fetchone()
            if not feishu_row:
                raise StoreError(
                    'contact_feishu_unlinked', 409,
                    details=dict(
                        unlinked_contact_id=str(cid),
                        actionable_message='该内部同事尚未关联当前飞书应用的 open_id，请先搜索或手工绑定。',
                    ),
                )
            contact_open_ids[str(cid)] = feishu_row['feishu_open_id']

        if owner_contact_id:
            owner_from_contact = contact_open_ids[owner_contact_id]
            if resolved_owner_open_id and resolved_owner_open_id != owner_from_contact:
                raise ProtocolError('Conflicting owner specification')
            resolved_owner_open_id = owner_from_contact

        merged_open_ids = list(clean_open_ids)
        for cid in clean_contact_ids:
            oid = contact_open_ids[str(cid)]
            if oid not in merged_open_ids:
                merged_open_ids.append(oid)

        open_ids_to_check = list(merged_open_ids)
        if resolved_owner_open_id and resolved_owner_open_id not in open_ids_to_check:
            open_ids_to_check.append(resolved_owner_open_id)
        for oid in open_ids_to_check:
            linked = db.execute(
                '''SELECT c.id, c.member_type, c.archived
                   FROM w2f_contact_feishu_identities f
                   JOIN w2f_contacts c ON c.id = f.contact_id
                   WHERE f.user_id = %s AND f.feishu_app_id = %s AND f.feishu_open_id = %s''',
                (user_id, app_id, oid),
            ).fetchone()
            if linked:
                if linked['archived']:
                    raise StoreError('contact_archived', 409)
                if linked['member_type'] != 'internal':
                    raise StoreError(
                        'external_contact_not_allowed', 409,
                        details=dict(
                            rejected_open_ids=[oid],
                            actionable_message='该 open_id 关联为外部联系人，禁止拉入飞书群。',
                        ),
                    )

        if len(merged_open_ids) > 50:
            raise ProtocolError('Too many initial members (max 50)')

        return sorted(merged_open_ids), sorted(all_contact_ids), resolved_owner_open_id

    def _app_token(self, user_id, application_id):
        with self.store.connection() as db:
            app = self._owned_app(db, user_id, application_id, require_enabled=True)
        transport = self._transport()
        try:
            token = transport.token(app['app_id'], user_id)
        except DeliveryError as error:
            status = 403 if error.outcome == 'failed' else 502
            raise StoreError(error.code, status, details=dict(missing_scopes=list(error.missing_scopes))) from None
        return app, transport, token

    def directory_search(self, user_id, application_id, query='', department_id='0',
                         mobile=None, email=None, limit=50):
        clean_query = validate_optional_text(query, 128)
        clean_dept = validate_optional_text(department_id, 128) or '0'
        clean_mobile = validate_optional_text(mobile, 64) if mobile is not None else None
        clean_email = validate_optional_text(email, 128) if email is not None else None
        if not 1 <= limit <= 100:
            raise ProtocolError('Invalid limit')
        app, transport, token = self._app_token(user_id, application_id)
        try:
            res = transport.directory_search(
                token, query=clean_query, department_id=clean_dept,
                mobile=clean_mobile or None, email=clean_email or None, limit=limit,
            )
        except DeliveryError as error:
            status = 403 if error.outcome == 'failed' else 502
            raise StoreError(error.code, status, details=dict(missing_scopes=list(error.missing_scopes))) from None
        return {**res, 'application_id': str(app['id']), 'app_id': app['app_id']}

    def list_chats(self, user_id, application_id, query='', page_token=None, page_size=20):
        clean_query = validate_optional_text(query, 128)
        clean_page_token = validate_optional_text(page_token, 256) if page_token is not None else None
        if not 1 <= page_size <= 100:
            raise ProtocolError('Invalid page_size')
        app, transport, token = self._app_token(user_id, application_id)
        try:
            res = transport.list_chats(token, query=clean_query, page_token=clean_page_token or None, page_size=page_size)
        except DeliveryError as error:
            status = 403 if error.outcome == 'failed' else 502
            raise StoreError(error.code, status, details=dict(missing_scopes=list(error.missing_scopes))) from None
        return {**res, 'application_id': str(app['id']), 'app_id': app['app_id']}

    def inspect_chat(self, user_id, application_id, chat_id):
        valid_chat_id(chat_id)
        app, transport, token = self._app_token(user_id, application_id)
        try:
            res = transport.inspect_chat(token, chat_id)
        except DeliveryError as error:
            status = 403 if error.outcome == 'failed' else 502
            raise StoreError(error.code, status, details=dict(missing_scopes=list(error.missing_scopes))) from None
        return {**res, 'application_id': str(app['id']), 'app_id': app['app_id']}

    def list_creations(self, user_id, after=None, limit=50):
        if after:
            identifier(after)
        if not 1 <= limit <= 100:
            raise ProtocolError('Invalid page size')
        with self.store.connection() as db:
            user_row(db, user_id)
            rows = db.execute(
                '''SELECT * FROM w2f_chat_creations WHERE user_id = %s '''
                + ('AND (created_at, id) < (SELECT created_at, id FROM w2f_chat_creations WHERE id = %s) ' if after else '')
                + 'ORDER BY created_at DESC, id DESC LIMIT %s',
                (user_id, after, limit + 1) if after else (user_id, limit + 1),
            ).fetchall()
        return dict(
            creations=[dict(r) for r in rows[:limit]],
            next_after=str(rows[limit - 1]['id']) if len(rows) > limit else None,
        )

    def get_creation(self, user_id, creation_id):
        identifier(creation_id)
        with self.store.connection() as db:
            user_row(db, user_id)
            row = db.execute(
                'SELECT * FROM w2f_chat_creations WHERE id = %s AND user_id = %s',
                (creation_id, user_id),
            ).fetchone()
            if not row:
                raise StoreError('not_found', 404)
            return dict(row)

    def create_chat(
        self,
        user_id,
        application_id,
        request_id,
        chat_name,
        description='',
        contact_ids=(),
        member_open_ids=(),
        owner_contact_id=None,
        owner_open_id=None,
        actor='admin',
    ):
        identifier(request_id)
        identifier(application_id)
        if not isinstance(chat_name, str) or '\x00' in chat_name or not 1 <= len(chat_name.strip()) <= 60:
            raise ProtocolError('Invalid chat_name (1-60 chars required)')
        clean_name = chat_name.strip()
        clean_desc = validate_optional_text(description, 256)

        with self.store.connection(write=True) as db:
            app = self._owned_app(db, user_id, application_id, require_enabled=True)
            resolved_open_ids, resolved_contact_ids, resolved_owner = self._resolve_internal_members(
                db, user_id, app['app_id'],
                contact_ids=contact_ids, member_open_ids=member_open_ids,
                owner_contact_id=owner_contact_id, owner_open_id=owner_open_id,
            )
            digest = _input_digest(dict(
                user_id=str(user_id),
                application_id=str(application_id),
                app_id=app['app_id'],
                chat_name=clean_name,
                description=clean_desc,
                owner_open_id=resolved_owner,
                member_open_ids=resolved_open_ids,
                member_contact_ids=resolved_contact_ids,
            ))
            old = db.execute('SELECT * FROM w2f_chat_creations WHERE id = %s', (request_id,)).fetchone()
            if old:
                if str(old['user_id']) != str(user_id) or old['input_digest'] != digest:
                    raise StoreError('chat_creation_conflict', 409)
                return dict(old)
            db.execute(
                '''INSERT INTO w2f_chat_creations(
                       id, user_id, application_id, app_id, chat_name, description,
                       owner_open_id, member_open_ids, member_contact_ids, input_digest,
                       status, actor)
                   VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'creating', %s)''',
                (
                    request_id, user_id, application_id, app['app_id'], clean_name, clean_desc,
                    resolved_owner, Jsonb(resolved_open_ids), Jsonb(resolved_contact_ids), digest, actor,
                ),
            )

        transport = self._transport()
        try:
            token = transport.token(app['app_id'], user_id)
        except DeliveryError as error:
            with self.store.connection(write=True) as db:
                db.execute(
                    '''UPDATE w2f_chat_creations
                       SET status = 'failed', error_code = %s, missing_scopes = %s, updated_at = clock_timestamp()
                       WHERE id = %s''',
                    (error.code, Jsonb(list(error.missing_scopes)), request_id),
                )
                audit(db, user_id, actor, 'chat_creation_failed', request_id, f'建群鉴权失败：{error.code}')
                saved = db.execute('SELECT * FROM w2f_chat_creations WHERE id = %s', (request_id,)).fetchone()
            http_status = 403 if error.outcome == 'failed' else 502
            raise StoreError(
                error.code, http_status,
                details=dict(missing_scopes=list(error.missing_scopes), creation=dict(saved)),
            ) from None

        try:
            created = transport.create_chat(
                token, clean_name, member_open_ids=resolved_open_ids,
                owner_open_id=resolved_owner, description=clean_desc,
            )
        except DeliveryError as error:
            if error.outcome == 'failed':
                with self.store.connection(write=True) as db:
                    db.execute(
                        '''UPDATE w2f_chat_creations
                           SET status = 'failed', error_code = %s, missing_scopes = %s, updated_at = clock_timestamp()
                           WHERE id = %s''',
                        (error.code, Jsonb(list(error.missing_scopes)), request_id),
                    )
                    audit(db, user_id, actor, 'chat_creation_failed', request_id, f'建群被拒绝：{error.code}')
                    saved = db.execute('SELECT * FROM w2f_chat_creations WHERE id = %s', (request_id,)).fetchone()
                raise StoreError(
                    error.code, 403,
                    details=dict(
                        missing_scopes=list(error.missing_scopes),
                        actionable_message='所选应用缺少建群权限或建群请求被拒绝，请检查权限配置。',
                        creation=dict(saved),
                    ),
                ) from None
            with self.store.connection(write=True) as db:
                db.execute(
                    '''UPDATE w2f_chat_creations
                       SET status = 'needs_reconcile', error_code = %s, updated_at = clock_timestamp()
                       WHERE id = %s''',
                    (error.code, request_id),
                )
                audit(db, user_id, actor, 'chat_creation_needs_reconcile', request_id,
                      f'建群结果不确定（{error.code}），等待人工核对，停止自动重复创建')
                saved = db.execute('SELECT * FROM w2f_chat_creations WHERE id = %s', (request_id,)).fetchone()
            return dict(saved)

        chat_id = created['chat_id']
        with self.store.connection(write=True) as db:
            db.execute(
                '''UPDATE w2f_chat_creations
                   SET status = 'created', chat_id = %s, error_code = NULL,
                       missing_scopes = %s, updated_at = clock_timestamp()
                   WHERE id = %s''',
                (chat_id, Jsonb([]), request_id),
            )
            audit(db, user_id, actor, 'chat_created', request_id, f'使用应用 {app["app_id"]} 创建飞书群 {chat_id}')

        if resolved_open_ids:
            try:
                members_result = transport.add_chat_members(token, chat_id, resolved_open_ids)
            except DeliveryError as error:
                members_result = dict(
                    ok=False,
                    status='permission_denied' if error.code == 'permission_denied' else 'failed',
                    error_code=error.code,
                    missing_scopes=list(error.missing_scopes),
                    requested=resolved_open_ids,
                )
        else:
            members_result = dict(ok=True, status='not_requested', requested=[])

        try:
            target_check = transport.inspect_chat(token, chat_id)
        except DeliveryError as error:
            target_check = dict(
                ok=False, status='unavailable', chat_id=chat_id,
                error_code=error.code, missing_scopes=list(error.missing_scopes),
            )

        with self.store.connection(write=True) as db:
            db.execute(
                '''UPDATE w2f_chat_creations
                   SET members_result = %s, target_check = %s, updated_at = clock_timestamp()
                   WHERE id = %s''',
                (Jsonb(members_result), Jsonb(target_check), request_id),
            )
            saved = db.execute('SELECT * FROM w2f_chat_creations WHERE id = %s', (request_id,)).fetchone()
        return dict(saved)

    def reconcile_creation(self, user_id, creation_id, chat_id, reason, actor='admin'):
        identifier(creation_id)
        valid_chat_id(chat_id)
        if not text(reason, 512):
            raise ProtocolError('A reason is required')
        with self.store.connection() as db:
            user_row(db, user_id, enabled=True)
            row = db.execute(
                'SELECT * FROM w2f_chat_creations WHERE id = %s AND user_id = %s',
                (creation_id, user_id),
            ).fetchone()
            if not row:
                raise StoreError('not_found', 404)
            if row['status'] not in {'needs_reconcile', 'creating'}:
                raise StoreError('chat_creation_not_reconcilable', 409)
            self._owned_app(db, user_id, str(row['application_id']), require_enabled=True)

        inspect_res = self.inspect_chat(user_id, str(row['application_id']), chat_id)
        if not inspect_res['ok']:
            status = 403 if inspect_res['status'] == 'permission_denied' else 404 if inspect_res['status'] == 'chat_not_found' else 409
            raise StoreError(inspect_res['status'], status, details=inspect_res)

        with self.store.connection(write=True) as db:
            current = db.execute(
                'SELECT * FROM w2f_chat_creations WHERE id = %s AND user_id = %s',
                (creation_id, user_id),
            ).fetchone()
            if not current:
                raise StoreError('not_found', 404)
            if current['status'] not in {'needs_reconcile', 'creating'}:
                raise StoreError('chat_creation_not_reconcilable', 409)
            db.execute(
                '''UPDATE w2f_chat_creations
                   SET status = 'reconciled', chat_id = %s, target_check = %s,
                       error_code = NULL, updated_at = clock_timestamp()
                   WHERE id = %s AND user_id = %s''',
                (chat_id, Jsonb(inspect_res), creation_id, user_id),
            )
            audit(db, user_id, actor, 'chat_creation_reconciled', creation_id,
                  f'核对确认飞书群 {chat_id}：{reason.strip()}')
            updated = db.execute('SELECT * FROM w2f_chat_creations WHERE id = %s', (creation_id,)).fetchone()
        return dict(updated)

    def pull_members(self, user_id, application_id, chat_id, contact_ids=(), member_open_ids=(), actor='admin'):
        valid_chat_id(chat_id)
        with self.store.connection() as db:
            app = self._owned_app(db, user_id, application_id, require_enabled=True)
            resolved_open_ids, _, _ = self._resolve_internal_members(
                db, user_id, app['app_id'], contact_ids=contact_ids, member_open_ids=member_open_ids,
            )
        if not resolved_open_ids:
            raise ProtocolError('At least one internal member is required')
        _, transport, token = self._app_token(user_id, application_id)
        try:
            result = transport.add_chat_members(token, chat_id, resolved_open_ids)
        except DeliveryError as error:
            http_status = 403 if error.outcome == 'failed' else 502
            raise StoreError(
                error.code, http_status,
                details=dict(
                    missing_scopes=list(error.missing_scopes),
                    actionable_message='拉入群成员失败，请核对应用群成员写权限（im:chat:update / im:chat:members:write_only）。',
                ),
            ) from None
        with self.store.connection(write=True) as db:
            audit(db, user_id, actor, 'chat_members_added', application_id,
                  f'向群 {chat_id} 拉入 {len(resolved_open_ids)} 名内部成员')
        return dict(chat_id=chat_id, application_id=str(application_id), app_id=app['app_id'], **result)

    def list_bindings(self, user_id, after=None, limit=50):
        if after:
            identifier(after)
        if not 1 <= limit <= 100:
            raise ProtocolError('Invalid page size')
        with self.store.connection() as db:
            user_row(db, user_id)
            rows = db.execute(
                '''SELECT b.id, b.device_id, d.source_account, b.stream_id, b.talker,
                          b.enabled, b.delivery_enabled, b.target_app_id, b.target_chat_id,
                          b.pause_reason, b.last_sequence, b.last_local_id,
                          (SELECT count(*) FROM w2f_delivery_jobs j WHERE j.binding_id = b.id AND j.state <> 'sent') AS pending,
                          (SELECT count(*) FROM w2f_delivery_jobs j WHERE j.binding_id = b.id AND j.state = 'unknown') AS unknown
                   FROM w2f_bindings b
                   JOIN w2f_devices d ON d.id = b.device_id
                   WHERE d.user_id = %s '''
                + ('AND b.id > %s ' if after else '')
                + 'ORDER BY b.id LIMIT %s',
                (user_id, after, limit + 1) if after else (user_id, limit + 1),
            ).fetchall()
        return dict(
            bindings=[dict(r) for r in rows[:limit]],
            next_after=str(rows[limit - 1]['id']) if len(rows) > limit else None,
        )

    def bind_group(
        self,
        user_id,
        request_id,
        device_id,
        talker,
        application_id,
        chat_id,
        binding_id=None,
        stream_id=None,
        verify_target=True,
        enable_delivery=False,
        actor='admin',
    ):
        identifier(request_id)
        identifier(device_id)
        identifier(application_id)
        valid_chat_id(chat_id)
        if not text(talker, 256):
            raise ProtocolError('Invalid WeChat talker')
        clean_talker = talker.strip()
        if binding_id:
            identifier(binding_id)
        if stream_id:
            identifier(stream_id)
        if type(verify_target) is not bool or type(enable_delivery) is not bool:
            raise ProtocolError('Invalid boolean flags')

        with self.store.connection() as db:
            app = self._owned_app(db, user_id, application_id, require_enabled=True)
            device = db.execute(
                'SELECT id, user_id, source_account, enabled FROM w2f_devices WHERE id = %s AND user_id = %s',
                (device_id, user_id),
            ).fetchone()
            if not device:
                raise StoreError('not_found', 404)
            if not device['enabled']:
                raise StoreError('authorization_revoked', 403)

        target_check = None
        if verify_target:
            target_check = self.inspect_chat(user_id, application_id, chat_id)
            if not target_check['ok']:
                status = (403 if target_check['status'] == 'permission_denied'
                          else 404 if target_check['status'] == 'chat_not_found' else 409)
                raise StoreError(target_check['status'], status, details=target_check)

        with self.store.connection(write=True) as db:
            app = self._owned_app(db, user_id, application_id, require_enabled=True)
            device = db.execute(
                'SELECT id, user_id, source_account, enabled FROM w2f_devices WHERE id = %s AND user_id = %s',
                (device_id, user_id),
            ).fetchone()
            if not device or not device['enabled']:
                raise StoreError('authorization_revoked', 403)

            existing = None
            if binding_id:
                existing = db.execute(
                    'SELECT * FROM w2f_bindings WHERE id = %s AND device_id = %s',
                    (binding_id, device_id),
                ).fetchone()
                if not existing:
                    raise StoreError('not_found', 404)
                if existing['talker'] != clean_talker:
                    raise StoreError('binding_conflict', 409)
            else:
                existing = db.execute(
                    'SELECT * FROM w2f_bindings WHERE device_id = %s AND talker = %s',
                    (device_id, clean_talker),
                ).fetchone()
                by_req = db.execute('SELECT * FROM w2f_bindings WHERE id = %s', (request_id,)).fetchone()
                if by_req and (not existing or str(by_req['id']) != str(existing['id'])):
                    raise StoreError('binding_conflict', 409)

            if existing:
                if (existing['target_app_id']
                        and (existing['target_app_id'], existing['target_chat_id']) != (app['app_id'], chat_id)):
                    raise StoreError('target_immutable', 409)
                if enable_delivery and existing['pause_reason'] == 'unknown_expired':
                    raise StoreError('reconciliation_required', 409)
                bid = str(existing['id'])
                new_delivery = True if enable_delivery else bool(existing['delivery_enabled'])
                new_pause = None if enable_delivery else existing['pause_reason']
                db.execute(
                    '''UPDATE w2f_bindings
                       SET target_app_id = %s, target_chat_id = %s,
                           delivery_enabled = %s, pause_reason = %s
                       WHERE id = %s''',
                    (app['app_id'], chat_id, new_delivery, new_pause, bid),
                )
            else:
                bid = binding_id or request_id
                sid = stream_id or str(uuid.uuid5(uuid.UUID(bid), 'w2f-stream'))
                if db.execute('SELECT 1 FROM w2f_bindings WHERE stream_id = %s', (sid,)).fetchone():
                    raise StoreError('binding_conflict', 409)
                db.execute(
                    '''INSERT INTO w2f_bindings(
                           id, device_id, stream_id, talker, enabled, delivery_enabled,
                           target_app_id, target_chat_id)
                       VALUES(%s, %s, %s, %s, true, %s, %s, %s)''',
                    (bid, device_id, sid, clean_talker, enable_delivery, app['app_id'], chat_id),
                )
            audit(db, user_id, actor, 'binding_configured', bid,
                  f'绑定微信群 {clean_talker} -> 应用 {app["app_id"]} 飞书群 {chat_id}')
            row = db.execute(
                '''SELECT b.id, b.device_id, d.source_account, b.stream_id, b.talker,
                          b.enabled, b.delivery_enabled, b.target_app_id, b.target_chat_id,
                          b.pause_reason, b.last_sequence, b.last_local_id
                   FROM w2f_bindings b JOIN w2f_devices d ON d.id = b.device_id
                   WHERE b.id = %s''',
                (bid,),
            ).fetchone()
        return dict(binding=dict(row), target_check=target_check)

    def set_binding_delivery(self, user_id, binding_id, enabled, reason, actor='admin'):
        identifier(binding_id)
        if type(enabled) is not bool:
            raise ProtocolError('Invalid enabled flag')
        if not text(reason, 512):
            raise ProtocolError('A reason is required')
        with self.store.connection() as db:
            user_row(db, user_id)
            row = db.execute(
                '''SELECT b.id FROM w2f_bindings b
                   JOIN w2f_devices d ON d.id = b.device_id
                   WHERE b.id = %s AND d.user_id = %s''',
                (binding_id, user_id),
            ).fetchone()
            if not row:
                raise StoreError('not_found', 404)
        delivery = Delivery(self.store)
        status = delivery.resume(binding_id) if enabled else delivery.pause(binding_id)
        with self.store.connection(write=True) as db:
            action = 'binding_delivery_enabled' if enabled else 'binding_delivery_paused'
            audit(db, user_id, actor, action, binding_id, reason.strip())
        return status
