"""Multi-tenant cloud contacts, WeChat/Feishu identity links, and confirmed-name resolution."""
from __future__ import annotations

import re
import uuid

from cloud.enrollment import audit, user_row
from cloud.store import StoreError
from w2f_protocol.ingest import ProtocolError, identifier, text

MIGRATION = '''
CREATE TABLE w2f_contacts(
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES w2f_users(id),
    confirmed_name text NOT NULL,
    member_type text NOT NULL CHECK (member_type IN ('internal','external')),
    notes text NOT NULL DEFAULT '',
    archived boolean NOT NULL DEFAULT false,
    revision bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX w2f_contacts_user ON w2f_contacts(user_id, archived, id);

CREATE TABLE w2f_contact_wechat_identities(
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES w2f_users(id),
    contact_id uuid NOT NULL REFERENCES w2f_contacts(id),
    source_account text NOT NULL DEFAULT '',
    wechat_sender_id text NOT NULL,
    raw_nickname text NOT NULL DEFAULT '',
    talker text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(user_id, source_account, wechat_sender_id)
);
CREATE INDEX w2f_contact_wechat_contact ON w2f_contact_wechat_identities(contact_id);
CREATE INDEX w2f_contact_wechat_lookup ON w2f_contact_wechat_identities(user_id, wechat_sender_id);

CREATE TABLE w2f_contact_feishu_identities(
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES w2f_users(id),
    contact_id uuid NOT NULL REFERENCES w2f_contacts(id),
    application_id uuid NOT NULL REFERENCES w2f_applications(id),
    feishu_app_id text NOT NULL,
    feishu_open_id text NOT NULL,
    feishu_name text NOT NULL DEFAULT '',
    source text NOT NULL DEFAULT 'manual' CHECK (source IN ('directory','manual')),
    verified_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(user_id, feishu_app_id, feishu_open_id),
    UNIQUE(contact_id, feishu_app_id)
);
CREATE INDEX w2f_contact_feishu_contact ON w2f_contact_feishu_identities(contact_id);
CREATE INDEX w2f_contact_feishu_app ON w2f_contact_feishu_identities(user_id, feishu_app_id);

CREATE TABLE w2f_pending_senders(
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES w2f_users(id),
    source_account text NOT NULL DEFAULT '',
    wechat_sender_id text NOT NULL,
    raw_nickname text NOT NULL DEFAULT '',
    last_talker text NOT NULL DEFAULT '',
    binding_id uuid REFERENCES w2f_bindings(id),
    sample_event_id uuid REFERENCES w2f_messages(event_id),
    message_count bigint NOT NULL DEFAULT 1,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','confirmed','ignored')),
    contact_id uuid REFERENCES w2f_contacts(id),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    UNIQUE(user_id, source_account, wechat_sender_id)
);
CREATE INDEX w2f_pending_senders_user ON w2f_pending_senders(user_id, status, last_seen_at DESC);

CREATE TABLE w2f_contacts_schema(version integer PRIMARY KEY);
INSERT INTO w2f_contacts_schema VALUES(1);
'''

_INVALID_SENDER_LITERALS = frozenset({'unknown', '未知', '未知发言人', 'system', 'null', 'none'})
_OPEN_ID_RE = re.compile(r'ou_[A-Za-z0-9_-]{1,128}')


def migrate(db):
    if not db.execute("SELECT to_regclass('public.w2f_contacts_schema') AS name").fetchone()['name']:
        db.execute(MIGRATION)
    elif db.execute('SELECT version FROM w2f_contacts_schema').fetchall() != [{'version': 1}]:
        raise StoreError('contacts_schema_version', 503)


def is_valid_wechat_sender_id(value):
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned or '\x00' in cleaned or len(cleaned.encode('utf-8')) > 256:
        return False
    lowered = cleaned.lower()
    if lowered.startswith('unidentified:') or lowered.endswith('@chatroom') or lowered in _INVALID_SENDER_LITERALS:
        return False
    return True


def extract_wechat_sender_id(message):
    if not isinstance(message, dict):
        return None
    for key in ('sender_wxid', 'wechat_sender_id', 'sender_id'):
        val = message.get(key)
        if is_valid_wechat_sender_id(val):
            return val.strip()
    return None


