"""Finite, binding-scoped local attachment recovery. No directory discovery."""
import hashlib
import json
import math
import time
from pathlib import Path

from integrations.file_messages import file_share, matches_file, safe_local
from agents import video_messages


DEFAULT_DELAYS = (30, 120, 600)
VIDEO_DELAYS = (30, 120, 600, 1800)
TYPES = ('file', 'forward', 'forward_image', 'forward_video', 'forward_file', 'join_history')
CONFIG_KEYS = {'file_wait_seconds', 'video_wait_seconds', 'video_retry_delays',
               'resource_roots', 'join_history_sync_enabled',
               'join_history_max_items', 'join_history_types', 'join_history_accounts'} | {
    f'{prefix}_auto_retry_{key}' for prefix in ('media', *TYPES) for key in ('enabled', 'delays')
}


def policy(config, ref, *, pending=False):
    """A disabled ancestor wins. The most specific delay list replaces the parent."""
    family = ref.partition(':')[0].replace('-', '_')
    prefixes = ['media', 'file'] if family == 'file_attachment' else ['media', 'forward', family]
    if family == 'video_attachment':
        prefixes = ['media']
    if family == 'join_history':
        prefixes = ['media', family]
        if config.get('join_history_sync_enabled') is not True:
            return ()
    delays = None
    for prefix in prefixes:
        if config.get(prefix + '_auto_retry_enabled', True) is not True:
            return ()
        delays = config.get(prefix + '_auto_retry_delays', delays)
    if family == 'video_attachment':
        delays = config.get('video_retry_delays', config.get('media_auto_retry_delays', VIDEO_DELAYS))
        if delays is None:
            return ()
    if delays is None:
        if pending:
            # Preserve the original immediate check + five probes on pre-v6 configs.
            from agents.image_original import AUTO_DELAYS
            return (0, *AUTO_DELAYS)
        return DEFAULT_DELAYS
    if not isinstance(delays, (tuple, list)) or not all(
            type(x) in (int, float) and 0 < x <= 31536000 and math.isfinite(x) for x in delays):
        return ()
    return tuple(delays)


def register(store, config, message_id, kind, ref, parent, error, *, pending=False, ready_path=None):
    """Idempotent replay after the fallback receipt commits, before the cursor."""
    delays = policy(config, ref, pending=pending)
    now = time.time()
    if ready_path and parent:
        # Zero is the initial upload, independent of the automatic retry budget.
        delays = (0, *delays)
        state = 'auto'
    elif not parent or not delays:
        state = 'manual'
    elif pending:
        state = 'pending'
    else:
        state = 'auto' if ref in ('file-attachment', 'video-attachment') or ref.startswith('join-history:') else 'placeholder'
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute('SELECT * FROM media_jobs WHERE message_id=? AND source_ref=?',
                              (message_id, ref)).fetchone()
        if existing and (existing['parent_id'] or existing['state'] not in ('pending', 'placeholder')):
            return
        if not existing:
            job_id = db.execute("""INSERT INTO media_jobs(message_id,media_type,source_ref,state,created_at,updated_at)
                                  VALUES(?,?,?,?,?,?)""", (message_id, kind, ref, state, now, now)).lastrowid
        else:
            job_id = existing['id']
        db.execute("""UPDATE media_jobs SET state=?,parent_id=?,retry_delays=?,next_attempt_at=?,
                      error=?,updated_at=?,staging_path=COALESCE(?, staging_path) WHERE id=?""",
                   (state, parent, json.dumps(delays), now + delays[0] if delays and parent else None,
                    error, now, ready_path, job_id))


def status(job):
    active = job['next_attempt_at'] is not None and job['state'] in ('auto', 'pending', 'processing', 'placeholder')
    return dict(auto_retry=active, next_attempt_at=job['next_attempt_at'] if active else None,
                max_attempts=len(json.loads(job['retry_delays'] or '[]')))


def due_jobs(store, binding_id, now):
    """Legacy schedules still derive their deadlines from the original counters."""
    sql = """SELECT j.* FROM media_jobs j JOIN messages m ON m.id=j.message_id
             WHERE m.binding_id=? AND (
                (j.state IN ('pending','processing') AND j.next_attempt_at IS NULL)
                OR (j.state IN ('auto','pending','processing','placeholder') AND j.next_attempt_at IS NOT NULL
                    AND (j.next_attempt_at <= ? OR (j.state='pending' AND j.updated_at=0 AND j.created_at>0)))) ORDER BY j.id"""
    with store.connect() as db:
        return [dict(r) for r in db.execute(sql, (binding_id, now))]


