"""Durable reader-to-outbox collection with original-first media staging."""
from __future__ import annotations

from contextlib import contextmanager
import base64
import hashlib
from integrations import readerd_client as rpc, media_stage
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import uuid

from integrations.poll_guard import PollGuard
from client.image_codec import ImageDecodeError, decode_image_file
from w2f_protocol.media import (
    MAX_FILE_BYTES,
    MAX_IMAGE_BYTES,
    SUPPORTED_KINDS,
    classify_event_type,
    detect_content_type,
    is_ordinary_text,
    parse_best_effort_placeholder,
    parse_file_metadata,
    parse_link_metadata,
    parse_reply_metadata,
    safe_filename,
)


class CollectionError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def integer(value):
    return type(value) is int and 0 <= value <= 9223372036854775807


def outbox_event(row):
    return dict(
        sequence=row['sequence'],
        event_id=row['event_id'],
        stream_id=row['stream_id'],
        message=json.loads(row['payload']),
    )


def _max_media_bytes(kind):
    default_cap = MAX_IMAGE_BYTES if kind in {'image', 'sticker'} else MAX_FILE_BYTES
    override = os.environ.get('W2F_MAX_MEDIA_BYTES', '').strip()
    if override.isdigit():
        return min(default_cap, max(1024, int(override)))
    return default_cap


def reader_error(exc):
    code = rpc.safe_code(str(exc))
    return CollectionError(code, '读取器报告源异常，保留游标')


def page_params(config, talker, base, high, anchor):
    params = dict(talker=talker, after_local_id=base, limit=int(config['page_size']))
    if high is not None:
        params.update(through_local_id=high)
    if anchor:
        params.update(page_after_time=anchor['time'], page_after_local_id=anchor['local_id'])
    return params


def position(row):
    anchor = (dict(time=row['page_time'], local_id=row['page_id'])
              if row['page_id'] is not None else None)
    base = row['scan_base'] if row['snapshot_high'] is not None else row['read_cursor']
    return row['talker'], base, row['snapshot_high'], anchor