def valid_open_id(value):
    if not isinstance(value, str) or not _OPEN_ID_RE.fullmatch(value):
        raise ProtocolError('Invalid Feishu open_id')
    return value


def valid_member_type(value):
    if not isinstance(value, str) or value not in {'internal', 'external'}:
        raise ProtocolError('Invalid member_type; expected internal or external')
    return value


def validate_optional_text(value, limit=512):
    if value is None:
        return ''
    if not isinstance(value, str) or '\x00' in value or len(value.encode('utf-8')) > limit:
        raise ProtocolError('Invalid text field')
    return value.strip()


def _safe_short_text(value, limit=256):
    if not isinstance(value, str):
        return ''
    cleaned = value.replace('\x00', '').strip()
    while len(cleaned.encode('utf-8')) > limit:
        cleaned = cleaned[:-1]
    return cleaned


def _active_wechat_mapping(db, user_id, source_account, wechat_sender_id):
    return db.execute(
        '''SELECT w.id AS identity_id, w.contact_id, w.source_account,
                  c.confirmed_name, c.member_type
           FROM w2f_contact_wechat_identities w
           JOIN w2f_contacts c ON c.id = w.contact_id
           WHERE w.user_id = %s AND w.wechat_sender_id = %s AND NOT c.archived
             AND w.source_account IN (%s, '')
           ORDER BY CASE WHEN w.source_account = %s THEN 0 ELSE 1 END
           LIMIT 1''',
        (user_id, wechat_sender_id, source_account, source_account),
    ).fetchone()


def _upsert_pending_sender(db, user_id, source_account, wechat_sender_id, raw_nickname, talker,
                           binding_id=None, event_id=None, increment=True):
    existing = db.execute(
        '''SELECT id, status, binding_id, sample_event_id, contact_id, resolved_at
           FROM w2f_pending_senders
           WHERE user_id = %s AND source_account = %s AND wechat_sender_id = %s''',
        (user_id, source_account, wechat_sender_id),
    ).fetchone()
    if existing:
        should_inc = increment and (event_id is None or str(existing['sample_event_id']) != str(event_id))
        reopen = existing['status'] == 'confirmed'
        new_status = 'pending' if reopen else existing['status']
        next_binding_id = binding_id if binding_id is not None else existing['binding_id']
        next_event_id = event_id if event_id is not None else existing['sample_event_id']
        next_contact_id = None if reopen else existing['contact_id']
        next_resolved_at = None if reopen else existing['resolved_at']
        db.execute(
            '''UPDATE w2f_pending_senders
               SET raw_nickname = CASE WHEN %s <> '' THEN %s ELSE raw_nickname END,
                   last_talker = CASE WHEN %s <> '' THEN %s ELSE last_talker END,
                   binding_id = %s,
                   sample_event_id = %s,
                   last_seen_at = clock_timestamp(),
                   message_count = message_count + %s,
                   status = %s,
                   contact_id = %s,
                   resolved_at = %s
               WHERE id = %s''',
            (
                raw_nickname, raw_nickname,
                talker, talker,
                next_binding_id, next_event_id,
                1 if should_inc else 0,
                new_status,
                next_contact_id, next_resolved_at,
                existing['id'],
            ),
        )
    else:
        db.execute(
            '''INSERT INTO w2f_pending_senders(
                   id, user_id, source_account, wechat_sender_id, raw_nickname,
                   last_talker, binding_id, sample_event_id, message_count, status)
               VALUES(%s, %s, %s, %s, %s, %s, %s, %s, 1, 'pending')''',
            (uuid.uuid4(), user_id, source_account, wechat_sender_id, raw_nickname,
             talker, binding_id, event_id),
        )