def scheduled_delay(store, binding_id, now):
    with store.connect() as db:
        due = db.execute("""SELECT MIN(CASE WHEN j.state='pending' AND j.updated_at=0 AND j.created_at>0
                                         THEN 0 ELSE j.next_attempt_at END)
                            FROM media_jobs j JOIN messages m ON m.id=j.message_id
                            WHERE m.binding_id=? AND j.next_attempt_at IS NOT NULL
                              AND j.state IN ('pending','auto','processing','placeholder')""",
                         (binding_id,)).fetchone()[0]
    return math.inf if due is None else max(0, due - now)


def part_for(ref):
    return (ref or 'media').replace(':', '-', 1)


def cleanup(db, job, root):
    """Only delete private staging names after ACK. Never follow a saved link."""
    if not job['staging_path']:
        return
    path = Path(job['staging_path'])
    paths = [path]
    if job['media_type'] == 'image' and not (job['source_ref'] or '').startswith('join-history:'):
        paths.append(path.with_suffix('.json'))
    if job['media_type'] == 'video':
        paths.append(path.with_suffix('.cover.jpg'))
    for candidate in paths:
        if not safe_local(candidate, [root]):
            continue
        if db.execute("""SELECT 1 FROM media_jobs WHERE staging_path IN (?,?) AND id!=?
                          AND state!='uploaded'""", (str(path), str(candidate), job['id'])).fetchone():
            continue
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def finish(store, job, root):
    with store.connect() as db:
        # The delivery ACK is already durable. A crash before cleanup commits
        # leaves the claim resumable without contacting the reader or sender.
        db.execute("""UPDATE media_jobs SET state='uploaded',next_attempt_at=NULL,error=NULL,
                      attempts=attempts+1,updated_at=? WHERE id=? AND state!='uploaded'""",
                   (time.time(), job['id']))
        db.execute("""UPDATE messages SET state='sent' WHERE id=? AND state='placeholder'
                      AND NOT EXISTS (SELECT 1 FROM media_jobs WHERE message_id=? AND state!='uploaded')""",
                   (job['message_id'], job['message_id']))
        cleanup(db, job, root)


def _file(mirror, config, store, message, row, job):
    from agents.file_messages import stage_file
    meta = file_share(row, with_type=True)
    if not meta:
        raise ValueError('文件元数据缺失')
    reader = str(config.get('wechat_reader') or mirror.WECHAT_READER)
    # The wx-cli adapter's only local file interface is media. The native
    # reader uses the exact file contract; no broad media lookup on retry.
    indexed = bool(job['parent_id']) and not (
        'wx-cli' in reader or 'wx_cli_reader' in reader or mirror.rpc._wx_cli_shim(reader))
    path, _ = stage_file(mirror, {**row, '_require_completion': meta['app_type'] == 74,
                                 '_indexed_only': indexed, '_file_recheck': True,
                                 '_strict_completion': bool(config.get('_guard') or config.get('resource_roots')),
                                 '_reader': config.get('wechat_reader'),
                                 'resource_roots': config.get('resource_roots')})
    return ['--file', path], meta, False


def _forward(mirror, config, store, message, row, job):
    from agents.forward_media import stage_child, upload_args
    ref, _, position = job['source_ref'].partition(':')
    kind = ref.removeprefix('forward-')
    plan = store.setting(f'render:{message["id"]}')
    item = next(i for i in plan[kind + 's'] if i['path'] == position)
    # Retries must not discover keys or enumerate account directories.
    local = {**config, 'macos_image_key_derivation': False}
    path, preview = stage_child(mirror, local, row, item, kind)
    args = upload_args(mirror, kind, path)
    return args, item['media'], preview


def _history(mirror, config, store, message, row, job):
    from agents.join_history import attachment
    return attachment(mirror, config, store, message, row, job)


HANDLERS = {'join-history': _history, 'file-attachment': _file, 'video-attachment': video_messages.retry,
            'forward-image': _forward,
            'forward-video': _forward, 'forward-file': _forward}


def validate_upload(mirror, args, root, metadata):
    path = Path(args[1])
    valid = safe_local(path, [root])
    if valid and 'video_stamp' in metadata:
        valid = video_messages.valid_upload(args, root, metadata)
    elif valid and args[0] == '--image' and not metadata.get('history'):
        manifest = path.with_suffix('.json')
        valid = (safe_local(manifest, [root]) and path.stat().st_size <= 100 * 1024 * 1024
                 and hashlib.sha256(path.read_bytes()).hexdigest() == json.loads(manifest.read_text())['sha256'])
    elif valid:
        valid = matches_file(path, metadata)
    if not valid or ('--video-cover' in args and not safe_local(args[-1], [root])):
        raise mirror.CliError('resource_invalid: 媒体快照校验失败')