class Collector:
    def __init__(self, state_dir):
        self.poll = PollGuard()
        self.advanced = False
        self.root = Path(state_dir).expanduser()
        if not self.root.is_absolute() or self.root.is_symlink():
            raise CollectionError('state_path', '使用独立的绝对状态目录，不能使用符号链接')
        self.root = self.root.resolve()
        self.path = self.root / 'collector.sqlite3'

    @contextmanager
    def database(self):
        if self.path.is_symlink():
            raise CollectionError('state_path', '状态数据库不能是符号链接')
        db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            marker = db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()
            supported = {'w2f-client-v040-1', 'w2f-client-v040-2', 'w2f-client-v040-3', 'w2f-client-v040-4'}
            if not marker or marker[0] not in supported:
                raise CollectionError('state_format', '这不是受支持的采集客户端状态库')
            if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise CollectionError('state_format', '无法启用可靠队列 WAL')
            db.execute('PRAGMA synchronous=FULL')
            # Serialize additive migrations; old executables reject newer markers.
            if marker[0] == 'w2f-client-v040-1':
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    cur = db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()[0]
                    if cur == 'w2f-client-v040-1':
                        db.execute('ALTER TABLE outbox ADD COLUMN acknowledged_at REAL')
                        db.execute('ALTER TABLE outbox ADD COLUMN receipt TEXT')
                        db.execute('ALTER TABLE outbox ADD COLUMN quarantined INTEGER NOT NULL DEFAULT 0')
                        db.execute('ALTER TABLE streams ADD COLUMN upload_error TEXT')
                        db.execute("UPDATE metadata SET value='w2f-client-v040-2' WHERE key='format'")
                marker = db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()
            if marker[0] == 'w2f-client-v040-2':
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()[0] == 'w2f-client-v040-2':
                        db.execute('''CREATE TABLE deferred_source(stream_id TEXT NOT NULL,
                            local_id INTEGER NOT NULL,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,
                            first_seen REAL NOT NULL,PRIMARY KEY(stream_id,local_id))''')
                        db.execute("UPDATE metadata SET value='w2f-client-v040-3' WHERE key='format'")
                marker = db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()
            if marker[0] == 'w2f-client-v040-3':
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()[0] == 'w2f-client-v040-3':
                        db.execute('''CREATE TABLE outbox_media(
                            event_id TEXT NOT NULL,
                            part_index INTEGER NOT NULL,
                            kind TEXT NOT NULL,
                            filename TEXT NOT NULL,
                            content_type TEXT NOT NULL,
                            byte_size INTEGER NOT NULL,
                            sha256 TEXT NOT NULL,
                            thumbnail_only INTEGER NOT NULL DEFAULT 0,
                            status TEXT NOT NULL,
                            reason TEXT NOT NULL DEFAULT '',
                            local_relpath TEXT NOT NULL DEFAULT '',
                            uploaded_at REAL,
                            PRIMARY KEY(event_id, part_index)
                        )''')
                        db.execute("UPDATE metadata SET value='w2f-client-v040-4' WHERE key='format'")
            if not any(c[1] == 'delivery_unknown' for c in db.execute('PRAGMA table_info(outbox)')):
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if not any(c[1] == 'delivery_unknown' for c in db.execute('PRAGMA table_info(outbox)')):
                        db.execute('ALTER TABLE outbox ADD COLUMN delivery_unknown INTEGER NOT NULL DEFAULT 0')
                        db.execute('ALTER TABLE streams ADD COLUMN delivered_cursor INTEGER')
            with db:
                yield db
        finally:
            db.close()

    def initialize(self, reader, account, page_size=100, max_pending_bytes=64 * 1024 * 1024):
        reader = Path(reader).expanduser()
        if not reader.is_absolute() or not reader.is_file() or not account.strip():
            raise CollectionError('configuration', '需要读取器绝对路径和明确的源账号标识')
        if not 1 <= page_size <= 1000 or max_pending_bytes <= 0:
            raise CollectionError('configuration', '分页大小须为 1–1000，待上传容量须大于零')
        # Refuse existing paths, including another client or main's state directory.
        self.root.mkdir(mode=0o700, parents=True, exist_ok=False)
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path)
        try:
            if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise CollectionError('state_format', '无法启用可靠队列 WAL')
            db.execute('PRAGMA synchronous=FULL')
            with db:
                db.executescript('''
                    CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE streams(id TEXT PRIMARY KEY, talker TEXT UNIQUE NOT NULL,
                        read_cursor INTEGER NOT NULL, scan_base INTEGER, snapshot_high INTEGER,
                        page_time INTEGER, page_id INTEGER, error_code TEXT, error TEXT);
                    CREATE TABLE outbox(sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT UNIQUE NOT NULL, stream_id TEXT NOT NULL,
                        local_id INTEGER NOT NULL, payload TEXT NOT NULL, payload_bytes INTEGER NOT NULL,
                        UNIQUE(stream_id,local_id));
                ''')
                values = dict(
                    format='w2f-client-v040-1',
                    device_id=str(uuid.uuid4()),
                    source_account=account,
                    reader=str(reader.resolve()),
                    page_size=str(page_size),
                    max_pending_bytes=str(max_pending_bytes),
                )
                db.executemany('INSERT INTO metadata VALUES(?,?)', values.items())
        finally:
            db.close()
        return self.status()

    @staticmethod
    def _page(config, talker, base, high=None, anchor=None):
        client = rpc.native(config['reader'])
        if client:
            try:
                page = client.page(**page_params(config, talker, base, high, anchor))
                return Collector._validate(config, talker, base, high, anchor, page)
            except rpc.Unavailable:
                pass
            except rpc.RPCError as exc:
                raise reader_error(exc) from None
        command = [
            config['reader'], 'sync-page', '--talker', talker,
            '--after-local-id', str(base), '--limit', config['page_size'],
        ]
        if high is not None:
            command += ['--through-local-id', str(high)]
        if anchor is not None:
            command += ['--page-after-time', str(anchor['time']), '--page-after-local-id', str(anchor['local_id'])]
        try:
            result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=60)
            value = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            raise CollectionError('reader_unavailable', '读取器未能返回有效响应；保留采集位置') from None
        if result.returncode or not isinstance(value, dict) or value.get('ok') is not True:
            detail = value.get('error') if isinstance(value, dict) else None
            if isinstance(detail, dict):
                if detail.get('code') in ('source_gap', 'source_missing', 'source_collision', 'shard_uncovered'):
                    raise reader_error(detail['code'])
                if detail.get('code') == 'snapshot_limited':
                    raise CollectionError('snapshot_limited', '跨卷复制限频或预算不足，保留游标，稍后自动探测')
                if detail.get('code') == 'snapshot_unstable':
                    raise CollectionError('snapshot_unstable', '快照不稳定，保留游标，请运行 doctor --check-io')
            raise CollectionError('reader_unavailable', '读取器报告失败；保留采集位置')
        return Collector._validate(config, talker, base, high, anchor, value.get('data'))

    @staticmethod
    def _validate(config, talker, base, high, anchor, page):
        if (not isinstance(page, dict) or page.get('contract') != 'ordered_sync_v1'
                or not integer(page.get('through_local_id')) or not isinstance(page.get('messages'), list)
                or type(page.get('has_more')) is not bool):
            raise CollectionError('reader_contract', '读取器响应不符合 ordered_sync_v1')
        upper = page['through_local_id']
        if upper < base or (high is not None and upper != high):
            raise CollectionError('source_changed', '源快照倒退或分页上界变化；需要核对源数据库')
        previous = (anchor['time'], anchor['local_id']) if anchor else None
        seen = set()
        if len(page['messages']) > int(config['page_size']):
            raise CollectionError('reader_contract', '读取器返回的消息超过请求页大小')
        for row in page['messages']:
            if (not isinstance(row, dict) or row.get('talker') != talker or not integer(row.get('local_id'))
                    or not base < row['local_id'] <= upper or not integer(row.get('create_time'))):
                raise CollectionError('reader_contract', '分页源群、消息编号或顺序无效')
            current = (row['create_time'], row['local_id'])
            if row['local_id'] in seen:
                raise reader_error('source_collision')
            if previous is not None and current <= previous:
                raise CollectionError('reader_contract', '分页锚点未推进')
            seen.add(row['local_id'])
            previous = current
        if not seen and upper > base and anchor is None:
            raise reader_error('source_gap')
        if page['has_more'] or page.get('next') is not None:
            nxt = page.get('next')
            if (not seen or not isinstance(nxt, dict) or not integer(nxt.get('time'))
                    or not integer(nxt.get('local_id')) or nxt != dict(time=previous[0], local_id=previous[1])):
                raise CollectionError('reader_contract', '分页 next 未指向本页末尾消息')
        return page

    def _run_reader_json(self, command, timeout=30):
        try:
            result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=timeout)
            if result.returncode:
                return None
            value = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None
        if not isinstance(value, dict) or value.get('ok') is not True:
            return None
        data = value.get('data')
        return data if isinstance(data, dict) else None

    def _resolve_media_resources(self, config, row, kind):
        if isinstance(row.get('resources'), list):
            return row['resources']
        if isinstance(row.get('local_paths'), list):
            return [dict(local_paths=row['local_paths'], thumbnail_only=bool(row.get('thumbnail_only', False)))]

        reader = config['reader']
        if kind in ('image', 'file'):
            resolved = rpc.lookup(reader, row, kind)
            if resolved is not None:
                return resolved['resources']
        talker = str(row['talker'])
        local_id = str(row['local_id'])
        server_id = str(row.get('server_id') or '')

        cmd = [reader, 'media', '--talker', talker, '--local-id', local_id]
        if server_id and server_id != '0':
            cmd += ['--server-id', server_id]
        cmd += ['--include-local-paths', 'true']
        data = self._run_reader_json(cmd)
        if data and isinstance(data.get('resources'), list) and data['resources']:
            return data['resources']

        if kind == 'image' and integer(row.get('create_time')):
            img_cmd = [
                reader, 'image-resource', '--talker', talker, '--local-id', local_id,
                '--server-id', server_id or '0', '--create-time', str(row['create_time']),
            ]
            data = self._run_reader_json(img_cmd)
            if data and isinstance(data.get('resources'), list) and data['resources']:
                return data['resources']

        if kind == 'file' and server_id and server_id != '0' and integer(row.get('create_time')):
            file_cmd = [
                reader, 'file-resource', '--talker', talker, '--local-id', local_id,
                '--server-id', server_id, '--create-time', str(row['create_time']),
            ]
            data = self._run_reader_json(file_cmd)
            if data and isinstance(data.get('resources'), list) and data['resources']:
                return data['resources']

        return []

    def _select_local_media(self, resources, prefer_original=True, file_meta=None):
        candidates = []
        for res in resources or ():
            if not isinstance(res, dict):
                continue
            thumb = bool(res.get('thumbnail_only', False))
            res_name = str(res.get('file_name') or res.get('filename') or '')
            paths = res.get('local_paths')
            if not isinstance(paths, list):
                continue
            for raw in paths:
                if not isinstance(raw, str) or not raw.strip():
                    continue
                candidate = Path(raw)
                if not candidate.is_absolute() or candidate.is_symlink():
                    continue
                try:
                    resolved = candidate.resolve()
                    if resolved.is_symlink() or not resolved.is_file():
                        continue
                    size = resolved.stat().st_size
                except OSError:
                    continue
                if size <= 0:
                    continue
                candidates.append((resolved, thumb, size, res_name))
        if not candidates:
            return None

        if prefer_original:
            originals = [c for c in candidates if not c[1]]
            pool = originals or candidates
            best = max(pool, key=lambda c: c[2])
            return best[0], best[1], best[3]

        if file_meta:
            expected_size = int(file_meta.get('expected_size') or 0)
            expected_md5 = str(file_meta.get('md5') or '').lower()
            filtered = []
            for cand in candidates:
                path, _, size, _ = cand
                if expected_size > 0 and size != expected_size:
                    continue
                if expected_md5:
                    try:
                        h = hashlib.md5()
                        with path.open('rb') as stream:
                            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                                h.update(chunk)
                        if h.hexdigest() != expected_md5:
                            continue
                    except OSError:
                        continue
                filtered.append(cand)
            if expected_md5 or expected_size > 0:
                if not filtered:
                    return None
                return filtered[0][0], filtered[0][1], filtered[0][3]
        return candidates[0][0], candidates[0][1], candidates[0][3]

    def _ordered_image_candidates(self, resources):
        candidates = []
        for res in resources or ():
            if not isinstance(res, dict):
                continue
            thumb = bool(res.get('thumbnail_only', False))
            res_name = str(res.get('file_name') or res.get('filename') or '')
            paths = res.get('local_paths')
            if not isinstance(paths, list):
                continue
            for raw in paths:
                if not isinstance(raw, str) or not raw.strip():
                    continue
                candidate = Path(raw)
                if not candidate.is_absolute() or candidate.is_symlink():
                    continue
                try:
                    resolved = candidate.resolve()
                    if resolved.is_symlink() or not resolved.is_file():
                        continue
                    size = resolved.stat().st_size
                except OSError:
                    continue
                if size <= 0:
                    continue
                candidates.append((resolved, thumb, size, res_name))
        originals = sorted((c for c in candidates if not c[1]), key=lambda c: c[2], reverse=True)
        thumbs = sorted((c for c in candidates if c[1]), key=lambda c: c[2], reverse=True)
        return [(c[0], c[1], c[3]) for c in (originals + thumbs)]

    @staticmethod
    def _normalize_image_filename(raw_name, fallback_prefix, decoded_ext):
        cleaned = safe_filename(raw_name or f'{fallback_prefix}{decoded_ext}')
        stem, dot, suffix = cleaned.rpartition('.')
        suffix_l = (dot + suffix).lower() if dot else ''
        valid_exts = {
            '.jpg': {'.jpg', '.jpeg'},
            '.png': {'.png'},
            '.gif': {'.gif'},
            '.webp': {'.webp'},
            '.bmp': {'.bmp'},
        }.get(decoded_ext, {decoded_ext})
        if not dot or suffix_l in {'.dat', '.bin', '.wxgf', '.tmp'} or suffix_l not in valid_exts:
            base = stem if (dot and stem) else cleaned
            return safe_filename(f'{base}{decoded_ext}')
        return cleaned

    def _stage_media_bytes(self, event_id, part_index, data, max_bytes, source=None):
        if not data:
            return 'missing', 0, '', b'', ''
        total = len(data)
        if total > max_bytes:
            return 'too_large', total, '', data[:64], ''

        media_dir = self.root / 'media'
        media_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        relpath = f'media/{event_id}-{part_index}.bin'
        target = self.root / relpath
        try:
            sha = media_stage.decoded(target, data, source)
            return 'pending_upload', total, sha, data[:64], relpath
        except OSError:
            return 'missing', 0, '', b'', ''

    def _stage_media_file(self, event_id, part_index, src_path, max_bytes):
        try:
            stat_size = src_path.stat().st_size
        except OSError:
            return 'missing', 0, '', b'', ''
        if stat_size <= 0:
            return 'missing', 0, '', b'', ''
        if stat_size > max_bytes:
            return 'too_large', stat_size, '', b'', ''

        media_dir = self.root / 'media'
        media_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        relpath = f'media/{event_id}-{part_index}.bin'
        target = self.root / relpath
        tmp = media_dir / f'.stage-{event_id}-{part_index}-{os.urandom(6).hex()}.tmp'
        sha = hashlib.sha256()
        total = 0
        head = b''
        try:
            media_stage.copy(src_path, tmp, max_bytes)
            with tmp.open('rb') as src:
                while True:
                    chunk = src.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise OverflowError()
                    if len(head) < 64:
                        head += chunk[:64 - len(head)]
                    sha.update(chunk)
            if total <= 0:
                tmp.unlink(missing_ok=True)
                return 'missing', 0, '', b'', ''
            os.replace(tmp, target)
            return 'pending_upload', total, sha.hexdigest(), head, relpath
        except OverflowError:
            tmp.unlink(missing_ok=True)
            return 'too_large', total, '', head, ''
        except OSError:
            tmp.unlink(missing_ok=True)
            return 'missing', 0, '', b'', ''

    def _normalize_rich_row(self, config, row, event_id):
        event_type = classify_event_type(row)
        msg = {
            k: row[k]
            for k in (
                'talker', 'local_id', 'server_id', 'sender_wxid', 'sender',
                'create_time', 'local_type', 'kind_name', 'text',
            )
            if k in row and row[k] is not None
        }
        msg['event_type'] = event_type
        media_rows = []
        staged_files = []

        if event_type in {'image', 'sticker'}:
            resources = self._resolve_media_resources(config, row, event_type)
            ordered = self._ordered_image_candidates(resources)
            max_bytes = _max_media_bytes(event_type)
            row_thumb = bool(row.get('thumbnail_only', False))
            att = None
            relpath = ''
            last_reason = 'resource_missing'
            for src_path, thumb_only, cand_name in ordered:
                thumb_flag = bool(thumb_only or row_thumb)
                try:
                    decoded_bytes, decoded_ctype, decoded_ext = decode_image_file(
                        src_path, max_bytes=max_bytes, allow_macos_derivation=True,
                    )
                except OverflowError:
                    try:
                        raw_size = src_path.stat().st_size
                    except OSError:
                        raw_size = max_bytes + 1
                    fname = safe_filename(row.get('filename') or cand_name or src_path.name or f'{event_type}.bin')
                    att = dict(
                        part_index=0, kind=event_type, filename=fname,
                        content_type='application/octet-stream',
                        byte_size=raw_size, sha256='', thumbnail_only=thumb_flag,
                        status='too_large', reason='exceeds_max_media_bytes',
                    )
                    relpath = ''
                    break
                except (ImageDecodeError, OSError):
                    last_reason = 'image_decode_failed'
                    continue

                status, byte_size, sha256, _, relpath = self._stage_media_bytes(
                    event_id, 0, decoded_bytes, max_bytes, src_path,
                )
                fname = self._normalize_image_filename(
                    row.get('filename') or cand_name or src_path.name,
                    event_type,
                    decoded_ext,
                )
                if status == 'pending_upload':
                    staged_files.append(self.root / relpath)
                    reason = ''
                elif status == 'too_large':
                    sha256, relpath, reason = '', '', 'exceeds_max_media_bytes'
                else:
                    sha256, relpath, reason = '', '', 'resource_missing'
                att = dict(
                    part_index=0, kind=event_type, filename=fname, content_type=decoded_ctype,
                    byte_size=byte_size, sha256=sha256, thumbnail_only=thumb_flag,
                    status=status, reason=reason,
                )
                break

            if att is None:
                fname = safe_filename(row.get('filename') or f'{event_type}.bin')
                relpath = ''
                att = dict(
                    part_index=0, kind=event_type, filename=fname, content_type='application/octet-stream',
                    byte_size=0, sha256='', thumbnail_only=row_thumb,
                    status='missing', reason=last_reason,
                )
            msg['attachments'] = [att]
            media_rows.append((
                event_id, 0, att['kind'], att['filename'], att['content_type'],
                att['byte_size'], att['sha256'], int(att['thumbnail_only']),
                att['status'], att['reason'], relpath,
            ))

        elif event_type in {'file', 'video'}:
            fmeta = parse_file_metadata(row) if event_type == 'file' else None
            resources = self._resolve_media_resources(config, row, event_type)
            selected = self._select_local_media(resources, prefer_original=False, file_meta=fmeta)
            max_bytes = _max_media_bytes(event_type)
            default_name = (
                (fmeta['filename'] if fmeta and fmeta.get('filename') else '')
                or row.get('filename')
                or ('video.mp4' if event_type == 'video' else 'attachment.bin')
            )
            fname = safe_filename(default_name)
            expected_size = int(fmeta.get('expected_size') or 0) if fmeta else 0
            if expected_size > max_bytes:
                ctype = detect_content_type(fname, b'', 'video/mp4' if event_type == 'video' else 'application/octet-stream')
                relpath = ''
                att = dict(
                    part_index=0, kind=event_type, filename=fname, content_type=ctype,
                    byte_size=expected_size, sha256='', thumbnail_only=False,
                    status='too_large', reason='exceeds_max_media_bytes',
                )
            elif selected:
                src_path, _, cand_name = selected
                if cand_name and not (fmeta and fmeta.get('filename')) and not row.get('filename'):
                    fname = safe_filename(cand_name)
                status, byte_size, sha256, head, relpath = self._stage_media_file(event_id, 0, src_path, max_bytes)
                ctype = detect_content_type(fname, head, 'video/mp4' if event_type == 'video' else 'application/octet-stream')
                if status == 'pending_upload':
                    staged_files.append(self.root / relpath)
                    reason = ''
                elif status == 'too_large':
                    sha256, relpath, reason = '', '', 'exceeds_max_media_bytes'
                else:
                    sha256, relpath, reason = '', '', 'resource_missing'
                att = dict(
                    part_index=0, kind=event_type, filename=fname, content_type=ctype,
                    byte_size=byte_size, sha256=sha256, thumbnail_only=False,
                    status=status, reason=reason,
                )
            else:
                ctype = detect_content_type(fname, b'', 'video/mp4' if event_type == 'video' else 'application/octet-stream')
                relpath = ''
                reason = 'missing_pending' if (fmeta and fmeta.get('app_type') == 74) else 'resource_missing'
                att = dict(
                    part_index=0, kind=event_type, filename=fname, content_type=ctype,
                    byte_size=expected_size, sha256='', thumbnail_only=False,
                    status='missing', reason=reason,
                )
            msg['attachments'] = [att]
            if event_type == 'file' and isinstance(msg.get('text'), str) and msg['text'].lstrip().startswith('<'):
                msg['text'] = f'[文件] {fname}'
            media_rows.append((
                event_id, 0, att['kind'], att['filename'], att['content_type'],
                att['byte_size'], att['sha256'], 0,
                att['status'], att['reason'], relpath,
            ))

        elif event_type == 'voice':
            transcript = str(row.get('voice_transcript') or row.get('voiceTranscript') or '').strip()
            if transcript:
                msg['voice_transcript'] = transcript
            else:
                voice = rpc.lookup(config['reader'], row, 'voice')
                if voice and not voice.get('missing'):
                    try:
                        data = base64.b64decode(voice['base64'], validate=True)
                        ext = voice['extension']
                        if ext not in ('.amr', '.silk') or not data.startswith((b'#!AMR', b'#!SILK_V3', b'\x02#!SILK_V3')):
                            raise ValueError
                    except (ValueError, TypeError, KeyError):
                        raise CollectionError('reader_contract', '语音返回格式无效') from None
                    status, size, sha, _, path = self._stage_media_bytes(event_id, 0, data, _max_media_bytes('audio'))
                    if status != 'pending_upload':
                        raise CollectionError('local_media_corrupt', '语音暂存失败')
                    name, content = 'voice' + ext, 'audio/' + ext[1:]
                    msg['attachments'] = [dict(part_index=0, kind='audio', filename=name, content_type=content,
                                               byte_size=size, sha256=sha, thumbnail_only=False, status=status, reason='')]
                    return msg, [(event_id, 0, 'audio', name, content, size, sha, 0, status, '', path)], [self.root / path]
                resources = [] if voice else self._resolve_media_resources(config, row, 'audio')
                selected = self._select_local_media(resources, prefer_original=False)
                if selected:
                    src_path, _, cand_name = selected
                    max_bytes = _max_media_bytes('audio')
                    status, byte_size, sha256, head, relpath = self._stage_media_file(event_id, 0, src_path, max_bytes)
                    fname = safe_filename(row.get('filename') or cand_name or src_path.name or 'voice.opus')
                    ctype = detect_content_type(fname, head, 'audio/ogg')
                    if status == 'pending_upload':
                        staged_files.append(self.root / relpath)
                        reason = ''
                    else:
                        sha256, relpath, reason = '', '', ('exceeds_max_media_bytes' if status == 'too_large' else 'resource_missing')
                    att = dict(
                        part_index=0, kind='audio', filename=fname, content_type=ctype,
                        byte_size=byte_size, sha256=sha256, thumbnail_only=False,
                        status=status, reason=reason,
                    )
                    msg['attachments'] = [att]
                    media_rows.append((
                        event_id, 0, att['kind'], att['filename'], att['content_type'],
                        att['byte_size'], att['sha256'], 0,
                        att['status'], att['reason'], relpath,
                    ))
                else:
                    msg['placeholder'] = parse_best_effort_placeholder(row, reason='resource_missing')

        elif event_type == 'link':
            link = parse_link_metadata(row) or dict(title='', url='', description='', cover_url='')
            msg['link'] = link
            if isinstance(msg.get('text'), str) and msg['text'].lstrip().startswith('<'):
                msg['text'] = link.get('title') or link.get('url') or '[链接]'

        elif event_type == 'reply':
            reply_meta = parse_reply_metadata(row) or {}
            reply_body = reply_meta.pop('reply_body', '')
            if reply_body:
                msg['text'] = reply_body
            elif isinstance(msg.get('text'), str) and msg['text'].lstrip().startswith('<'):
                msg['text'] = ''
            msg['reply'] = {
                k: v for k, v in reply_meta.items()
                if k in {'reply_to_local_id', 'reply_to_server_id', 'quoted_sender', 'quoted_sender_wxid', 'quoted_preview'}
                and v is not None
            }

        elif event_type == 'placeholder':
            msg['placeholder'] = parse_best_effort_placeholder(row)
            if isinstance(msg.get('text'), str) and msg['text'].lstrip().startswith('<'):
                msg['text'] = msg['placeholder']['summary']

        return msg, media_rows, staged_files

    def preflight(self, talker):
        if not isinstance(talker, str) or not talker.strip():
            raise CollectionError('configuration', '需要用于只读预检的源群标识')
        with self.database() as db:
            config = dict(db.execute('SELECT key,value FROM metadata'))
        page = self._page(dict(config, page_size='1'), talker, 0)
        return dict(
            contract='ordered_sync_v1',
            source_account=config['source_account'],
            through_local_id=page['through_local_id'],
        )

    def enable(self, talker):
        if not talker.strip():
            raise CollectionError('configuration', '需要明确的源群标识')
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM streams WHERE talker=?', (talker,)).fetchone()
            if old:
                return dict(old)
            config = dict(db.execute('SELECT key,value FROM metadata'))
            if config.get('recovery_required'):
                raise CollectionError('recovery_required', '云端恢复代次变化；保留全部本地副本，等待管理员核对')
            page = self._page(config, talker, 0)
            stream_id = str(uuid.uuid4())
            db.execute(
                'INSERT INTO streams(id,talker,read_cursor) VALUES(?,?,?)',
                (stream_id, talker, page['through_local_id']),
            )
            return dict(db.execute('SELECT * FROM streams WHERE id=?', (stream_id,)).fetchone())

    def _collect_page(self, stream_id, defer_unsupported=False, text_only=False, batch=None):
        staged_files = []
        try:
            with self.database() as db:
                stream = dict(db.execute('SELECT * FROM streams WHERE id=?', (stream_id,)).fetchone())
                config = dict(db.execute('SELECT key,value FROM metadata'))
                if config.get('recovery_required'):
                    raise CollectionError('recovery_required', '云端恢复代次变化；保留全部本地副本，等待管理员核对')
                pos = position(stream)
                _, base, high, anchor = pos
                if batch and batch[1] and batch[0] == pos:
                    page = self._validate(config, *pos, batch[1].pop(0))
                    batch[0] = (stream['talker'], base, page['through_local_id'], page.get('next'))
                else:
                    page = self._page(config, *pos)
                highest = max([stream['read_cursor']] + [r['local_id'] for r in page['messages']])
                if not page['has_more'] and highest != page['through_local_id']:
                    raise reader_error('source_gap')
                if (not page['messages'] and not page['has_more'] and not stream['error_code']
                        and stream['snapshot_high'] is None and page['through_local_id'] == base):
                    return False
                # Compare under the write lock before staging anything. Concurrent
                # progress or a restore invalidates the speculative page.
                db.execute('BEGIN IMMEDIATE')
                current = db.execute('SELECT * FROM streams WHERE id=?', (stream_id,)).fetchone()
                if not current:
                    raise CollectionError('state_changed', '采集状态已变更，请重试')
                if dict(current) != stream or config != dict(db.execute('SELECT key,value FROM metadata')):
                    return True  # discard stale page and re-read from the winner's cursor
                staged, deferred, media_rows = [], [], []
                requests = []
                if not (text_only or defer_unsupported) and rpc.native(config['reader']):
                    for row in page['messages']:
                        if row.get('kind_name') not in SUPPORTED_KINDS:
                            continue
                        kind = classify_event_type(row)
                        if kind in ('image', 'file', 'voice') and not any(
                                key in row for key in ('resources', 'local_paths', 'voice_transcript', 'voiceTranscript')):
                            requests.append(rpc.descriptor(row, kind))
                with rpc.prefetch(config['reader'], requests):
                    for row in page['messages']:
                        if is_ordinary_text(row):
                            payload = json.dumps(row, ensure_ascii=False, separators=(',', ':'))
                            staged.append((str(uuid.uuid4()), stream_id, row['local_id'], payload, len(payload.encode('utf-8'))))
                            continue
                        if defer_unsupported:
                            raw_payload = json.dumps(row, ensure_ascii=False, separators=(',', ':'))
                            deferred.append((stream_id, row['local_id'], raw_payload, len(raw_payload.encode('utf-8')), time.time()))
                            continue
                        if text_only or type(row.get('local_type')) is not int or row.get('kind_name') not in SUPPORTED_KINDS:
                            raise CollectionError('unsupported_message', '当前采集模式不支持此消息类型；保留该页等待支持')
                        event_id = str(uuid.uuid4())
                        normalized, new_media, new_files = self._normalize_rich_row(config, row, event_id)
                        staged_files.extend(new_files)
                        media_rows.extend(new_media)
                        payload = json.dumps(normalized, ensure_ascii=False, separators=(',', ':'))
                        staged.append((event_id, stream_id, row['local_id'], payload, len(payload.encode('utf-8'))))

                used = db.execute('SELECT COALESCE(SUM(payload_bytes),0) FROM outbox WHERE acknowledged_at IS NULL').fetchone()[0]
                used += db.execute(
                    "SELECT COALESCE(SUM(m.byte_size),0) FROM outbox_media m JOIN outbox o USING(event_id) WHERE o.acknowledged_at IS NULL AND m.status='pending_upload'"
                ).fetchone()[0]
                used += db.execute('SELECT COALESCE(SUM(payload_bytes),0) FROM deferred_source').fetchone()[0]
                new_media_bytes = sum(m[5] for m in media_rows if m[8] == 'pending_upload')
                if used + sum(row[4] for row in staged) + new_media_bytes + sum(row[3] for row in deferred) > int(config['max_pending_bytes']):
                    raise CollectionError('queue_full', '本地待上传队列已达到容量上限；该页未入队，采集位置保留')

                if anchor:
                    for row in page['messages']:
                        key = stream_id, row['local_id']
                        if db.execute('SELECT 1 FROM outbox WHERE stream_id=? AND local_id=? UNION ALL '
                                      'SELECT 1 FROM deferred_source WHERE stream_id=? AND local_id=?',
                                      key + key).fetchone():
                            raise reader_error('source_collision')
                db.executemany('INSERT INTO outbox(event_id,stream_id,local_id,payload,payload_bytes) VALUES(?,?,?,?,?)', staged)
                if media_rows:
                    db.executemany(
                        '''INSERT INTO outbox_media(
                               event_id,part_index,kind,filename,content_type,byte_size,sha256,
                               thumbnail_only,status,reason,local_relpath
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                        media_rows,
                    )
                db.executemany('INSERT INTO deferred_source VALUES(?,?,?,?,?)', deferred)
                high = page['through_local_id']
                if page['has_more']:
                    after = page['next']
                    db.execute(
                        'UPDATE streams SET read_cursor=?,scan_base=?,snapshot_high=?,page_time=?,page_id=?,error_code=NULL,error=NULL WHERE id=?',
                        (highest, base, high, after['time'], after['local_id'], stream_id),
                    )
                else:
                    db.execute(
                        'UPDATE streams SET read_cursor=?,scan_base=NULL,snapshot_high=NULL,page_time=NULL,page_id=NULL,error_code=NULL,error=NULL WHERE id=?',
                        (high, stream_id),
                    )
            staged_files.clear()  # committed files now belong to the outbox
            self.advanced = True
            rpc.captured(config['reader'], page['messages'])
            return page['has_more']
        except BaseException as exc:
            for p in staged_files:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            if isinstance(exc, rpc.RPCError):
                raise reader_error(exc) from None
            raise

    def collect(self, defer_unsupported=False, talkers=None, text_only=False):
        self.advanced = False
        with self.database() as db:
            rows = db.execute('SELECT * FROM streams ORDER BY rowid').fetchall()
            config = dict(db.execute('SELECT key,value FROM metadata'))
            if talkers is not None and (not talkers or not set(talkers) <= {r['talker'] for r in rows}):
                raise CollectionError('configuration', '只能采集已经启用的明确源群')
            streams = [r['id'] for r in rows if talkers is None or r['talker'] in talkers]
        scope = (tuple(streams), defer_unsupported, text_only, config.get('recovery_required'),
                 tuple((r['talker'], r['read_cursor'], r['snapshot_high'], r['error_code']) for r in rows))
        self.reader = config['reader']
        sample = self.poll.probe(config['reader'], scope)
        if self.poll.quiet(sample):
            return self.status()
        batches = {}
        failure = None
        client = rpc.native(config['reader'])
        if streams and client and not config.get('recovery_required'):
            positions = [position(r) for r in rows if r['id'] in streams]
            try:
                groups = client.batch([page_params(config, *p) for p in positions])
                batches = {key: [pos, pages] for key, pos, pages in zip(streams, positions, groups)}
            except rpc.Unavailable:
                pass
            except rpc.RPCError as exc:
                failure = reader_error(exc)
        for stream_id in streams:
            try:
                if failure:
                    raise failure
                while self._collect_page(stream_id, defer_unsupported, text_only=text_only, batch=batches.get(stream_id)):
                    pass
            except CollectionError as exc:
                with self.database() as db:
                    stored = db.execute('SELECT error_code,error FROM streams WHERE id=?', (stream_id,)).fetchone()
                    if stored and tuple(stored) != (exc.code, str(exc)):
                        db.execute('UPDATE streams SET error_code=?,error=? WHERE id=?', (exc.code, str(exc), stream_id))
        result = self.status()
        if not any(r['error_code'] or r['snapshot_high'] is not None for r in result['streams']):
            self.poll.commit(sample)
        return result

    def status(self):
        with self.database() as db:
            config = dict(db.execute('SELECT key,value FROM metadata'))
            count, size = db.execute(
                'SELECT COUNT(*),COALESCE(SUM(payload_bytes),0) FROM outbox WHERE acknowledged_at IS NULL AND quarantined=0'
            ).fetchone()
            pending_media_count, pending_media_bytes = db.execute(
                "SELECT COUNT(*),COALESCE(SUM(m.byte_size),0) FROM outbox_media m JOIN outbox o USING(event_id) WHERE o.acknowledged_at IS NULL AND o.quarantined=0 AND m.status='pending_upload'"
            ).fetchone()
            retained, retained_bytes = db.execute(
                'SELECT COUNT(*),COALESCE(SUM(payload_bytes),0) FROM outbox WHERE acknowledged_at IS NOT NULL AND quarantined=0'
            ).fetchone()
            retained_media_bytes = db.execute(
                "SELECT COALESCE(SUM(m.byte_size),0) FROM outbox_media m JOIN outbox o USING(event_id) WHERE o.acknowledged_at IS NOT NULL AND o.quarantined=0 AND m.status='pending_upload'"
            ).fetchone()[0]
            quarantined = db.execute('SELECT COUNT(*) FROM outbox WHERE quarantined=1').fetchone()[0]
            deferred_count, deferred_bytes = db.execute(
                'SELECT COUNT(*),COALESCE(SUM(payload_bytes),0) FROM deferred_source'
            ).fetchone()
            streams = [dict(row) for row in db.execute('SELECT * FROM streams ORDER BY rowid')]
            for stream in streams:
                stream['captured_cursor'] = position(stream)[1]
                stream['delivery_unknown'] = bool(db.execute(
                    'SELECT 1 FROM outbox WHERE stream_id=? AND delivery_unknown=1 LIMIT 1',
                    (stream['id'],)).fetchone())
        return dict(
            device_id=config['device_id'],
            source_account=config['source_account'],
            pending_count=count,
            pending_bytes=size + pending_media_bytes,
            pending_media_count=pending_media_count,
            max_pending_bytes=int(config['max_pending_bytes']),
            retained_count=retained,
            retained_bytes=retained_bytes + retained_media_bytes,
            quarantined_count=quarantined,
            deferred_count=deferred_count,
            deferred_bytes=deferred_bytes,
            recovery_required=bool(config.get('recovery_required')),
            streams=streams,
            reader_io=rpc.health(config['reader']),
            upload_implemented=True,
            delivery_implemented=True,
        )

    def pending(self, after=0, limit=100):
        if after < 0 or not 1 <= limit <= 1000:
            raise CollectionError('configuration', '待上传分页参数无效')
        with self.database() as db:
            rows = db.execute(
                'SELECT o.*,s.talker FROM outbox o JOIN streams s ON s.id=o.stream_id WHERE sequence>? AND acknowledged_at IS NULL AND quarantined=0 ORDER BY sequence LIMIT ?',
                (after, limit),
            ).fetchall()
        events = [outbox_event(row) for row in rows]
        return dict(events=events, next_after=events[-1]['sequence'] if events else after)

    def deferred(self, after=0, limit=100):
        if after < 0 or not 1 <= limit <= 1000:
            raise CollectionError('configuration', '待支持消息分页参数无效')
        with self.database() as db:
            rows = db.execute(
                'SELECT rowid AS position,* FROM deferred_source WHERE rowid>? ORDER BY rowid LIMIT ?',
                (after, limit),
            ).fetchall()
        messages = [
            dict(
                position=r['position'],
                stream_id=r['stream_id'],
                message=json.loads(r['payload']),
                first_seen=r['first_seen'],
            )
            for r in rows
        ]
        return dict(messages=messages, next_after=messages[-1]['position'] if messages else after)