def record_ingested_sender(db, user_id, source_account, binding_id, event_id, message):
    """Record or refresh sender identity state on new message ingestion."""
    if not db.execute("SELECT to_regclass('public.w2f_pending_senders') AS name").fetchone()['name']:
        return
    wechat_sender_id = extract_wechat_sender_id(message)
    if not wechat_sender_id:
        return
    raw_nickname = _safe_short_text(message.get('sender') or '')
    talker = _safe_short_text(message.get('talker') or '')
    source_acct = _safe_short_text(source_account or '')
    mapped = _active_wechat_mapping(db, user_id, source_acct, wechat_sender_id)
    if mapped:
        db.execute(
            '''UPDATE w2f_contact_wechat_identities
               SET raw_nickname = CASE WHEN %s <> '' THEN %s ELSE raw_nickname END,
                   talker = CASE WHEN %s <> '' THEN %s ELSE talker END,
                   updated_at = clock_timestamp()
               WHERE id = %s''',
            (raw_nickname, raw_nickname, talker, talker, mapped['identity_id']),
        )
        return
    _upsert_pending_sender(
        db, user_id, source_acct, wechat_sender_id, raw_nickname, talker,
        binding_id=binding_id, event_id=event_id, increment=True,
    )


def resolve_sender_for_delivery(db, user_id, source_account, message, binding_id=None, event_id=None):
    """Resolve the display sender name for a binding owner at delivery-part creation time."""
    raw_nickname = _safe_short_text(message.get('sender') or '') or '未知发言人'
    if not db.execute("SELECT to_regclass('public.w2f_contacts') AS name").fetchone()['name']:
        return raw_nickname
    wechat_sender_id = extract_wechat_sender_id(message)
    if not wechat_sender_id:
        return raw_nickname
    source_acct = _safe_short_text(source_account or '')
    mapped = _active_wechat_mapping(db, user_id, source_acct, wechat_sender_id)
    if mapped:
        confirmed = str(mapped['confirmed_name'])
        if mapped['member_type'] == 'external':
            return _safe_short_text(f'{confirmed}[外部]')
        return _safe_short_text(confirmed)
    if db.execute("SELECT to_regclass('public.w2f_pending_senders') AS name").fetchone()['name']:
        talker = _safe_short_text(message.get('talker') or '')
        _upsert_pending_sender(
            db, user_id, source_acct, wechat_sender_id,
            _safe_short_text(message.get('sender') or ''), talker,
            binding_id=binding_id, event_id=event_id, increment=True,
        )
    return raw_nickname


def resolve_sender_name_readonly(db, user_id, source_account, sender_wxid, raw_nickname):
    """Resolve confirmed display name without creating pending_senders rows (for quote fallbacks)."""
    clean_nick = _safe_short_text(raw_nickname or '') or '未知发言人'
    if not db.execute("SELECT to_regclass('public.w2f_contacts') AS name").fetchone()['name']:
        return clean_nick
    if not is_valid_wechat_sender_id(sender_wxid):
        return clean_nick
    mapped = _active_wechat_mapping(db, user_id, _safe_short_text(source_account or ''), sender_wxid.strip())
    if not mapped:
        return clean_nick
    confirmed = str(mapped['confirmed_name'])
    if mapped['member_type'] == 'external':
        return _safe_short_text(f'{confirmed}[外部]')
    return _safe_short_text(confirmed)