def recover(mirror, config, store, job):
    """Replay only this attachment. A persisted sending attempt is never retried."""
    ref = job['source_ref']
    part = part_for(ref)
    with store.connect() as db:
        message = dict(db.execute('SELECT * FROM messages WHERE id=? AND binding_id=?',
                                  (job['message_id'], config['binding_id'])).fetchone())
    row = json.loads(message['payload_json'])
    if row.get('talker') != config['wechat_talker'] or message['wechat_message_key'] != mirror.message_key(row):
        raise ValueError('附件与源消息不匹配')
    root = Path(config.get('media_dir') or mirror.MEDIA_DIR).expanduser()
    if root.is_symlink():
        raise ValueError('暂存根目录异常')
    row.update(binding_id=message['binding_id'], media_dir=str(root))
    receipt = store.delivery(message['id'], part)
    if receipt and receipt['state'] == 'sent':
        return finish(store, job, root)
    if receipt and (receipt['state'] != 'pending' or receipt['attempted_at'] is not None):
        raise mirror.DeliveryUncertain('媒体回执待核对')
    if job['parent_id']:
        parent_part = 'fallback' if ref in ('file-attachment', 'video-attachment') else part + '-fallback'
        parent = store.delivery(message['id'], parent_part)
        if not parent and ref.startswith('join-history:'):
            parent = store.delivery(message['id'], part + '-caption')
        if not parent or parent['state'] != 'sent' or parent['feishu_message_id'] != job['parent_id']:
            raise ValueError('缺少匹配的占位回执')
    elif ref == 'video-attachment':
        raise ValueError('缺少视频占位回执')
    else:
        from agents.file_messages import repair_parent
        with store.connect() as db:
            parent = repair_parent(db, message['id'], file_share(row))
    target = ['+messages-reply', '--message-id', parent['feishu_message_id']]
    quality_part = part + '-quality-thumbnail'
    quality = store.delivery(message['id'], quality_part)
    if quality and quality['state'] in ('sending', 'uncertain'):
        raise mirror.DeliveryUncertain('缩略图说明回执待核对')
    handler = HANDLERS[ref.partition(':')[0]]
    try:
        args, metadata, preview = handler(mirror, config, store, message, row, job)
    finally:
        if ref != 'video-attachment':  # Video probes check control before returning a snapshot.
            mirror.check_control(config, store)
    job['staging_path'] = args[1]
    with store.connect() as db:
        db.execute('UPDATE media_jobs SET staging_path=? WHERE id=?', (args[1], job['id']))
        db.execute("""UPDATE deliveries SET payload_json=? WHERE message_id=? AND part=?
                      AND state='pending' AND attempted_at IS NULL""",
                   (json.dumps(target + args), message['id'], part))
    if preview:
        mirror.send_part(config, store, message, quality_part, target + ['--text', '原图未同步，本次补发缩略图'])
    mirror.send_part({**config, '_attachment': (root, metadata)}, store, message, part, target + args)
    finish(store, job, root)


def attempt(mirror, config, store, job):
    from agents.image_original import AUTO_DELAYS, next_attempt_at
    if time.time() < next_attempt_at(store, job):
        return
    mirror.check_control(config, store)
    ref = job['source_ref']
    if not ref:
        # handles() already settled a legacy direct video receipt.
        return
    automatic = job['next_attempt_at'] is not None
    manual = store.setting(f'media_retry_base:{job["id"]}')
    baseline = int(manual or 0)
    if automatic:
        delays = json.loads(job['retry_delays'])
    else:
        delays = (0, *AUTO_DELAYS[:2]) if manual is not None else (0, *AUTO_DELAYS)
    index = job['attempts'] - baseline
    part = part_for(ref)
    receipt = store.delivery(job['message_id'], part)
    initial = ref.startswith('join-history:') and index == 0 and delays and delays[0] == 0
    disabled = automatic and not initial and not policy(config, ref)
    with store.connect() as db:
        claimed = db.execute("""UPDATE media_jobs SET state='processing' WHERE id=? AND state=?
                                AND attempts=? AND updated_at=?""",
                             (job['id'], job['state'], job['attempts'], job['updated_at'])).rowcount
        if not claimed:
            return
        if (disabled or index >= len(delays)) and (not receipt or receipt['state'] == 'pending'):
            db.execute("UPDATE media_jobs SET state='manual',next_attempt_at=NULL,error=? WHERE id=?",
                       ('自动补发已关闭' if disabled else '补发尝试已达到上限', job['id']))
            return
    try:
        recover(mirror, config, store, job)
    except mirror.ControlChanged:
        with store.connect() as db:
            if ref == 'video-attachment':
                cleanup(db, job, Path(config.get('media_dir') or mirror.MEDIA_DIR))
            db.execute('UPDATE media_jobs SET state=? WHERE id=?', (job['state'], job['id']))
        raise
    except Exception as exc:
        now = time.time()
        receipt = store.delivery(job['message_id'], part)
        quality = store.delivery(job['message_id'], part + '-quality-thumbnail')
        unknown = ((quality and quality['state'] in ('sending', 'uncertain')) or
                   isinstance(exc, mirror.DeliveryUncertain) or getattr(exc, 'uncertain', False)
                   or (receipt and receipt['state'] in ('sending', 'uncertain')))
        if unknown:
            state, due, error = 'delivery_unknown', None, '发送结果不确定，请先核对飞书回执'
        else:
            state = 'manual' if index + 1 >= len(delays) or isinstance(exc, ValueError) else (
                'auto' if automatic and job['state'] != 'pending' else 'pending')
            due = now + delays[index + 1] if state != 'manual' and automatic else None
            error = (mirror.safe_error(exc) if isinstance(exc, mirror.CliError)
                     and not ref.startswith('join-history:') else '附件复检失败')
            if state == 'manual':
                error = '已转人工补发。' + error
        with store.connect() as db:
            if ref == 'video-attachment' and not unknown and not (receipt and receipt['state'] == 'sent'):
                cleanup(db, job, Path(config.get('media_dir') or mirror.MEDIA_DIR))
            db.execute("""UPDATE media_jobs SET state=?,attempts=attempts+1,error=?,next_attempt_at=?,updated_at=?
                          WHERE id=? AND state='processing'""", (state, error, due, now, job['id']))


