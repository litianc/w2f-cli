"""Validated file staging and explicit recovery of legacy title-only messages."""
import hashlib
import json
import math
import os
import tempfile
import time
from pathlib import Path
from integrations import readerd_client as rpc, media_stage

from integrations.file_messages import MAX_FILE_BYTES, file_share, matches_file, safe_filename, safe_local


def staging_directory(mirror, row):
    root = Path(row.get('media_dir') or mirror.MEDIA_DIR).expanduser()
    if root.is_symlink():
        raise mirror.CliError('resource_invalid: 文件暂存根目录异常')
    root = root.resolve()
    namespace = f"{row.get('binding_id', 1)}-" + hashlib.sha256(str(row['talker']).encode()).hexdigest()[:16]
    directory = root / f"{namespace}-{int(row['local_id'])}-file"
    if directory.is_symlink() or directory.resolve().parent != root:
        raise mirror.CliError('resource_invalid: 文件暂存目录异常')
    return directory


def saved_upload(mirror, row, receipt):
    if not receipt or (receipt['state'] == 'pending' and receipt['attempted_at'] is None):
        return None
    args = json.loads(receipt['payload_json'])
    path = Path(args[args.index('--file') + 1])
    root = Path(row.get('media_dir') or mirror.MEDIA_DIR).expanduser().resolve()
    metadata = file_share(row)
    if (not path.resolve().is_relative_to(root) or path.is_symlink()
            or any(p.is_symlink() for p in path.parents if p != root and p.is_relative_to(root))
            or not metadata or not metadata['md5'] or not matches_file(path, metadata)):
        raise mirror.DeliveryUncertain('原文件发送快照无法核验，请先确认飞书回执')
    return str(path)


def update_rejected_path(store, message_id, part, path):
    with store.connect() as db:
        receipt = db.execute("SELECT payload_json FROM deliveries WHERE message_id=? AND part=? AND state='pending' AND attempted_at IS NULL", (message_id, part)).fetchone()
        if receipt:
            args = json.loads(receipt['payload_json'])
            args[args.index('--file') + 1] = path
            db.execute("UPDATE deliveries SET payload_json=? WHERE message_id=? AND part=? AND state='pending' AND attempted_at IS NULL", (json.dumps(args, ensure_ascii=False), message_id, part))


def stage_initial(mirror, store, message, row, *, config=None):
    config = config or {}
    receipt = store.delivery(message['id'], 'media')
    path = saved_upload(mirror, row, receipt)
    if path:
        return path, False
    metadata = file_share(row, with_type=True)
    wait = config.get('file_wait_seconds', 5)
    if type(wait) not in (float, int) or not 0 <= wait <= 60:
        wait = 5
    if metadata['app_type'] != 6 or receipt or config.get('_retry_media'):
        wait = 0
    row = {**row, '_require_completion': metadata['app_type'] == 74,
           '_strict_completion': bool(config.get('_guard') or config.get('resource_roots'))}
    if receipt or config.get('_retry_media'):
        row['_file_recheck'] = True
    if wait:
        key = f'file-grace:{message["id"]}'
        expires = store.setting(key)
        if expires is None:
            expires = time.time() + wait
            store.save_setting(key, expires)
        else:
            row['_file_recheck'] = True
        deadline = time.monotonic() + min(wait, max(0, expires - time.time()))
        if deadline > time.monotonic():
            row['_file_lookup_deadline'] = deadline
        else:
            wait = 0
    mirror.check_control(config, store)
    while True:
        try:
            path, _ = mirror.stage_media(row, 'file')
            mirror.check_control(config, store)
            if not path:
                raise mirror.CliError('resource_missing: 本机尚无完整文件')
            update_rejected_path(store, message['id'], 'media', path)
            return path, False
        except mirror.CliError as exc:
            mirror.check_control(config, store)
            if not wait or not str(exc).startswith('resource_missing'):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.5, remaining))
            mirror.check_control(config, store)
            row['_file_recheck'] = True
            if time.monotonic() >= deadline:
                # Probe once after the final sleep, with a bounded lookup even
                # if the scheduler woke us slightly after the grace deadline.
                wait = 0
                row['_file_lookup_deadline'] = time.monotonic() + 0.1


