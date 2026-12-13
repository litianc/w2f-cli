"""Ordered per-binding delivery with a PostgreSQL session lock spanning the HTTP attempt."""
import hashlib
import json
import re
import uuid

from psycopg.types.json import Jsonb

from cloud.feishu import DeliveryError
from cloud.store import LOCK, StoreError
from w2f_protocol.ingest import identifier
from w2f_protocol.media import (
    classify_event_type,
    parse_best_effort_placeholder,
    parse_link_metadata,
    parse_reply_metadata,
    valid_http_url,
)
from w2f_protocol.text import attributed_text

SAFE_RETRY_SECONDS = 3500
MIGRATION_2 = '''
ALTER TABLE w2f_bindings ADD COLUMN target_app_id text;
ALTER TABLE w2f_bindings ADD COLUMN target_chat_id text;
ALTER TABLE w2f_bindings ADD COLUMN pause_reason text;
CREATE TABLE w2f_delivery_parts(
 event_id uuid NOT NULL REFERENCES w2f_messages(event_id), part integer NOT NULL,
 request_id uuid NOT NULL UNIQUE, payload jsonb NOT NULL,
 state text NOT NULL DEFAULT 'pending', first_attempt_at double precision,
 uncertain_since double precision, last_attempt_at double precision,
 next_attempt_at double precision NOT NULL DEFAULT 0, attempts integer NOT NULL DEFAULT 0,
 attempt_id uuid, message_id text, failure_code text,
 PRIMARY KEY(event_id,part));
'''


def binding_lock(binding):
    return int.from_bytes(hashlib.sha256(('w2f-delivery:' + str(binding)).encode()).digest()[:8], 'big', signed=True)


def retry_window_expired(part, now):
    return (part['uncertain_since'] is not None
            and (now < part['last_attempt_at'] or now - part['uncertain_since'] >= SAFE_RETRY_SECONDS))


def _text_part_payload(chat_id, body_text, request_id, reply_to=None):
    payload = dict(
        receive_id=chat_id,
        msg_type='text',
        content=json.dumps({'text': body_text}, ensure_ascii=False),
        uuid=str(request_id),
    )
    if reply_to:
        payload['reply_to_message_id'] = reply_to
    return payload


