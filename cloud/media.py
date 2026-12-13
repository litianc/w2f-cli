"""Tenant-scoped cloud media attachment storage, repair jobs, and archive queries."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import uuid

from cloud.enrollment import user_row
from cloud.store import StoreError
from w2f_protocol.ingest import VERSION, ProtocolError, identifier
from w2f_protocol.media import MAX_MEDIA_BYTES, classify_event_type, safe_filename

MIGRATION = '''
CREATE TABLE w2f_media_attachments(
    media_id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES w2f_users(id),
    binding_id uuid NOT NULL REFERENCES w2f_bindings(id),
    event_id uuid NOT NULL REFERENCES w2f_messages(event_id),
    part_index integer NOT NULL,
    kind text NOT NULL CHECK (kind IN ('image','file','video','audio','sticker')),
    filename text NOT NULL DEFAULT '',
    content_type text NOT NULL DEFAULT 'application/octet-stream',
    byte_size bigint NOT NULL DEFAULT 0,
    sha256 text NOT NULL DEFAULT '',
    thumbnail_only boolean NOT NULL DEFAULT false,
    status text NOT NULL CHECK (status IN ('awaiting_upload','stored','missing','too_large','failed')),
    reason text NOT NULL DEFAULT '',
    storage_relpath text NOT NULL DEFAULT '',
    feishu_resource_key text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    uploaded_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(event_id, part_index)
);
CREATE INDEX w2f_media_attachments_user ON w2f_media_attachments(user_id, created_at DESC);
CREATE INDEX w2f_media_attachments_event ON w2f_media_attachments(event_id, part_index);
CREATE INDEX w2f_media_attachments_sha ON w2f_media_attachments(user_id, sha256);

CREATE TABLE w2f_media_jobs(
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES w2f_users(id),
    binding_id uuid NOT NULL REFERENCES w2f_bindings(id),
    event_id uuid NOT NULL REFERENCES w2f_messages(event_id),
    media_id uuid REFERENCES w2f_media_attachments(media_id),
    part_index integer NOT NULL DEFAULT 0,
    kind text NOT NULL,
    status text NOT NULL CHECK (status IN ('pending','placeholder','resolved','failed')),
    reason text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(event_id, part_index)
);
CREATE INDEX w2f_media_jobs_user ON w2f_media_jobs(user_id, status, created_at DESC);

CREATE TABLE w2f_message_refs(
    event_id uuid PRIMARY KEY REFERENCES w2f_messages(event_id),
    user_id uuid NOT NULL REFERENCES w2f_users(id),
    binding_id uuid NOT NULL REFERENCES w2f_bindings(id),
    local_id bigint NOT NULL,
    server_id text NOT NULL DEFAULT '',
    event_type text NOT NULL DEFAULT 'text',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX w2f_message_refs_server ON w2f_message_refs(binding_id, server_id);
CREATE INDEX w2f_message_refs_local ON w2f_message_refs(binding_id, local_id);

CREATE TABLE w2f_media_schema(version integer PRIMARY KEY);
INSERT INTO w2f_media_schema VALUES(1);
'''

_HEX64_RE = re.compile(r'[0-9a-f]{64}')
_PUBLIC_MEDIA_COLS = (
    'media_id, user_id, binding_id, event_id, part_index, kind, filename, '
    'content_type, byte_size, sha256, thumbnail_only, status, reason, '
    'feishu_resource_key, created_at, uploaded_at, updated_at'
)


def migrate(db):
    if not db.execute("SELECT to_regclass('public.w2f_media_schema') AS name").fetchone()['name']:
        db.execute(MIGRATION)
    elif db.execute('SELECT version FROM w2f_media_schema').fetchall() != [{'version': 1}]:
        raise StoreError('media_schema_version', 503)


def media_schema_ready(db):
    return bool(db.execute("SELECT to_regclass('public.w2f_media_schema') AS name").fetchone()['name'])


def get_max_media_bytes():
    override = os.environ.get('W2F_MAX_MEDIA_BYTES', '').strip()
    if override.isdigit():
        return max(1024, min(100 * 1024 * 1024, int(override)))
    return MAX_MEDIA_BYTES


def get_media_root(settings):
    configured = os.environ.get('W2F_MEDIA_DIR', '').strip()
    if configured:
        root = Path(configured).expanduser()
        if not root.is_absolute() or root.is_symlink() or root.resolve() in {Path('/'), Path.home()}:
            raise StoreError('media_storage_invalid', 500)
        resolved = root.resolve()
    else:
        resolved = (settings.data_dir / 'media').resolve()
    if resolved.is_symlink():
        raise StoreError('media_storage_invalid', 500)
    resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    return resolved


def _safe_blob_path(root: Path, user_id: str, relpath: str) -> Path:
    uid = str(user_id)
    identifier(uid)
    if not isinstance(relpath, str) or not re.fullmatch(rf'{re.escape(uid)}/[0-9a-f]{{2}}/[0-9a-f]{{64}}', relpath):
        raise StoreError('invalid_media_path', 403)
    tenant_root = root / uid
    if tenant_root.is_symlink():
        raise StoreError('invalid_media_path', 403)
    shard_dir = tenant_root / relpath.split('/')[1]
    if shard_dir.is_symlink():
        raise StoreError('invalid_media_path', 403)
    target = root / relpath
    if target.is_symlink():
        raise StoreError('invalid_media_path', 403)
    resolved_tenant = tenant_root.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_tenant) or resolved_target.parent.parent != resolved_tenant:
        raise StoreError('invalid_media_path', 403)
    return resolved_target


def write_blob(root: Path, user_id: str, sha256_hex: str, data: bytes) -> str:
    uid = str(user_id)
    identifier(uid)
    if not isinstance(sha256_hex, str) or not _HEX64_RE.fullmatch(sha256_hex):
        raise ProtocolError('Invalid SHA-256 digest')
    if hashlib.sha256(data).hexdigest() != sha256_hex:
        raise StoreError('media_integrity_failed', 422)
    relpath = f'{uid}/{sha256_hex[:2]}/{sha256_hex}'
    tenant_root = root / uid
    shard_dir = tenant_root / sha256_hex[:2]
    if tenant_root.is_symlink() or shard_dir.is_symlink():
        raise StoreError('invalid_media_path', 403)
    tenant_root.mkdir(mode=0o700, exist_ok=True)
    shard_dir.mkdir(mode=0o700, exist_ok=True)
    target = _safe_blob_path(root, uid, relpath)
    if target.exists():
        try:
            existing = target.read_bytes()
            if len(existing) == len(data) and hashlib.sha256(existing).hexdigest() == sha256_hex:
                return relpath
        except OSError:
            pass
    tmp = shard_dir / f'.blob-{sha256_hex[:12]}-{os.urandom(6).hex()}.tmp'
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return relpath


def read_blob(root: Path, user_id: str, relpath: str, expected_sha256: str = '') -> bytes:
    target = _safe_blob_path(root, user_id, relpath)
    try:
        data = target.read_bytes()
    except OSError:
        raise StoreError('media_blob_missing', 404) from None
    if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise StoreError('media_corrupt', 500)
    return data


def ensure_media_job(db, user_id, binding_id, event_id, part_index, kind, status, reason='', media_id=None):
    if not media_schema_ready(db):
        return
    existing = db.execute(
        'SELECT id FROM w2f_media_jobs WHERE event_id = %s AND part_index = %s',
        (event_id, part_index),
    ).fetchone()
    if existing:
        db.execute(
            '''UPDATE w2f_media_jobs
               SET media_id = COALESCE(%s, media_id), status = %s, reason = %s, updated_at = clock_timestamp()
               WHERE id = %s''',
            (media_id, status, reason, existing['id']),
        )
        return
    db.execute(
        '''INSERT INTO w2f_media_jobs(id, user_id, binding_id, event_id, media_id, part_index, kind, status, reason)
           VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s)''',
        (uuid.uuid4(), user_id, binding_id, event_id, media_id, part_index, kind, status, reason),
    )


def record_ingested_media(db, user_id, binding_id, event_id, message):
    """Persist attachment descriptors, media jobs, and reply reference index on ingest."""
    if not media_schema_ready(db):
        return 'stored', []

    try:
        event_type = classify_event_type(message)
    except ValueError:
        event_type = str(
            message.get('event_type')
            or ('text' if message.get('kind_name') == 'text' and message.get('local_type') == 1 else message.get('kind_name') or 'text')
        )
    if event_type == 'quote':
        event_type = 'reply'
    server_id = str(message.get('server_id') or '').strip()
    db.execute(
        '''INSERT INTO w2f_message_refs(event_id, user_id, binding_id, local_id, server_id, event_type)
           VALUES(%s, %s, %s, %s, %s, %s)''',
        (event_id, user_id, binding_id, message['local_id'], server_id, event_type),
    )

    attachments = message.get('attachments') or []
    pending_parts = []
    for att in attachments:
        media_id = uuid.uuid4()
        part_index = int(att['part_index'])
        client_status = att['status']
        if client_status == 'pending_upload':
            db_status = 'awaiting_upload'
            pending_parts.append(part_index)
        elif client_status == 'too_large':
            db_status = 'too_large'
        else:
            db_status = 'missing'
        db.execute(
            '''INSERT INTO w2f_media_attachments(
                   media_id, user_id, binding_id, event_id, part_index, kind, filename,
                   content_type, byte_size, sha256, thumbnail_only, status, reason
               ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)''',
            (
                media_id, user_id, binding_id, event_id, part_index, att['kind'],
                att['filename'], att['content_type'], att['byte_size'], att['sha256'],
                bool(att['thumbnail_only']), db_status, att.get('reason') or '',
            ),
        )
        if db_status != 'awaiting_upload':
            ensure_media_job(
                db, user_id, binding_id, event_id, part_index,
                att['kind'], 'placeholder', att.get('reason') or db_status, media_id=media_id,
            )

    if event_type == 'voice' and isinstance(message.get('placeholder'), dict) and not attachments:
        ensure_media_job(
            db, user_id, binding_id, event_id, 0, 'voice', 'placeholder',
            str(message['placeholder'].get('reason') or 'resource_missing'),
        )

    return ('awaiting_media', pending_parts) if pending_parts else ('stored', [])


def media_receipt_state(db, user_id, event_id):
    if not media_schema_ready(db):
        return 'stored', []
    rows = db.execute(
        '''SELECT part_index FROM w2f_media_attachments
           WHERE event_id = %s AND user_id = %s AND status = 'awaiting_upload'
           ORDER BY part_index''',
        (event_id, user_id),
    ).fetchall()
    pending_parts = [int(r['part_index']) for r in rows]
    return ('awaiting_media', pending_parts) if pending_parts else ('stored', [])


class MediaService:
    """Tenant-scoped media upload, retrieval, and archive inspection."""

    def __init__(self, store):
        self.store = store

    def upload_attachment(
        self,
        token,
        event_id,
        part_index,
        raw_bytes,
        header_sha256=None,
        header_device_id=None,
        header_auth_version=None,
    ):
        identifier(event_id)
        if type(part_index) is not int or part_index < 0:
            raise ProtocolError('Invalid part_index')
        if len(raw_bytes) > get_max_media_bytes():
            raise StoreError('media_too_large', 413)

        media_root = get_media_root(self.store.settings)
        with self.store.connection(write=True) as db:
            d = self.store._authenticate(db, token)
            if header_device_id is not None and header_device_id != str(d['id']):
                raise StoreError('authorization_mismatch')
            if header_auth_version is not None and header_auth_version != str(d['auth_version']):
                raise StoreError('authorization_mismatch')

            att = db.execute(
                '''SELECT a.*, b.enabled AS binding_enabled
                   FROM w2f_media_attachments a
                   JOIN w2f_bindings b ON b.id = a.binding_id
                   WHERE a.event_id = %s AND a.part_index = %s AND a.user_id = %s''',
                (event_id, part_index, d['user_id']),
            ).fetchone()
            if not att:
                raise StoreError('not_found', 404)
            if not att['binding_enabled']:
                raise StoreError('binding_forbidden')
            if att['status'] not in {'awaiting_upload', 'stored'}:
                raise StoreError('media_not_uploadable', 409)

            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            actual_size = len(raw_bytes)
            if header_sha256 is not None and header_sha256.strip().lower() != att['sha256']:
                raise StoreError('media_integrity_failed', 422)
            if actual_size != att['byte_size'] or actual_sha != att['sha256']:
                raise StoreError('media_integrity_failed', 422)

            relpath = write_blob(media_root, str(d['user_id']), actual_sha, raw_bytes)
            if att['status'] == 'awaiting_upload':
                db.execute(
                    '''UPDATE w2f_media_attachments
                       SET status = 'stored', storage_relpath = %s,
                           uploaded_at = clock_timestamp(), updated_at = clock_timestamp()
                       WHERE media_id = %s AND user_id = %s''',
                    (relpath, att['media_id'], d['user_id']),
                )

            remaining = [
                int(r['part_index'])
                for r in db.execute(
                    '''SELECT part_index FROM w2f_media_attachments
                       WHERE event_id = %s AND user_id = %s AND status = 'awaiting_upload'
                       ORDER BY part_index''',
                    (event_id, d['user_id']),
                ).fetchall()
            ]
            event_complete = not remaining
            if event_complete:
                db.execute(
                    "UPDATE w2f_delivery_jobs SET state = 'pending' WHERE event_id = %s AND state = 'awaiting_media'",
                    (event_id,),
                )
            generation = str(db.execute('SELECT id FROM w2f_generation').fetchone()['id'])
            msg = db.execute(
                'SELECT event_id, payload_hash, binding_id FROM w2f_messages WHERE event_id = %s AND user_id = %s',
                (event_id, d['user_id']),
            ).fetchone()

        result = dict(
            protocol=VERSION,
            generation=generation,
            media_id=str(att['media_id']),
            event_id=str(event_id),
            part_index=part_index,
            status='stored',
            sha256=actual_sha,
            byte_size=actual_size,
            event_complete=event_complete,
            pending_parts=remaining,
        )
        if event_complete and msg:
            result['receipt'] = dict(
                event_id=str(msg['event_id']),
                payload_hash=msg['payload_hash'],
                binding_id=str(msg['binding_id']),
                state='stored',
            )
        return result

    def get_device_media(self, token, media_id):
        identifier(media_id)
        with self.store.connection() as db:
            d = self.store._authenticate(db, token)
            row = db.execute(
                f'SELECT {_PUBLIC_MEDIA_COLS} FROM w2f_media_attachments WHERE media_id = %s AND user_id = %s',
                (media_id, d['user_id']),
            ).fetchone()
            if not row:
                raise StoreError('not_found', 404)
        return dict(row)

    def get_device_media_content(self, token, media_id):
        identifier(media_id)
        media_root = get_media_root(self.store.settings)
        with self.store.connection() as db:
            d = self.store._authenticate(db, token)
            row = db.execute(
                'SELECT * FROM w2f_media_attachments WHERE media_id = %s AND user_id = %s',
                (media_id, d['user_id']),
            ).fetchone()
            if not row or row['status'] != 'stored' or not row['storage_relpath']:
                raise StoreError('not_found', 404)
            data = read_blob(media_root, str(d['user_id']), row['storage_relpath'], expected_sha256=row['sha256'])
        return data, row['content_type'] or 'application/octet-stream', safe_filename(row['filename'])

    def list_user_media(self, user_id, event_id=None, status=None, limit=50):
        identifier(user_id)
        if event_id:
            identifier(event_id)
        if status and status not in {'awaiting_upload', 'stored', 'missing', 'too_large', 'failed'}:
            raise ProtocolError('Invalid media status filter')
        limit = max(1, min(200, int(limit)))
        with self.store.connection() as db:
            user_row(db, user_id)
            clauses = ['user_id = %s']
            params = [user_id]
            if event_id:
                clauses.append('event_id = %s')
                params.append(event_id)
            if status:
                clauses.append('status = %s')
                params.append(status)
            params.append(limit)
            rows = db.execute(
                f'SELECT {_PUBLIC_MEDIA_COLS} FROM w2f_media_attachments WHERE '
                + ' AND '.join(clauses)
                + ' ORDER BY created_at DESC, part_index ASC LIMIT %s',
                tuple(params),
            ).fetchall()
        return dict(media=[dict(r) for r in rows])

    def get_user_media_content(self, user_id, media_id):
        identifier(user_id)
        identifier(media_id)
        media_root = get_media_root(self.store.settings)
        with self.store.connection() as db:
            user_row(db, user_id)
            row = db.execute(
                'SELECT * FROM w2f_media_attachments WHERE media_id = %s AND user_id = %s',
                (media_id, user_id),
            ).fetchone()
            if not row or row['status'] != 'stored' or not row['storage_relpath']:
                raise StoreError('not_found', 404)
            data = read_blob(media_root, str(user_id), row['storage_relpath'], expected_sha256=row['sha256'])
        return data, row['content_type'] or 'application/octet-stream', safe_filename(row['filename'])

    def list_user_media_jobs(self, user_id, status=None, limit=50):
        identifier(user_id)
        if status and status not in {'pending', 'placeholder', 'resolved', 'failed'}:
            raise ProtocolError('Invalid media_job status filter')
        limit = max(1, min(200, int(limit)))
        with self.store.connection() as db:
            user_row(db, user_id)
            clauses = ['user_id = %s']
            params = [user_id]
            if status:
                clauses.append('status = %s')
                params.append(status)
            params.append(limit)
            rows = db.execute(
                'SELECT * FROM w2f_media_jobs WHERE ' + ' AND '.join(clauses) + ' ORDER BY created_at DESC LIMIT %s',
                tuple(params),
            ).fetchall()
        return dict(media_jobs=[dict(r) for r in rows])

    def list_user_messages(self, user_id, binding_id=None, limit=50):
        identifier(user_id)
        if binding_id:
            identifier(binding_id)
        limit = max(1, min(200, int(limit)))
        with self.store.connection() as db:
            user_row(db, user_id)
            clauses = ['m.user_id = %s']
            params = [user_id]
            if binding_id:
                clauses.append('m.binding_id = %s')
                params.append(binding_id)
            params.append(limit)
            rows = db.execute(
                '''SELECT m.event_id, m.user_id, m.binding_id, m.stream_id, m.sequence, m.local_id,
                          m.message, m.payload_hash, m.received_at,
                          j.state AS delivery_state, j.failure_code
                   FROM w2f_messages m
                   JOIN w2f_delivery_jobs j USING(event_id)
                   WHERE ''' + ' AND '.join(clauses) + ' ORDER BY m.received_at DESC, m.sequence DESC LIMIT %s',
                tuple(params),
            ).fetchall()
            items = []
            has_media = media_schema_ready(db)
            for row in rows:
                item = dict(row)
                if has_media:
                    atts = db.execute(
                        f'SELECT {_PUBLIC_MEDIA_COLS} FROM w2f_media_attachments WHERE event_id = %s AND user_id = %s ORDER BY part_index',
                        (row['event_id'], user_id),
                    ).fetchall()
                    jobs = db.execute(
                        'SELECT * FROM w2f_media_jobs WHERE event_id = %s AND user_id = %s ORDER BY part_index',
                        (row['event_id'], user_id),
                    ).fetchall()
                    item['attachments'] = [dict(a) for a in atts]
                    item['media_jobs'] = [dict(j) for j in jobs]
                    item['receive_state'] = 'awaiting_media' if any(a['status'] == 'awaiting_upload' for a in atts) else 'stored'
                else:
                    item['attachments'] = []
                    item['media_jobs'] = []
                    item['receive_state'] = 'stored'
                items.append(item)
        return dict(messages=items)