def pending_options(row):
    meta = file_share(row, with_type=True)
    if meta and meta.pop('app_type') == 74 and meta.get('md5') and row.get('sender_wxid'):
        return dict(pending_file_metadata=json.dumps({**meta, 'sender_wxid': row['sender_wxid']}, ensure_ascii=False))
    return {}


def stage_file(mirror, row):
    metadata = file_share(row, with_type=True)
    if not metadata or not metadata['size'] or not metadata['md5']:
        raise mirror.CliError('resource_invalid: 文件缺少可靠的大小或摘要')
    if metadata['size'] > MAX_FILE_BYTES:
        raise mirror.CliError('resource_too_large: 文件超过 100 MB，等待人工处理')
    app_type = metadata.pop('app_type')
    options = pending_options(row) if app_type == 74 else {}
    reader = row.get('_reader') or mirror.WECHAT_READER
    roots = row.get('resource_roots')
    def timeout():
        remaining = row.get('_file_lookup_deadline', math.inf) - time.monotonic()
        if remaining <= 0:
            raise mirror.CliError('resource_missing: 等待文件超时')
        return min(12, remaining)
    require_completion = row.get('_require_completion') or int(row.get('local_type') or 0) >> 32 == 74
    wda = Path(str(reader).replace('\\', '/')).stem.lower().replace('-', '_') in {'wda', 'wda_reader'}
    candidates = []
    if wda:
        # WDA has no file-resource or completion contract. Only the initial
        # type-6 probe may invoke media. All subsequent probes stay local.
        if require_completion or app_type != 6:
            raise mirror.CliError('resource_missing: 文件尚未完成')
        if row.get('_indexed_only') or row.get('_file_recheck'):
            from integrations.wda_reader import file_cache_paths
            candidates = file_cache_paths(metadata['md5'])
        else:
            candidates = mirror.reader_media_result({**row, '_wda_file': True})[0]
    else:
        try:
            data = rpc.lookup(reader, row, 'file', timeout=timeout(), **options)
        except rpc.RPCError:
            raise mirror.CliError('resource_missing: 文件读取器暂未返回可用资源') from None
        if data is None and not require_completion and not row.get('_indexed_only'):
            candidates = mirror.reader_media_result(row)[0]
    valid = [p for p in candidates if matches_file(p, metadata, roots=roots)]
    if not valid and not wda:
        command = [str(reader), 'file-resource', '--talker', str(row['talker']),
                   '--local-id', str(row['local_id']), '--server-id', str(row.get('server_id') or 0),
                   '--create-time', str(row.get('create_time') or 0)]
        pending = bool(options)
        if pending:
            command += ['--pending-file-metadata', options['pending_file_metadata']]
        try:
            if data is None:
                result = mirror.subprocess.run(command, cwd=mirror.ROOT, capture_output=True,
                                               text=True, encoding='utf-8', timeout=timeout())
                if result.returncode:
                    raise mirror.CliError('resource_missing: 文件读取失败，请检查读取器扩展及本机下载状态')
                data = json.loads(result.stdout).get('data', {})
            if data.get('missing'):
                raise mirror.CliError('resource_missing: 本机尚无完整文件')
            expected = {'contract': 'file_resource_v1', 'talker': row['talker'],
                        'local_id': int(row['local_id']), 'server_id': int(row.get('server_id') or 0),
                        'create_time': int(row.get('create_time') or 0), 'file': metadata}
            if any(data.get(k) != v for k, v in expected.items()):
                raise mirror.CliError('resource_invalid: 文件资源与源消息身份不匹配')
            if (data.get('source_server_id', expected['server_id']) != expected['server_id']
                    and not (pending and data.get('completion_verified') is True)):
                raise mirror.CliError('resource_invalid: 文件完成状态未经核验')
            if require_completion and data.get('completion_verified') is True and not data.get('source_server_id', expected['server_id']):
                raise mirror.CliError('resource_invalid: 文件完成记录缺少服务器编号')
            if require_completion and (not pending or data.get('completion_verified') is not True):
                # Old v1 readers omit both completion fields for a same-id
                # completed file. Explicit pending/negative evidence wins.
                if (row.get('_strict_completion') or 'completion_verified' in data or 'source_server_id' in data or not pending
                        or not expected['server_id'] or int(row.get('local_type') or 0) >> 32 == 74):
                    raise mirror.CliError('resource_missing: 文件尚未完成')
            if roots is None:
                roots = data.get('resource_roots')
            valid = [Path(p) for r in data.get('resources', []) for p in r.get('local_paths', [])
                     if matches_file(p, metadata, roots=roots)]
        except (OSError, ValueError, TypeError, AttributeError, mirror.subprocess.TimeoutExpired):
            raise mirror.CliError('resource_missing: 文件读取失败或超时') from None
    if not valid:
        raise mirror.CliError('resource_missing: 本机未找到完整文件，请在微信中下载后重试')
    return stage_verified(mirror, {**row, 'resource_roots': roots}, valid[0], metadata), False