class Contacts:
    """Per-user contacts, WeChat/Feishu identity mappings, and pending sender queue."""

    def __init__(self, store):
        self.store = store

    def _contact_row(self, db, user_id, contact_id):
        identifier(contact_id)
        row = db.execute(
            '''SELECT id, user_id, confirmed_name, member_type, notes, archived, revision, created_at, updated_at
               FROM w2f_contacts WHERE id = %s AND user_id = %s''',
            (contact_id, user_id),
        ).fetchone()
        if not row:
            raise StoreError('not_found', 404)
        return row

    def _enrich_contacts(self, db, user_id, rows):
        if not rows:
            return []
        result = []
        by_id = {}
        for r in rows:
            item = dict(r)
            item['wechat_identities'] = []
            item['feishu_identities'] = []
            result.append(item)
            by_id[str(r['id'])] = item
        wechat_rows = db.execute(
            '''SELECT id, user_id, contact_id, source_account, wechat_sender_id,
                      raw_nickname, talker, created_at, updated_at
               FROM w2f_contact_wechat_identities
               WHERE user_id = %s ORDER BY created_at, id''',
            (user_id,),
        ).fetchall()
        for w in wechat_rows:
            target = by_id.get(str(w['contact_id']))
            if target is not None:
                target['wechat_identities'].append(dict(w))
        feishu_rows = db.execute(
            '''SELECT id, user_id, contact_id, application_id, feishu_app_id,
                      feishu_open_id, feishu_name, source, verified_at, created_at
               FROM w2f_contact_feishu_identities
               WHERE user_id = %s ORDER BY created_at, id''',
            (user_id,),
        ).fetchall()
        for f in feishu_rows:
            target = by_id.get(str(f['contact_id']))
            if target is not None:
                target['feishu_identities'].append(dict(f))
        return result

    def _get_enriched(self, db, user_id, contact_id):
        row = self._contact_row(db, user_id, contact_id)
        return self._enrich_contacts(db, user_id, [row])[0]

    def get(self, user_id, contact_id):
        with self.store.connection() as db:
            user_row(db, user_id)
            return self._get_enriched(db, user_id, contact_id)

    def list(self, user_id, member_type=None, include_archived=False, query=None, after=None, limit=50):
        if after:
            identifier(after)
        if not 1 <= limit <= 100:
            raise ProtocolError('Invalid page size')
        if member_type is not None:
            valid_member_type(member_type)
        q = validate_optional_text(query, 128) if query is not None else ''
        with self.store.connection() as db:
            user_row(db, user_id)
            clauses = ['user_id = %s']
            params = [user_id]
            if not include_archived:
                clauses.append('NOT archived')
            if member_type is not None:
                clauses.append('member_type = %s')
                params.append(member_type)
            if q:
                clauses.append('(LOWER(confirmed_name) LIKE %s OR LOWER(notes) LIKE %s)')
                like_q = '%' + q.lower() + '%'
                params.extend([like_q, like_q])
            if after:
                clauses.append('id > %s')
                params.append(after)
            params.append(limit + 1)
            sql = ('SELECT id, user_id, confirmed_name, member_type, notes, archived, revision, '
                   'created_at, updated_at FROM w2f_contacts WHERE ' + ' AND '.join(clauses)
                   + ' ORDER BY id LIMIT %s')
            rows = db.execute(sql, tuple(params)).fetchall()
            contacts = self._enrich_contacts(db, user_id, rows[:limit])
        return dict(
            contacts=contacts,
            next_after=str(rows[limit - 1]['id']) if len(rows) > limit else None,
        )

    def create(self, user_id, request_id, confirmed_name, member_type, notes='', actor='admin'):
        identifier(request_id)
        if not text(confirmed_name, 128):
            raise ProtocolError('Invalid confirmed_name')
        valid_member_type(member_type)
        clean_name = confirmed_name.strip()
        clean_notes = validate_optional_text(notes, 512)
        with self.store.connection(write=True) as db:
            user_row(db, user_id, enabled=True)
            old = db.execute('SELECT * FROM w2f_contacts WHERE id = %s', (request_id,)).fetchone()
            if old:
                same = (str(old['user_id']) == str(user_id)
                        and old['confirmed_name'] == clean_name
                        and old['member_type'] == member_type
                        and old['notes'] == clean_notes
                        and not old['archived'])
                if not same:
                    raise StoreError('contact_conflict', 409)
            else:
                db.execute(
                    '''INSERT INTO w2f_contacts(id, user_id, confirmed_name, member_type, notes)
                       VALUES(%s, %s, %s, %s, %s)''',
                    (request_id, user_id, clean_name, member_type, clean_notes),
                )
                label = '内部' if member_type == 'internal' else '外部'
                audit(db, user_id, actor, 'contact_created', request_id, f'新建联系人：{clean_name}（{label}）')
            return self._get_enriched(db, user_id, request_id)

    def update(self, user_id, contact_id, expected_revision, confirmed_name, member_type, notes='', actor='admin'):
        identifier(contact_id)
        if type(expected_revision) is not int or expected_revision < 1:
            raise ProtocolError('Invalid expected_revision')
        if not text(confirmed_name, 128):
            raise ProtocolError('Invalid confirmed_name')
        valid_member_type(member_type)
        clean_name = confirmed_name.strip()
        clean_notes = validate_optional_text(notes, 512)
        with self.store.connection(write=True) as db:
            user_row(db, user_id, enabled=True)
            current = self._contact_row(db, user_id, contact_id)
            if current['archived']:
                raise StoreError('contact_archived', 409)
            if current['revision'] != expected_revision:
                raise StoreError('contact_changed', 409)
            cleared_feishu = False
            if current['member_type'] == 'internal' and member_type == 'external':
                removed = db.execute(
                    'DELETE FROM w2f_contact_feishu_identities WHERE contact_id = %s AND user_id = %s RETURNING id',
                    (contact_id, user_id),
                ).fetchall()
                cleared_feishu = bool(removed)
            db.execute(
                '''UPDATE w2f_contacts
                   SET confirmed_name = %s, member_type = %s, notes = %s,
                       revision = revision + 1, updated_at = clock_timestamp()
                   WHERE id = %s AND user_id = %s''',
                (clean_name, member_type, clean_notes, contact_id, user_id),
            )
            label = '内部' if member_type == 'internal' else '外部'
            detail = f'更新联系人：{clean_name}（{label}）'
            if cleared_feishu:
                detail += '，并解绑已关联飞书身份'
            audit(db, user_id, actor, 'contact_updated', contact_id, detail)
            return self._get_enriched(db, user_id, contact_id)

    def archive(self, user_id, contact_id, expected_revision, archived, reason, actor='admin'):
        identifier(contact_id)
        if type(expected_revision) is not int or expected_revision < 1 or type(archived) is not bool:
            raise ProtocolError('Invalid archive parameters')
        if not text(reason, 512):
            raise ProtocolError('A reason is required')
        with self.store.connection(write=True) as db:
            user_row(db, user_id, enabled=not archived)
            current = self._contact_row(db, user_id, contact_id)
            if current['revision'] != expected_revision:
                raise StoreError('contact_changed', 409)
            if current['archived'] != archived:
                db.execute(
                    '''UPDATE w2f_contacts
                       SET archived = %s, revision = revision + 1, updated_at = clock_timestamp()
                       WHERE id = %s AND user_id = %s''',
                    (archived, contact_id, user_id),
                )
                action = 'contact_archived' if archived else 'contact_restored'
                audit(db, user_id, actor, action, contact_id, reason.strip())
            return self._get_enriched(db, user_id, contact_id)

    def _link_wechat_in_tx(self, db, user_id, contact_id, request_id, wechat_sender_id,
                           raw_nickname, talker, source_account, actor):
        by_id = db.execute('SELECT * FROM w2f_contact_wechat_identities WHERE id = %s', (request_id,)).fetchone()
        if by_id:
            same = (str(by_id['user_id']) == str(user_id)
                    and str(by_id['contact_id']) == str(contact_id)
                    and by_id['source_account'] == source_account
                    and by_id['wechat_sender_id'] == wechat_sender_id)
            if not same:
                raise StoreError('wechat_identity_conflict', 409)
            row = by_id
        else:
            existing = db.execute(
                '''SELECT * FROM w2f_contact_wechat_identities
                   WHERE user_id = %s AND source_account = %s AND wechat_sender_id = %s''',
                (user_id, source_account, wechat_sender_id),
            ).fetchone()
            if existing:
                if str(existing['contact_id']) != str(contact_id):
                    raise StoreError('wechat_identity_conflict', 409)
                db.execute(
                    '''UPDATE w2f_contact_wechat_identities
                       SET raw_nickname = CASE WHEN %s <> '' THEN %s ELSE raw_nickname END,
                           talker = CASE WHEN %s <> '' THEN %s ELSE talker END,
                           updated_at = clock_timestamp()
                       WHERE id = %s''',
                    (raw_nickname, raw_nickname, talker, talker, existing['id']),
                )
                row = db.execute('SELECT * FROM w2f_contact_wechat_identities WHERE id = %s',
                                 (existing['id'],)).fetchone()
            else:
                row = db.execute(
                    '''INSERT INTO w2f_contact_wechat_identities(
                           id, user_id, contact_id, source_account, wechat_sender_id, raw_nickname, talker)
                       VALUES(%s, %s, %s, %s, %s, %s, %s) RETURNING *''',
                    (request_id, user_id, contact_id, source_account, wechat_sender_id, raw_nickname, talker),
                ).fetchone()
                audit(db, user_id, actor, 'contact_wechat_linked', contact_id,
                      f'关联微信发言人标识：{wechat_sender_id}')
        if source_account == '':
            db.execute(
                '''UPDATE w2f_pending_senders
                   SET status = 'confirmed', contact_id = %s, resolved_at = clock_timestamp()
                   WHERE user_id = %s AND wechat_sender_id = %s AND status = 'pending' ''',
                (contact_id, user_id, wechat_sender_id),
            )
        else:
            db.execute(
                '''UPDATE w2f_pending_senders
                   SET status = 'confirmed', contact_id = %s, resolved_at = clock_timestamp()
                   WHERE user_id = %s AND source_account = %s AND wechat_sender_id = %s
                     AND status IN ('pending', 'confirmed')''',
                (contact_id, user_id, source_account, wechat_sender_id),
            )
        return dict(row)

    def link_wechat_identity(self, user_id, contact_id, request_id, wechat_sender_id,
                             raw_nickname='', talker='', source_account='', actor='admin'):
        identifier(contact_id)
        identifier(request_id)
        if not is_valid_wechat_sender_id(wechat_sender_id):
            raise ProtocolError('Invalid wechat_sender_id')
        clean_wx = wechat_sender_id.strip()
        clean_nick = validate_optional_text(raw_nickname, 256)
        clean_talker = validate_optional_text(talker, 256)
        clean_acct = validate_optional_text(source_account, 256)
        with self.store.connection(write=True) as db:
            user_row(db, user_id, enabled=True)
            contact = self._contact_row(db, user_id, contact_id)
            if contact['archived']:
                raise StoreError('contact_archived', 409)
            return self._link_wechat_in_tx(
                db, user_id, contact_id, request_id, clean_wx,
                clean_nick, clean_talker, clean_acct, actor,
            )

    def unlink_wechat_identity(self, user_id, contact_id, identity_id, reason, actor='admin'):
        identifier(contact_id)
        identifier(identity_id)
        if not text(reason, 512):
            raise ProtocolError('A reason is required')
        with self.store.connection(write=True) as db:
            user_row(db, user_id)
            row = db.execute(
                '''SELECT id, wechat_sender_id FROM w2f_contact_wechat_identities
                   WHERE id = %s AND contact_id = %s AND user_id = %s''',
                (identity_id, contact_id, user_id),
            ).fetchone()
            if not row:
                raise StoreError('not_found', 404)
            db.execute('DELETE FROM w2f_contact_wechat_identities WHERE id = %s AND user_id = %s',
                       (identity_id, user_id))
            audit(db, user_id, actor, 'contact_wechat_unlinked', contact_id,
                  f'解绑微信身份 {row["wechat_sender_id"]}：{reason.strip()}')
        return dict(id=identity_id, contact_id=contact_id, unlinked=True)

    def link_feishu_identity(self, user_id, contact_id, request_id, application_id,
                             feishu_open_id, feishu_name='', source='manual', actor='admin'):
        identifier(contact_id)
        identifier(request_id)
        identifier(application_id)
        valid_open_id(feishu_open_id)
        clean_name = validate_optional_text(feishu_name, 128)
        if not isinstance(source, str) or source not in {'directory', 'manual'}:
            raise ProtocolError('Invalid source; expected directory or manual')
        with self.store.connection(write=True) as db:
            user_row(db, user_id, enabled=True)
            contact = self._contact_row(db, user_id, contact_id)
            if contact['archived']:
                raise StoreError('contact_archived', 409)
            if contact['member_type'] != 'internal':
                raise StoreError('external_contact_not_allowed', 409)
            app = db.execute(
                'SELECT id, user_id, app_id, enabled, removed FROM w2f_applications WHERE id = %s AND user_id = %s',
                (application_id, user_id),
            ).fetchone()
            if not app:
                raise StoreError('not_found', 404)
            if app['removed']:
                raise StoreError('application_removed', 409)
            app_id = app['app_id']

            by_id = db.execute('SELECT * FROM w2f_contact_feishu_identities WHERE id = %s', (request_id,)).fetchone()
            if by_id:
                same = (str(by_id['user_id']) == str(user_id)
                        and str(by_id['contact_id']) == str(contact_id)
                        and by_id['feishu_app_id'] == app_id
                        and by_id['feishu_open_id'] == feishu_open_id)
                if not same:
                    raise StoreError('feishu_identity_conflict', 409)
                return dict(by_id)

            by_open_id = db.execute(
                '''SELECT * FROM w2f_contact_feishu_identities
                   WHERE user_id = %s AND feishu_app_id = %s AND feishu_open_id = %s''',
                (user_id, app_id, feishu_open_id),
            ).fetchone()
            if by_open_id and str(by_open_id['contact_id']) != str(contact_id):
                raise StoreError('feishu_identity_conflict', 409)

            by_contact = db.execute(
                '''SELECT * FROM w2f_contact_feishu_identities
                   WHERE contact_id = %s AND feishu_app_id = %s''',
                (contact_id, app_id),
            ).fetchone()
            if by_contact:
                if by_contact['feishu_open_id'] != feishu_open_id:
                    raise StoreError('feishu_identity_conflict', 409)
                db.execute(
                    '''UPDATE w2f_contact_feishu_identities
                       SET feishu_name = CASE WHEN %s <> '' THEN %s ELSE feishu_name END,
                           source = %s,
                           verified_at = clock_timestamp()
                       WHERE id = %s''',
                    (clean_name, clean_name, source, by_contact['id']),
                )
                row = db.execute('SELECT * FROM w2f_contact_feishu_identities WHERE id = %s',
                                 (by_contact['id'],)).fetchone()
                return dict(row)

            row = db.execute(
                '''INSERT INTO w2f_contact_feishu_identities(
                       id, user_id, contact_id, application_id, feishu_app_id,
                       feishu_open_id, feishu_name, source)
                   VALUES(%s, %s, %s, %s, %s, %s, %s, %s) RETURNING *''',
                (request_id, user_id, contact_id, application_id, app_id,
                 feishu_open_id, clean_name, source),
            ).fetchone()
            audit(db, user_id, actor, 'contact_feishu_linked', contact_id,
                  f'关联应用 {app_id} 飞书同事 {feishu_open_id}（{source}）')
            return dict(row)

    def unlink_feishu_identity(self, user_id, contact_id, identity_id, reason, actor='admin'):
        identifier(contact_id)
        identifier(identity_id)
        if not text(reason, 512):
            raise ProtocolError('A reason is required')
        with self.store.connection(write=True) as db:
            user_row(db, user_id)
            row = db.execute(
                '''SELECT id, feishu_app_id, feishu_open_id FROM w2f_contact_feishu_identities
                   WHERE id = %s AND contact_id = %s AND user_id = %s''',
                (identity_id, contact_id, user_id),
            ).fetchone()
            if not row:
                raise StoreError('not_found', 404)
            db.execute('DELETE FROM w2f_contact_feishu_identities WHERE id = %s AND user_id = %s',
                       (identity_id, user_id))
            audit(db, user_id, actor, 'contact_feishu_unlinked', contact_id,
                  f'解绑飞书同事 {row["feishu_open_id"]}：{reason.strip()}')
        return dict(id=identity_id, contact_id=contact_id, unlinked=True)

    def list_pending_senders(self, user_id, status='pending', after=None, limit=50):
        if status not in {'pending', 'confirmed', 'ignored', 'all'}:
            raise ProtocolError('Invalid pending sender status')
        if after:
            identifier(after)
        if not 1 <= limit <= 100:
            raise ProtocolError('Invalid page size')
        with self.store.connection() as db:
            user_row(db, user_id)
            clauses = ['user_id = %s']
            params = [user_id]
            if status != 'all':
                clauses.append('status = %s')
                params.append(status)
            if after:
                clauses.append('id > %s')
                params.append(after)
            params.append(limit + 1)
            rows = db.execute(
                '''SELECT id, user_id, source_account, wechat_sender_id, raw_nickname,
                          last_talker, binding_id, sample_event_id, message_count, status,
                          contact_id, first_seen_at, last_seen_at, resolved_at
                   FROM w2f_pending_senders WHERE ''' + ' AND '.join(clauses) + ' ORDER BY id LIMIT %s',
                tuple(params),
            ).fetchall()
        return dict(
            pending_senders=[dict(r) for r in rows[:limit]],
            next_after=str(rows[limit - 1]['id']) if len(rows) > limit else None,
        )

    def confirm_pending_sender(self, user_id, pending_id, request_id, contact_id=None,
                               confirmed_name=None, member_type=None, notes='', actor='admin'):
        identifier(pending_id)
        identifier(request_id)
        if contact_id is not None and contact_id != '':
            identifier(contact_id)
            creating_new = False
        else:
            if not text(confirmed_name, 128):
                raise ProtocolError('Invalid confirmed_name')
            valid_member_type(member_type)
            creating_new = True
        clean_notes = validate_optional_text(notes, 512)
        with self.store.connection(write=True) as db:
            user_row(db, user_id, enabled=True)
            pending = db.execute(
                'SELECT * FROM w2f_pending_senders WHERE id = %s AND user_id = %s',
                (pending_id, user_id),
            ).fetchone()
            if not pending:
                raise StoreError('not_found', 404)
            if creating_new:
                clean_name = confirmed_name.strip()
                old = db.execute('SELECT * FROM w2f_contacts WHERE id = %s', (request_id,)).fetchone()
                if old:
                    same = (str(old['user_id']) == str(user_id)
                            and old['confirmed_name'] == clean_name
                            and old['member_type'] == member_type
                            and old['notes'] == clean_notes
                            and not old['archived'])
                    if not same:
                        raise StoreError('contact_conflict', 409)
                else:
                    db.execute(
                        '''INSERT INTO w2f_contacts(id, user_id, confirmed_name, member_type, notes)
                           VALUES(%s, %s, %s, %s, %s)''',
                        (request_id, user_id, clean_name, member_type, clean_notes),
                    )
                    label = '内部' if member_type == 'internal' else '外部'
                    audit(db, user_id, actor, 'contact_created', request_id,
                          f'从待确认发言人新建联系人：{clean_name}（{label}）')
                target_contact_id = request_id
            else:
                existing_contact = self._contact_row(db, user_id, contact_id)
                if existing_contact['archived']:
                    raise StoreError('contact_archived', 409)
                target_contact_id = contact_id

            link_request_id = str(uuid.uuid5(uuid.UUID(request_id), 'wechat-link'))
            identity = self._link_wechat_in_tx(
                db, user_id, target_contact_id, link_request_id,
                pending['wechat_sender_id'], pending['raw_nickname'],
                pending['last_talker'], pending['source_account'], actor,
            )
            db.execute(
                '''UPDATE w2f_pending_senders
                   SET status = 'confirmed', contact_id = %s, resolved_at = clock_timestamp()
                   WHERE id = %s AND user_id = %s''',
                (target_contact_id, pending_id, user_id),
            )
            audit(db, user_id, actor, 'pending_sender_confirmed', pending_id,
                  f'确认待处理发言人 {pending["wechat_sender_id"]}')
            updated_pending = db.execute('SELECT * FROM w2f_pending_senders WHERE id = %s', (pending_id,)).fetchone()
            contact = self._get_enriched(db, user_id, target_contact_id)
        return dict(pending_sender=dict(updated_pending), contact=contact, wechat_identity=identity)

    def ignore_pending_sender(self, user_id, pending_id, reason, actor='admin'):
        identifier(pending_id)
        if not text(reason, 512):
            raise ProtocolError('A reason is required')
        with self.store.connection(write=True) as db:
            user_row(db, user_id)
            pending = db.execute(
                'SELECT * FROM w2f_pending_senders WHERE id = %s AND user_id = %s',
                (pending_id, user_id),
            ).fetchone()
            if not pending:
                raise StoreError('not_found', 404)
            db.execute(
                '''UPDATE w2f_pending_senders
                   SET status = 'ignored', resolved_at = clock_timestamp()
                   WHERE id = %s AND user_id = %s''',
                (pending_id, user_id),
            )
            audit(db, user_id, actor, 'pending_sender_ignored', pending_id,
                  f'忽略待确认发言人 {pending["wechat_sender_id"]}：{reason.strip()}')
            row = db.execute('SELECT * FROM w2f_pending_senders WHERE id = %s', (pending_id,)).fetchone()
        return dict(row)
