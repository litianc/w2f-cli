"""Ordinary video messages. Only inspect the current reader identity."""
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid
import xml.etree.ElementTree as ET

from PIL import Image

from integrations import media_stage
from integrations.file_messages import local_prefix, safe_local
from integrations.video_media import is_video


def expected_size(row):
    values = [row.get('length'), row.get('size')]
    for field in ('content', 'text'):
        raw = str(row.get(field) or '').strip()
        if not raw.startswith('<') or '<!DOCTYPE' in raw.upper():
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        video = root if root.tag in ('videomsg', 'video') else root.find('videomsg')
        if video is not None:
            values.extend(video.get(key) for key in ('length', 'size'))
    return unique_size(values)


def unique_size(values):
    sizes = {int(v) for v in values if re.fullmatch('[0-9]{1,19}', str(v)) and int(v)}
    # Conflicting positive lengths cannot both describe this file.
    return -1 if len(sizes) > 1 else next(iter(sizes), None)


def identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def stamp(path):
    return identity(path.lstat())


def discard(path):
    if path:
        path = Path(path)
        for item in (path.with_suffix('.cover.jpg'), path):
            try:
                item.unlink(missing_ok=True)
            except OSError:
                pass


def stage(mirror, row):
    reader = str(row.get('_reader') or mirror.WECHAT_READER)
    wda = Path(reader.replace('\\', '/')).stem.lower().replace('-', '_') in ('wda', 'wda_reader')
    row = dict(row, kind_name='video', _wda_video=wda, _video_sizes={})
    # A WDA video may have an imageMd5 too. Never repeat the initial media
    # fetch. Old rows without a digest can only use the cache-only command.
    if wda and row.get('_video_recheck') and row.get('video_md5'):
        from integrations.wda_reader import video_cache_paths
        candidates = video_cache_paths(str(row['video_md5']))
    else:
        try:
            candidates, preview = mirror.reader_media_result(row)
        except (OSError, ValueError, AttributeError, TypeError):
            raise mirror.CliError('resource_missing: 视频读取器暂不可用') from None
        if preview:
            candidates = []
    if not candidates:
        raise mirror.CliError('resource_missing: 本机尚无完整视频')
    root = Path(row.get('media_dir') or mirror.MEDIA_DIR).expanduser()
    expected = expected_size(row)
    for source in candidates:
        path = None
        try:
            declared = row['_video_sizes'].get(source, [])
            source = local_prefix(Path(source))
            roots = row.get('resource_roots')
            if roots is None:
                # Older local readers authorize exact paths. Even without an
                # explicit allowlist reject links anywhere below the anchor.
                roots = [source.anchor]
            if not safe_local(source, roots) or not is_video(source, complete=True):
                continue
            before = stamp(source)
            size = unique_size(declared)
            if any(n is not None and n != before[2] for n in (size, expected)):
                continue
            if size is None and expected is None:
                time.sleep(.1)
            if not safe_local(source, roots) or stamp(source) != before or root.is_symlink():
                continue
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if getattr(root.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            path = root.resolve() / ('video-' + uuid.uuid4().hex + source.suffix.lower())
            flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            with os.fdopen(os.open(source, flags), 'rb') as pinned:
                opened = os.fstat(pinned.fileno())
                if not stat.S_ISREG(opened.st_mode) or identity(opened) != before:
                    continue
                media_stage.copy(pinned.fileno(), path, before[2])
            if (safe_local(source, roots) and stamp(source) == before and safe_local(path, [root])
                    and path.stat().st_size == before[2] and is_video(path, complete=True)):
                return str(path)
        except (OSError, OverflowError, RuntimeError, ValueError):
            pass
        discard(path)
    raise mirror.CliError('resource_invalid: 本机视频不完整、正在写入或路径未获授权')


def valid_upload(args, root, metadata):
    path = Path(args[1])
    cover = path.with_suffix('.cover.jpg')
    try:
        return (args == ['--video', str(path), '--video-cover', str(cover)]
                and safe_local(path, [root]) and safe_local(cover, [root])
                and stamp(path) == metadata['video_stamp'] and stamp(cover) == metadata['cover_stamp']
                and is_video(path, complete=True))
    except OSError:
        return False


def prepare(mirror, row):
    path, _ = mirror.stage_media(row, 'video')
    if not path:
        raise mirror.CliError('resource_missing: 本机尚无完整视频')
    try:
        body = Path(path)
        root = Path(row['media_dir']).expanduser()
        before = stamp(body)
        cover = body.with_suffix('.cover.jpg')
        if (not safe_local(body, [root]) or not is_video(body, complete=True)
                or cover.is_symlink() or cover.exists() or mirror.video_cover(body) != cover
                or not safe_local(cover, [root])):
            raise ValueError
        with Image.open(cover) as frame:
            if frame.format != 'JPEG':
                raise ValueError
            frame.load()
        args = ['--video', path, '--video-cover', str(cover)]
        metadata = dict(video_stamp=before, cover_stamp=stamp(cover))
        if not valid_upload(args, root, metadata):
            raise ValueError
        return args, metadata, False
    except (OSError, ValueError, Image.DecompressionBombError, mirror.CliError):
        discard(path)
        raise mirror.CliError('resource_invalid: 视频快照或抽帧封面无效') from None
    except BaseException:
        discard(path)
        raise


def probe(mirror, config, store, row, *, recheck, deadline):
    try:
        args, metadata, preview = prepare(mirror, dict(
            row, _reader=config.get('wechat_reader'), resource_roots=config.get('resource_roots'),
            _video_recheck=recheck, _video_lookup_deadline=deadline))
    except mirror.CliError:
        mirror.check_control(config, store)
        raise
    try:
        mirror.check_control(config, store)
    except mirror.ControlChanged:
        discard(args[1])
        raise
    return args, metadata, preview


def retry(mirror, config, store, message, row, job):
    if row.get('kind_name') != 'video' or message['kind'] != 'video':
        raise ValueError('视频任务与源消息不匹配')
    return probe(mirror, config, store, row, recheck=True, deadline=time.monotonic() + 5)


def initial(mirror, config, store, message, row):
    wait = config.get('video_wait_seconds', 5)
    if type(wait) not in (float, int) or not 0 <= wait <= 60:
        wait = 5
    key = f'video-grace:{message["id"]}'
    expires = store.setting(key)
    recheck = expires is not None
    if expires is None:
        expires = time.time() + wait
        store.save_setting(key, expires)
    deadline = time.monotonic() + min(wait, max(0, expires - time.time()))
    while True:
        mirror.check_control(config, store)
        now = time.monotonic()
        final = now >= deadline
        # Bound every reader invocation, including the last post-sleep probe.
        limit = now + (.1 if recheck and final else 1)
        try:
            return probe(mirror, config, store, row, recheck=recheck,
                         deadline=limit if final else min(deadline, limit))
        except mirror.CliError:
            if final:
                raise
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(.5, remaining))
        recheck = True