def handles(store, job, config):
    """Attach an already queued v5 placeholder to its receipt, never enroll old manual rows."""
    ref = job['source_ref']
    if not ref and job['media_type'] == 'video':
        # Old placeholders used the direct 'media' part. Only migrate a
        # queued job if that attempt was never sent or definitively rejected.
        receipt = store.delivery(job['message_id'], 'media')
        parent = store.delivery(job['message_id'], 'fallback')
        if receipt and receipt['state'] == 'sent':
            finish(store, job, Path(config.get('media_dir') or ''))
            return True
        if receipt and (receipt['state'] != 'pending' or receipt['attempted_at'] is not None):
            with store.connect() as db:
                db.execute("UPDATE media_jobs SET state='delivery_unknown',next_attempt_at=NULL WHERE id=?", (job['id'],))
            return True
        parent_id = parent['feishu_message_id'] if parent and parent['state'] == 'sent' else None
        ref = 'video-attachment'
        with store.connect() as db:
            db.execute('UPDATE media_jobs SET parent_id=?,source_ref=? WHERE id=? AND state=? AND updated_at=?',
                       (parent_id, ref, job['id'], job['state'], job['updated_at']))
        job.update(parent_id=parent_id, source_ref=ref)
        return True
    ordinary = not ref and job['media_type'] == 'file'
    if not ordinary and (ref or '').partition(':')[0] not in HANDLERS:
        return False
    if (ref or '').startswith('join-history:') and not job['parent_id']:
        with store.connect() as db:
            db.execute("UPDATE media_jobs SET state='manual',next_attempt_at=NULL WHERE id=?", (job['id'],))
        return True
    if job['parent_id'] or ref in ('file-attachment', 'video-attachment'):
        return True
    part = part_for(ref)
    receipt = store.delivery(job['message_id'], part)
    parent = store.delivery(job['message_id'], 'fallback' if ordinary else part + '-fallback')
    if not parent or parent['state'] != 'sent' or not parent['feishu_message_id']:
        return False
    if receipt:
        # Preserve old definite rejections and their frozen UUID/target.
        if receipt['state'] in ('sending', 'uncertain'):
            with store.connect() as db:
                db.execute("""UPDATE media_jobs SET state='delivery_unknown',error='发送回执待核对'
                              WHERE id=? AND state=?""", (job['id'], job['state']))
            return True
        return False
    if ordinary:
        with store.connect() as db:
            payload = db.execute('SELECT payload_json FROM messages WHERE id=?', (job['message_id'],)).fetchone()
        if not file_share(json.loads(payload[0])):
            return False
        ref = 'file-attachment'
    manual = store.setting(f'media_retry_base:{job["id"]}') is not None
    with store.connect() as db:
        if not manual and not policy(config, ref):
            db.execute("""UPDATE media_jobs SET state='manual',error='自动补发已关闭'
                          WHERE id=? AND state=? AND updated_at=?""", (job['id'], job['state'], job['updated_at']))
            return True
        db.execute("""UPDATE media_jobs SET parent_id=?,source_ref=? WHERE id=? AND state=? AND updated_at=?""",
                   (parent['feishu_message_id'], ref, job['id'], job['state'], job['updated_at']))
    job.update(parent_id=parent['feishu_message_id'], source_ref=ref)
    return True