def stage_verified(mirror, row, source, metadata, *, suffix=''):
    directory = staging_directory(mirror, row)
    if suffix:
        directory = directory.with_name(directory.name + suffix)
        if directory.is_symlink() or directory.resolve().parent != directory.parent:
            raise mirror.CliError('resource_invalid: 文件暂存目录异常')
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        raise mirror.CliError('resource_missing: 文件暂存目录不可用') from None
    # Preserve the original name for Feishu, while isolating equal names from
    # different groups/messages and retaining bytes for uncertain-send retries.
    path = directory / safe_filename(metadata['name'])
    if (path.is_symlink() or not safe_local(source, row.get('resource_roots'))
            or source.resolve().is_relative_to(directory.parent)):
        raise mirror.CliError('resource_invalid: 文件暂存路径不能指向源文件')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as target:
            temporary = Path(target.name)
        media_stage.copy(source, temporary, metadata['size'])
        if not matches_file(temporary, metadata):
            raise mirror.CliError('resource_invalid: 文件下载未完成或校验失败')
        os.replace(temporary, path)
        if not matches_file(path, metadata):
            raise mirror.CliError('resource_invalid: 暂存文件已变化')
    except (OSError, OverflowError):
        raise mirror.CliError('resource_missing: 文件暂存失败') from None
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
    return str(path)


def repair_parent(db, message_id, metadata):
    """Only repair a delivered title or an attachment with a proven wrong name."""
    for part in ('text-0', 'media'):
        parent = db.execute("SELECT * FROM deliveries WHERE message_id=? AND part=? AND state='sent'", (message_id, part)).fetchone()
        if not parent or not parent['feishu_message_id']:
            continue
        if part == 'media':
            try:
                args = json.loads(parent['payload_json'])
                path = args[args.index('--file') + 1]
                if not isinstance(path, str) or Path(path).name == safe_filename(metadata['name']):
                    continue
            except (ValueError, IndexError, TypeError, AttributeError):
                continue
        return parent
    raise ValueError('缺少已送达的文件标题或名称异常附件回执')


def register_historical(store, message_id):
    with store.connect() as db:
        message = db.execute('SELECT * FROM messages WHERE id=?', (message_id,)).fetchone()
        metadata = file_share(json.loads(message['payload_json'])) if message else None
        if not metadata:
            raise ValueError('该记录不是可恢复的普通文件消息')
        parent = repair_parent(db, message_id, metadata)
        reason = '旧记录仅发送文件标题，待补附件' if parent['part'] == 'text-0' else '旧附件使用内部文件名，待按原名补发'
        now = time.time()
        db.execute("INSERT INTO media_jobs(message_id,media_type,source_ref,state,error,created_at,updated_at) SELECT ?, 'file','file-attachment','manual',?,?,? WHERE NOT EXISTS(SELECT 1 FROM media_jobs WHERE message_id=? AND source_ref='file-attachment')",
                   (message_id, reason, now, now, message_id))
        return dict(db.execute("SELECT id,state FROM media_jobs WHERE message_id=? AND source_ref='file-attachment'", (message_id,)).fetchone())


def recover(mirror, config, store, job):
    # Compatibility entry point for callers repairing historical titles.
    from agents.media_retry import recover as recover_attachment
    return recover_attachment(mirror, config, store, dict(job))