class Delivery:
    def __init__(self, store, transport=None, clock=None):
        self.store, self.transport, self.clock = store, transport, clock

    def now(self, db):
        return self.clock() if self.clock else float(db.execute('SELECT extract(epoch FROM clock_timestamp()) AS now').fetchone()['now'])

    def configure(self, binding, app_id, chat_id):
        identifier(binding)
        if not re.fullmatch(r'cli_[A-Za-z0-9_]{1,128}', app_id) or not re.fullmatch(r'oc_[A-Za-z0-9_]{1,128}', chat_id):
            raise StoreError('invalid_target', 422)
        with self.store.connection(write=True) as db:
            b = db.execute('SELECT * FROM w2f_bindings WHERE id=%s', (binding,)).fetchone()
            if not b:
                raise StoreError('not_found', 404)
            managed = db.execute(
                '''SELECT a.enabled,a.removed,(a.user_id=d.user_id) AS owned
                   FROM w2f_applications a JOIN w2f_devices d ON d.id=%s WHERE a.app_id=%s''',
                (b['device_id'], app_id),
            ).fetchone()
            if managed and (not managed['enabled'] or managed['removed'] or not managed['owned']):
                raise StoreError('application_unavailable')
            if b['target_app_id'] and (b['target_app_id'], b['target_chat_id']) != (app_id, chat_id):
                raise StoreError('target_immutable', 409)
            db.execute('UPDATE w2f_bindings SET target_app_id=%s,target_chat_id=%s WHERE id=%s', (app_id, chat_id, binding))
        return self.status(binding)

    def pause(self, binding):
        identifier(binding)
        with self.store.connection(write=True) as db:
            if not db.execute("UPDATE w2f_bindings SET delivery_enabled=false,pause_reason=COALESCE(pause_reason,'manual') WHERE id=%s RETURNING id", (binding,)).fetchone():
                raise StoreError('not_found', 404)
        return self.status(binding)

    def resume(self, binding):
        identifier(binding)
        with self.store.connection(write=True) as db:
            b = self._binding(db, binding)
            if not b or not b['active'] or not b['target_app_id']:
                raise StoreError('binding_unavailable')
            if b['pause_reason'] == 'unknown_expired':
                raise StoreError('reconciliation_required', 409)
            db.execute('UPDATE w2f_bindings SET delivery_enabled=true,pause_reason=NULL WHERE id=%s', (binding,))
            db.execute("UPDATE w2f_delivery_parts p SET state='retry',next_attempt_at=0 WHERE state='failed' AND event_id IN (SELECT event_id FROM w2f_messages WHERE binding_id=%s)", (binding,))
            db.execute("UPDATE w2f_delivery_jobs SET state='pending',failure_code=NULL WHERE binding_id=%s AND state='failed'", (binding,))
        return self.status(binding)

    def _binding(self, db, binding):
        return db.execute(
            '''SELECT b.*,d.user_id,d.source_account,(b.enabled AND d.enabled AND u.enabled AND
                (a.id IS NULL OR (a.enabled AND NOT a.removed AND a.user_id=d.user_id))) AS active
                FROM w2f_bindings b JOIN w2f_devices d ON d.id=b.device_id JOIN w2f_users u ON u.id=d.user_id
                LEFT JOIN w2f_applications a ON a.app_id=b.target_app_id
                WHERE b.id=%s''',
            (binding,),
        ).fetchone()

    def status(self, binding):
        identifier(binding)
        with self.store.connection() as db:
            b = self._binding(db, binding)
            if not b:
                raise StoreError('not_found', 404)
            jobs = db.execute(
                '''SELECT j.*,m.sequence FROM w2f_delivery_jobs j JOIN w2f_messages m USING(event_id)
                   WHERE j.binding_id=%s ORDER BY m.sequence LIMIT 100''',
                (binding,),
            ).fetchall()
            parts = db.execute(
                '''SELECT p.event_id,p.part,p.request_id,p.state,p.message_id,p.attempts,
                   p.first_attempt_at,p.uncertain_since,p.next_attempt_at,p.failure_code
                   FROM w2f_delivery_parts p JOIN w2f_messages m USING(event_id)
                   WHERE m.binding_id=%s ORDER BY m.sequence,p.part LIMIT 1000''',
                (binding,),
            ).fetchall()
        return dict(
            binding_id=str(b['id']),
            active=b['active'],
            delivery_enabled=b['delivery_enabled'],
            pause_reason=b['pause_reason'],
            target_app_id=b['target_app_id'],
            target_chat_id=b['target_chat_id'],
            jobs=jobs,
            parts=parts,
        )

    def _find_parent_message_id(self, db, user_id, binding_id, reply_meta):
        local_id = reply_meta.get('reply_to_local_id')
        if type(local_id) is int and local_id >= 1:
            row = db.execute(
                '''SELECT p.message_id
                   FROM w2f_messages m
                   JOIN w2f_delivery_parts p ON p.event_id = m.event_id
                   WHERE m.user_id = %s AND m.binding_id = %s AND m.local_id = %s
                     AND p.state = 'sent' AND p.message_id IS NOT NULL
                   ORDER BY p.part DESC LIMIT 1''',
                (user_id, binding_id, local_id),
            ).fetchone()
            if row and row['message_id']:
                return row['message_id']

        server_id = str(reply_meta.get('reply_to_server_id') or '').strip()
        if server_id:
            from cloud.media import media_schema_ready
            if media_schema_ready(db):
                row = db.execute(
                    '''SELECT p.message_id
                       FROM w2f_message_refs r
                       JOIN w2f_delivery_parts p ON p.event_id = r.event_id
                       WHERE r.user_id = %s AND r.binding_id = %s AND r.server_id = %s
                         AND p.state = 'sent' AND p.message_id IS NOT NULL
                       ORDER BY p.part DESC LIMIT 1''',
                    (user_id, binding_id, server_id),
                ).fetchone()
                if row and row['message_id']:
                    return row['message_id']
        return None

    def _build_media_parts(self, db, b, job, row, name, event_type):
        from cloud.media import ensure_media_job, media_schema_ready
        chat_id = b['target_chat_id']
        atts = []
        if media_schema_ready(db):
            atts = db.execute(
                '''SELECT * FROM w2f_media_attachments
                   WHERE event_id = %s AND user_id = %s
                   ORDER BY part_index''',
                (job['event_id'], b['user_id']),
            ).fetchall()

        labels = {'image': '图片', 'sticker': '表情', 'file': '文件', 'video': '视频', 'audio': '语音'}
        label = labels.get(event_type, '媒体')
        specs = []
        if not atts:
            req_id = uuid.uuid4()
            specs.append((req_id, _text_part_payload(chat_id, f'{name}：[{label}资源不可用，待人工排查]', req_id)))
            ensure_media_job(db, b['user_id'], b['id'], job['event_id'], 0, event_type, 'placeholder', 'resource_missing')
            return specs

        for att in atts:
            att_kind = att['kind']
            att_label = labels.get(att_kind, label)
            fname = str(att.get('filename') or '').strip()
            suffix = f' {fname}' if fname and att_kind in {'file', 'video'} else ''
            if att['status'] == 'stored':
                if att_kind in {'image', 'sticker'}:
                    if att['thumbnail_only']:
                        header = f'{name}：[仅缩略图] 原图未同步，已发送缩略图'
                    elif att_kind == 'sticker':
                        header = f'{name}：[表情]'
                    else:
                        header = f'{name}：[图片]'
                    hdr_req = uuid.uuid4()
                    specs.append((hdr_req, _text_part_payload(chat_id, header, hdr_req)))
                    img_req = uuid.uuid4()
                    key = att['feishu_resource_key'] or ''
                    specs.append((
                        img_req,
                        dict(
                            receive_id=chat_id,
                            msg_type='image',
                            content=json.dumps({'image_key': key}, ensure_ascii=False),
                            uuid=str(img_req),
                            _media_id=str(att['media_id']),
                            _media_kind='image',
                            _sender_name=name,
                            _label=att_label,
                            _filename=fname,
                        ),
                    ))
                else:
                    hdr_req = uuid.uuid4()
                    specs.append((hdr_req, _text_part_payload(chat_id, f'{name}：[{att_label}]{suffix}', hdr_req)))
                    file_req = uuid.uuid4()
                    key = att['feishu_resource_key'] or ''
                    specs.append((
                        file_req,
                        dict(
                            receive_id=chat_id,
                            msg_type='file',
                            content=json.dumps({'file_key': key}, ensure_ascii=False),
                            uuid=str(file_req),
                            _media_id=str(att['media_id']),
                            _media_kind='file',
                            _sender_name=name,
                            _label=att_label,
                            _filename=fname,
                        ),
                    ))
            else:
                reason = att.get('reason') or att['status']
                if att['status'] == 'too_large':
                    text_body = f'{name}：[{att_label}超过大小上限，未发送，待人工排查]{suffix}'
                elif reason == 'missing_pending':
                    text_body = f'{name}：[文件尚未就绪，等待补发]{suffix}'
                else:
                    text_body = f'{name}：[{att_label}资源不可用，待人工排查]{suffix}'
                ph_req = uuid.uuid4()
                specs.append((ph_req, _text_part_payload(chat_id, text_body, ph_req)))
                ensure_media_job(
                    db, b['user_id'], b['id'], job['event_id'],
                    att['part_index'], att_kind, 'placeholder', reason, media_id=att['media_id'],
                )
        return specs

    def _build_parts(self, db, b, job, row, name):
        chat_id = b['target_chat_id']
        event_type = row.get('event_type')
        if not event_type:
            if row.get('kind_name') == 'text' and row.get('local_type') == 1:
                event_type = 'text'
            else:
                event_type = classify_event_type(row)

        if event_type == 'quote':
            event_type = 'reply'

        if event_type == 'text':
            specs = []
            for part_text in attributed_text(name, row['text']):
                req_id = uuid.uuid4()
                specs.append((req_id, _text_part_payload(chat_id, part_text, req_id)))
            return specs

        if event_type in {'image', 'sticker', 'file', 'video'}:
            return self._build_media_parts(db, b, job, row, name, event_type)

        if event_type == 'voice':
            transcript = str(row.get('voice_transcript') or row.get('voiceTranscript') or '').strip()
            if transcript:
                specs = []
                for part_text in attributed_text(name, f'[语音] {transcript}'):
                    req_id = uuid.uuid4()
                    specs.append((req_id, _text_part_payload(chat_id, part_text, req_id)))
                return specs
            from cloud.media import ensure_media_job, media_schema_ready
            has_audio = False
            if media_schema_ready(db):
                has_audio = bool(db.execute(
                    'SELECT 1 FROM w2f_media_attachments WHERE event_id=%s AND user_id=%s',
                    (job['event_id'], b['user_id']),
                ).fetchone())
            if has_audio:
                return self._build_media_parts(db, b, job, row, name, 'audio')
            ph = row.get('placeholder') or parse_best_effort_placeholder(row, reason='resource_missing')
            ensure_media_job(db, b['user_id'], b['id'], job['event_id'], 0, 'voice', 'placeholder', ph.get('reason') or 'resource_missing')
            specs = []
            for part_text in attributed_text(name, str(ph.get('summary') or '[语音资源不可用，待人工排查]')):
                req_id = uuid.uuid4()
                specs.append((req_id, _text_part_payload(chat_id, part_text, req_id)))
            return specs

        if event_type == 'link':
            link = row.get('link') or parse_link_metadata(row) or {}
            title = str(link.get('title') or '').strip()
            url = valid_http_url(link.get('url') or '')
            desc = str(link.get('description') or '').strip()
            if url:
                rows_content = [
                    [{'tag': 'text', 'text': f'{name}：'}, {'tag': 'a', 'text': title or url, 'href': url}]
                ]
                if desc:
                    rows_content.append([{'tag': 'text', 'text': desc}])
                rows_content.append([{'tag': 'text', 'text': url}])
                post_content = {'zh_cn': {'title': title or '链接分享', 'content': rows_content}}
                req_id = uuid.uuid4()
                return [(req_id, dict(
                    receive_id=chat_id,
                    msg_type='post',
                    content=json.dumps(post_content, ensure_ascii=False),
                    uuid=str(req_id),
                ))]
            pieces = [p for p in (title, desc, '[链接暂不可用]') if p]
            specs = []
            for part_text in attributed_text(name, '\n'.join(pieces)):
                req_id = uuid.uuid4()
                specs.append((req_id, _text_part_payload(chat_id, part_text, req_id)))
            return specs

        if event_type == 'reply':
            parsed_reply = parse_reply_metadata(row) or {}
            reply_meta = row.get('reply') or parsed_reply
            raw_text = str(row.get('text') or '').strip()
            body = (
                str(parsed_reply.get('reply_body') or '').strip()
                or ('' if raw_text.startswith('<') else raw_text)
                or '[回复消息]'
            )
            parent_mid = self._find_parent_message_id(db, b['user_id'], b['id'], reply_meta)
            if parent_mid:
                specs = []
                for part_text in attributed_text(name, body):
                    req_id = uuid.uuid4()
                    specs.append((req_id, _text_part_payload(chat_id, part_text, req_id, reply_to=parent_mid)))
                return specs
            from cloud.contacts import resolve_sender_name_readonly
            quoted_name = resolve_sender_name_readonly(
                db, b['user_id'], b['source_account'],
                reply_meta.get('quoted_sender_wxid', ''),
                reply_meta.get('quoted_sender', ''),
            )
            preview = str(reply_meta.get('quoted_preview') or '[原消息内容不可用]').strip()
            combined = f'> 引用 {quoted_name}：{preview}\n{body}'
            specs = []
            for part_text in attributed_text(name, combined):
                req_id = uuid.uuid4()
                specs.append((req_id, _text_part_payload(chat_id, part_text, req_id)))
            return specs

        ph = row.get('placeholder') or parse_best_effort_placeholder(row)
        summary = str(ph.get('summary') or row.get('text') or '[消息暂不支持完整还原]').strip()
        specs = []
        for part_text in attributed_text(name, summary):
            req_id = uuid.uuid4()
            specs.append((req_id, _text_part_payload(chat_id, part_text, req_id)))
        return specs

    def _prepare(self, db, binding):
        with db.transaction():
            db.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            b = self._binding(db, binding)
            if not b or not b['active'] or not b['delivery_enabled'] or not b['target_app_id']:
                return None
            job = db.execute(
                '''SELECT j.*,m.message,m.sequence FROM w2f_delivery_jobs j
                   JOIN w2f_messages m USING(event_id) WHERE j.binding_id=%s AND j.state<>'sent'
                   ORDER BY m.sequence LIMIT 1''',
                (binding,),
            ).fetchone()
            if not job or job['state'] == 'awaiting_media':
                return None
            existing = db.execute('SELECT 1 FROM w2f_delivery_parts WHERE event_id=%s', (job['event_id'],)).fetchone()
            if not existing:
                row = job['message']
                from cloud.contacts import resolve_sender_for_delivery
                name = resolve_sender_for_delivery(
                    db, b['user_id'], b['source_account'], row,
                    binding_id=b['id'], event_id=job['event_id'],
                )
                for index, (request_id, payload) in enumerate(self._build_parts(db, b, job, row, name)):
                    db.execute(
                        'INSERT INTO w2f_delivery_parts(event_id,part,request_id,payload) VALUES(%s,%s,%s,%s)',
                        (job['event_id'], index, request_id, Jsonb(payload)),
                    )
            part = db.execute(
                "SELECT * FROM w2f_delivery_parts WHERE event_id=%s AND state<>'sent' ORDER BY part LIMIT 1",
                (job['event_id'],),
            ).fetchone()
            if not part:
                db.execute("UPDATE w2f_delivery_jobs SET state='sent',failure_code=NULL WHERE event_id=%s", (job['event_id'],))
                return None
            now = self.now(db)
            if retry_window_expired(part, now):
                db.execute("UPDATE w2f_bindings SET delivery_enabled=false,pause_reason='unknown_expired' WHERE id=%s", (binding,))
                db.execute("UPDATE w2f_delivery_parts SET state='unknown',failure_code='unknown_expired' WHERE event_id=%s AND part=%s", (part['event_id'], part['part']))
                db.execute("UPDATE w2f_delivery_jobs SET state='unknown',failure_code='unknown_expired' WHERE event_id=%s", (job['event_id'],))
                return None
            if part['state'] == 'failed' or now < part['next_attempt_at']:
                return None
            return b, part

    def _resolve_media_payload(self, db, b, part, token):
        send_payload = dict(part['payload'])
        media_id = send_payload.pop('_media_id', None)
        media_kind = send_payload.pop('_media_kind', None)
        sender_name = send_payload.pop('_sender_name', None) or '未知发言人'
        label = send_payload.pop('_label', None) or '媒体'
        fname = send_payload.pop('_filename', None) or ''
        if not media_id:
            return send_payload, None, None

        from cloud.media import ensure_media_job, get_media_root, read_blob
        att = db.execute(
            'SELECT * FROM w2f_media_attachments WHERE media_id = %s AND user_id = %s',
            (media_id, b['user_id']),
        ).fetchone()
        if not att or att['status'] != 'stored' or not att['storage_relpath']:
            raise DeliveryError('media_blob_missing', 'failed')

        resource_key = str(att.get('feishu_resource_key') or '').strip()
        if not resource_key:
            blob = read_blob(
                get_media_root(self.store.settings),
                str(b['user_id']),
                att['storage_relpath'],
                expected_sha256=att['sha256'],
            )
            try:
                if media_kind == 'image':
                    resource_key = self.transport.upload_image(
                        token, blob, att['filename'] or 'image.png', att['content_type'] or 'image/png',
                    )
                else:
                    resource_key = self.transport.upload_file(
                        token, blob, att['filename'] or 'attachment.bin', att['content_type'] or 'application/octet-stream',
                    )
            except DeliveryError as error:
                if error.code == 'media_upload_rejected':
                    suffix = f' {fname}' if fname and media_kind != 'image' else ''
                    fallback_text = f'{sender_name}：[{label}上传被飞书拒绝，待人工排查]{suffix}'
                    fallback_payload = _text_part_payload(b['target_chat_id'], fallback_text, part['request_id'])
                    with db.transaction():
                        db.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
                        db.execute(
                            "UPDATE w2f_media_attachments SET status='failed',reason=%s,updated_at=clock_timestamp() WHERE media_id=%s AND user_id=%s",
                            (error.code, media_id, b['user_id']),
                        )
                        ensure_media_job(
                            db, b['user_id'], b['id'], part['event_id'],
                            att['part_index'], att['kind'], 'placeholder', error.code, media_id=media_id,
                        )
                        db.execute(
                            'UPDATE w2f_delivery_parts SET payload=%s WHERE event_id=%s AND part=%s',
                            (Jsonb(fallback_payload), part['event_id'], part['part']),
                        )
                    return fallback_payload, None, None
                raise

        key_field = 'image_key' if media_kind == 'image' else 'file_key'
        send_payload['content'] = json.dumps({key_field: resource_key}, ensure_ascii=False)
        return send_payload, media_id, resource_key

    def _attempt(self, db, b, part, stopping):
        # Token acquisition and resource upload cannot create a chat message; do them before marking send intent.
        try:
            token = self.transport.token(b['target_app_id'], b['user_id'])
            send_payload, media_id, resource_key = self._resolve_media_payload(db, b, part, token)
        except DeliveryError as error:
            self._auth_failure(db, b, part, error)
            return error.code
        with db.transaction():
            db.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            current = self._binding(db, b['id'])
            if stopping() or not current['active'] or not current['delivery_enabled']:
                return 'paused'
            now = self.now(db)
            if retry_window_expired(part, now):
                return 'window_expired'  # Next prepare persists the pause; never issue this request.
            if media_id and resource_key:
                db.execute(
                    '''UPDATE w2f_media_attachments
                       SET feishu_resource_key=%s, updated_at=clock_timestamp()
                       WHERE media_id=%s AND user_id=%s AND feishu_resource_key='' ''',
                    (resource_key, media_id, b['user_id']),
                )
                db.execute(
                    'UPDATE w2f_delivery_parts SET payload=%s WHERE event_id=%s AND part=%s',
                    (Jsonb(send_payload), part['event_id'], part['part']),
                )
            attempt_id = uuid.uuid4()
            generation = db.execute('SELECT id FROM w2f_generation').fetchone()['id']
            db.execute(
                """UPDATE w2f_delivery_parts SET state='sending',attempts=attempts+1,attempt_id=%s,
                   first_attempt_at=COALESCE(first_attempt_at,%s),uncertain_since=COALESCE(uncertain_since,%s),last_attempt_at=%s
                   WHERE event_id=%s AND part=%s""",
                (attempt_id, now, now, now, part['event_id'], part['part']),
            )
            db.execute("UPDATE w2f_delivery_jobs SET state='sending',failure_code=NULL WHERE event_id=%s", (part['event_id'],))
        # This same connection holds the session lock. Losing it prevents any receipt
        # commit or subsequent send; a replacement worker sees the committed intent.
        try:
            message_id = self.transport.send(send_payload, token)
            error = None
        except DeliveryError as exc:
            message_id, error = None, exc
        with db.transaction():
            db.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            if db.execute('SELECT id FROM w2f_generation').fetchone()['id'] != generation:
                raise StoreError('generation_changed', 409)
            if message_id:
                db.execute(
                    """UPDATE w2f_delivery_parts SET state='sent',message_id=%s,failure_code=NULL
                       WHERE event_id=%s AND part=%s AND attempt_id=%s""",
                    (message_id, part['event_id'], part['part'], attempt_id),
                )
                remains = db.execute("SELECT 1 FROM w2f_delivery_parts WHERE event_id=%s AND state<>'sent'", (part['event_id'],)).fetchone()
                db.execute('UPDATE w2f_delivery_jobs SET state=%s,failure_code=NULL WHERE event_id=%s', ('pending' if remains else 'sent', part['event_id']))
            else:
                uncertain = error.outcome == 'unknown' or part['uncertain_since'] is not None
                state = 'unknown' if uncertain else error.outcome
                delay = max(error.retry_after, min(300, 5 * 2 ** min(part['attempts'], 6)))
                db.execute(
                    '''UPDATE w2f_delivery_parts SET state=%s,failure_code=%s,next_attempt_at=%s,
                       uncertain_since=CASE WHEN %s THEN uncertain_since ELSE NULL END
                       WHERE event_id=%s AND part=%s AND attempt_id=%s''',
                    (state, error.code, now + delay, uncertain, part['event_id'], part['part'], attempt_id),
                )
                db.execute('UPDATE w2f_delivery_jobs SET state=%s,failure_code=%s WHERE event_id=%s', (state, error.code, part['event_id']))
                if error.outcome == 'failed':
                    db.execute('UPDATE w2f_bindings SET delivery_enabled=false,pause_reason=%s WHERE id=%s', (error.code, b['id']))
        return 'sent' if message_id else error.code

    def _auth_failure(self, db, b, part, error):
        with db.transaction():
            db.execute(
                'UPDATE w2f_delivery_parts SET next_attempt_at=%s,failure_code=%s WHERE event_id=%s AND part=%s',
                (self.now(db) + error.retry_after, error.code, part['event_id'], part['part']),
            )
            db.execute('UPDATE w2f_delivery_jobs SET failure_code=%s WHERE event_id=%s', (error.code, part['event_id']))
            if error.outcome == 'failed':
                db.execute('UPDATE w2f_bindings SET delivery_enabled=false,pause_reason=%s WHERE id=%s', (error.code, b['id']))

    def run_once(self, limit=20, heartbeat=None, stopping=lambda: False):
        with self.store.connection() as db:
            bindings = [
                r['id'] for r in db.execute(
                    '''SELECT b.id FROM w2f_bindings b WHERE delivery_enabled
                       AND EXISTS(SELECT 1 FROM w2f_delivery_jobs j WHERE j.binding_id=b.id AND j.state NOT IN ('sent','awaiting_media'))
                       ORDER BY b.id'''
                )
            ]
        results = []
        for binding in bindings:
            if stopping() or len(results) >= limit:
                break
            with self.store.connection() as db:
                db.autocommit = True
                locked = db.execute('SELECT pg_try_advisory_lock(%s) AS locked', (binding_lock(binding),)).fetchone()['locked']
                if not locked:
                    continue
                from cloud.applications import application_lock
                current = self._binding(db, binding)
                if current and current['target_app_id']:
                    app_locked = db.execute(
                        'SELECT pg_try_advisory_lock(%s) AS locked',
                        (application_lock(current['target_app_id']),),
                    ).fetchone()['locked']
                    if not app_locked:
                        continue
                prepared = self._prepare(db, binding)
                if prepared:
                    results.append(dict(binding_id=str(binding), outcome=self._attempt(db, *prepared, stopping)))
            if heartbeat:
                heartbeat()
        return dict(results=results)