def deliver(mirror, config, store, message, row, name, target):
    """Freeze the choice of direct delivery or fallback across a restart."""
    from agents import media_retry
    mid = message['id']
    root = Path(config.get('media_dir') or mirror.MEDIA_DIR).expanduser()
    receipt = store.delivery(mid, 'media')
    fallback = store.delivery(mid, 'fallback')
    if receipt and (receipt['state'] != 'pending' or receipt['attempted_at'] is not None):
        args = json.loads(receipt['payload_json'])
        path = args[4] if args[3:4] == ['--video'] else None
        if receipt['state'] != 'sent':
            with store.connect() as db:
                db.execute("""INSERT INTO media_jobs(message_id,media_type,staging_path,state,error,created_at,updated_at)
                              SELECT ?, 'video', ?, 'delivery_unknown', '视频回执待核对', ?, ?
                              WHERE NOT EXISTS (SELECT 1 FROM media_jobs WHERE message_id=? AND media_type='video')""",
                           (mid, path, time.time(), time.time(), mid))
            raise mirror.DeliveryUncertain('视频发送回执不确定，请先核对飞书消息')
        if path and safe_local(path, [root]):
            discard(path)
        return {'data': {'message_id': receipt['feishu_message_id']}}, False

    error = '视频尚未就绪'
    if not fallback:
        args = None
        try:
            enriched = dict(row, binding_id=message['binding_id'], media_dir=str(root))
            args, metadata, _ = initial(mirror, config, store, message, enriched)
            mirror.send_part(config, store, message, 'name', target + ['--text', f'{name}：'])
            if receipt:
                with store.connect() as db:
                    db.execute("""UPDATE deliveries SET payload_json=? WHERE message_id=? AND part='media'
                                  AND state='pending' AND attempted_at IS NULL""", (json.dumps(target + args), mid))
            result = mirror.send_part({**config, '_attachment': (root, metadata)}, store,
                                      message, 'media', target + args)
            store.add_media_job(mid, 'video', None, args[1], 'uploaded')
            return result, False
        except mirror.CliError as exc:
            if exc.uncertain:
                raise
            error = mirror.safe_error(exc)
        finally:
            if args:
                current = store.delivery(mid, 'media')
                if current and current['state'] in ('sending', 'uncertain'):
                    store.add_media_job(mid, 'video', None, args[1], 'delivery_unknown', '视频回执待核对')
                else:
                    discard(args[1])
    notice = '等待本机下载后补发' if media_retry.policy(config, 'video-attachment') else '请下载后人工补发'
    result = mirror.send_part(config, store, message, 'fallback',
                              target + ['--text', f'{name}：[视频资源不可用，{notice}]'])
    media_retry.register(store, config, mid, 'video', 'video-attachment', result['data']['message_id'], error)
    return result, True
