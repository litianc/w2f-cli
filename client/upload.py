"""Bounded HTTPS upload (events + media attachments) and durable per-event receipts."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from client.collector import CollectionError, outbox_event
from w2f_protocol.ingest import VERSION, MAX_BATCH, MAX_BODY, ProtocolError, digest, encode, identifier, validate_batch
from w2f_protocol.media import MAX_MEDIA_BYTES

RETENTION_SECONDS = 7 * 24 * 60 * 60

_KNOWN_REMOTE_ERRORS = frozenset({
    'authorization_mismatch', 'authorization_revoked', 'binding_forbidden',
    'identity_conflict', 'source_order_conflict', 'account_requires_handover',
    'enrollment_code_unavailable', 'enrollment_conflict', 'device_identity_conflict',
    'user_disabled', 'media_integrity_failed', 'media_too_large', 'media_missing',
})


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def private_json(path):
    path = Path(path)
    if path.is_symlink() or (os.name != 'nt' and path.stat().st_mode & 0o077):
        raise CollectionError('credentials_permissions', '凭据文件必须仅当前用户可读写')
    return json.loads(path.read_text(encoding='utf-8'))


def private_write(path, content):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())


def endpoint_material(url, ca_file):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise ValueError('HTTPS endpoint required')
    ca = Path(ca_file).read_bytes()
    ssl.create_default_context(cadata=ca.decode('ascii'))
    ca_name = 'cloud-ca-' + hashlib.sha256(ca).hexdigest() + '.pem'
    return dict(url=url.rstrip('/'), ca=ca_name), ca


def prepare_endpoint(root, url, ca_file):
    endpoint, ca = endpoint_material(url, ca_file)
    ca_path = root / endpoint['ca']
    if ca_path.is_symlink():
        raise ValueError('Private CA cannot be a symlink')
    if not ca_path.exists():
        private_write(ca_path, ca)
    elif ca_path.read_bytes() != ca:
        raise ValueError('Private CA changed')
    return endpoint


class Uploader:
    def __init__(self, collector, clock=time.time):
        self.collector, self.clock = collector, clock

    def connect(self, credentials_file, url, ca_file):
        try:
            credentials = private_json(credentials_file)
            if (set(credentials) != {'protocol', 'device_id', 'source_account', 'auth_version', 'token'}
                    or credentials['protocol'] != VERSION or type(credentials['auth_version']) is not int
                    or credentials['auth_version'] < 1 or not isinstance(credentials['token'], str)
                    or not 32 <= len(credentials['token']) <= 128):
                raise ValueError()
            with self.collector.database() as db:
                config = dict(db.execute('SELECT key,value FROM metadata'))
            if credentials['device_id'] != config['device_id'] or credentials['source_account'] != config['source_account']:
                raise CollectionError('credentials_mismatch', '凭据与当前采集设备或源账号不匹配')
            endpoint = prepare_endpoint(self.collector.root, url, ca_file)
            configuration = dict(credentials=credentials, **endpoint)
            tmp = self.collector.root / ('cloud-' + os.urandom(12).hex() + '.tmp')
            private_write(tmp, encode(configuration))
            os.replace(tmp, self.collector.root / 'cloud.json')
        except (ValueError, TypeError, KeyError, ssl.SSLError, UnicodeError):
            raise CollectionError('cloud_configuration', '云端配置无效；需要 HTTPS、独立设备凭据和可信 CA') from None
        return dict(configured=True, device_id=config['device_id'])

    def _config(self):
        try:
            return private_json(self.collector.root / 'cloud.json')
        except (OSError, ValueError):
            raise CollectionError('cloud_configuration', '先使用 connect 配置云端地址、设备凭据与可信 CA') from None

    def _request_raw(self, config, method, path, data=None, headers=None, timeout=15):
        try:
            context = ssl.create_default_context(cafile=str(self.collector.root / config['ca']))
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                NoRedirect(),
                urllib.request.HTTPSHandler(context=context),
            )
            probe = path == '/health/ready'
            req_headers = {} if probe else {'Authorization': 'Bearer ' + config['credentials']['token']}
            if headers:
                req_headers.update(headers)
            request = urllib.request.Request(config['url'] + path, data=data, headers=req_headers, method=method)
            with opener.open(request, timeout=timeout) as response:
                if response.headers.get('X-W2F-Relay') is not None:
                    raise CollectionError('protocol_mismatch', '端云版本不匹配，请核对存档服务')
                raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise ValueError()
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.headers.get('X-W2F-Relay') is not None or (probe and exc.code in (404, 405, 426)):
                exc.close()
                raise CollectionError('protocol_mismatch', '端云版本不匹配，请核对存档服务') from None
            code = 'cloud_retryable' if exc.code in {408, 425, 429} or exc.code >= 500 else 'cloud_rejected'
            # No remote error text, URL or credentials enter local reports.
            with exc:
                raw = exc.read(4096)
            try:
                remote = json.loads(raw).get('error')
                if probe and remote == 'incompatible_database':
                    raise CollectionError('protocol_mismatch', '云端数据库版本不匹配，已暂停上传') from None
                if remote in _KNOWN_REMOTE_ERRORS:
                    code = remote
            except (ValueError, AttributeError):
                pass
            raise CollectionError(code, '上传未得到完整确认；保留本地数据') from None
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError):
            raise CollectionError('cloud_retryable', '云端连接或响应不可用；保留本地数据等待重试') from None

    def _request(self, config, path, body=None):
        return self._request_raw(
            config,
            'POST' if body is not None else 'GET',
            path,
            data=encode(body) if body is not None else None,
            headers={'Content-Type': 'application/json'},
            timeout=15,
        )

    def _generation(self, generation):
        try:
            identifier(generation)
        except ProtocolError:
            raise CollectionError('invalid_receipt', '云端恢复代次无效；保留本地数据') from None
        with self.collector.database() as db:
            config = dict(db.execute('SELECT key,value FROM metadata'))
            if config.get('cloud_generation') == generation and not config.get('recovery_required'):
                return
            db.execute('BEGIN IMMEDIATE')
            config = dict(db.execute('SELECT key,value FROM metadata'))
            changed = bool(config.get('cloud_generation') and config['cloud_generation'] != generation)
            if changed:
                db.execute("INSERT OR REPLACE INTO metadata VALUES('recovery_required','1')")
                db.execute('UPDATE outbox SET quarantined=1')
            elif not config.get('cloud_generation'):
                db.execute("INSERT INTO metadata VALUES('cloud_generation',?)", (generation,))
            required = changed or bool(config.get('recovery_required'))
        if required:
            raise CollectionError('recovery_required', '云端恢复代次变化；保留全部本地副本，等待管理员核对')

    def check_ready(self, config):
        if self._request(config, '/health/ready') != {'status': 'ok'}:
            raise CollectionError('protocol_mismatch', '端云版本不匹配，请核对存档服务')

    def _session(self, config):
        self.check_ready(config)
        session = self._request(config, '/api/v1/session')
        expected = {k: v for k, v in config['credentials'].items() if k != 'token'}
        if not isinstance(session, dict) or any(session.get(k) != v for k, v in expected.items()):
            raise CollectionError('authorization_mismatch', '设备授权发生变化；保留本地数据等待核对')
        self._generation(session.get('generation'))

    def record_receipt(self, events, response):
        """Validate the whole exact receipt set before atomically acknowledging any event."""
        try:
            if not isinstance(response, dict) or response.get('protocol') != VERSION:
                raise ValueError()
            receipts = response['receipts']
            if not isinstance(receipts, list) or len(receipts) != len(events):
                raise ValueError()
            expected = {e['event_id']: digest(e) for e in events}
            actual = {}
            for receipt in receipts:
                if not isinstance(receipt, dict) or receipt['state'] != 'stored' or receipt['event_id'] in actual:
                    raise ValueError()
                identifier(receipt['binding_id'])
                actual[receipt['event_id']] = receipt['payload_hash']
            if actual != expected:
                raise ValueError()
            self._generation(response['generation'])
        except (KeyError, ValueError, TypeError):
            raise CollectionError('invalid_receipt', '确认内容不完整或与待上传事件不一致；保留本地数据') from None
        with self.collector.database() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT value FROM metadata WHERE key='recovery_required'").fetchone():
                raise CollectionError('recovery_required', '本地数据等待核对')
            for event in events:
                row = db.execute('SELECT * FROM outbox WHERE event_id=?', (event['event_id'],)).fetchone()
                if not row or row['quarantined'] or digest(outbox_event(row)) != expected[event['event_id']]:
                    raise CollectionError('invalid_receipt', '本地事件已变化；未保存此次确认')
            now = self.clock()
            for event in events:
                receipt = next(r for r in receipts if r['event_id'] == event['event_id'])
                db.execute(
                    'UPDATE outbox SET delivery_unknown=0,acknowledged_at=COALESCE(acknowledged_at,?),receipt=? WHERE event_id=?',
                    (now, encode(dict(protocol=VERSION, generation=response['generation'], receipt=receipt)).decode(), event['event_id']),
                )

            for stream in {e['stream_id'] for e in events}:
                # Acknowledging a high ID alone proves nothing about later
                # chronological pages, deferred messages or partial receipts.
                db.execute('''UPDATE streams SET delivered_cursor=COALESCE(scan_base,read_cursor)
                              WHERE id=? AND NOT EXISTS (
                                  SELECT 1 FROM outbox WHERE stream_id=? AND acknowledged_at IS NULL
                                  UNION ALL SELECT 1 FROM deferred_source WHERE stream_id=?)''',
                           (stream, stream, stream))

    def _upload_media_part(self, config, event_id, part_index, media_row):
        relpath = str(media_row['local_relpath'] or '')
        if not relpath:
            raise CollectionError('local_media_corrupt', '缺少本地媒体暂存路径；保留等待排查')
        media_dir = (self.collector.root / 'media').resolve()
        local_path = self.collector.root / relpath
        if local_path.is_symlink():
            raise CollectionError('local_media_corrupt', '媒体暂存文件不能是符号链接')
        try:
            resolved = local_path.resolve()
            if not resolved.is_relative_to(media_dir) or not resolved.is_file():
                raise ValueError()
            raw = resolved.read_bytes()
        except (OSError, ValueError):
            raise CollectionError('local_media_corrupt', '本地媒体副本读取失败；保留事件待排查') from None
        if len(raw) > MAX_MEDIA_BYTES or len(raw) != media_row['byte_size']:
            raise CollectionError('local_media_corrupt', '本地媒体副本大小与摘要不一致')
        if hashlib.sha256(raw).hexdigest() != media_row['sha256']:
            raise CollectionError('local_media_corrupt', '本地媒体副本 SHA-256 校验失败')

        headers = {
            'Content-Type': media_row['content_type'] or 'application/octet-stream',
            'X-W2F-SHA256': media_row['sha256'],
            'X-W2F-Device-Id': config['credentials']['device_id'],
            'X-W2F-Auth-Version': str(config['credentials']['auth_version']),
        }
        resp = self._request_raw(
            config,
            'PUT',
            f'/api/v1/events/{event_id}/media/{part_index}',
            data=raw,
            headers=headers,
            timeout=60,
        )
        if (not isinstance(resp, dict)
                or resp.get('status') != 'stored'
                or resp.get('event_id') != event_id
                or resp.get('part_index') != part_index
                or resp.get('sha256') != media_row['sha256']
                or resp.get('byte_size') != media_row['byte_size']):
            raise CollectionError('invalid_receipt', '媒体上传回执不一致；保留本地数据')
        return resp

    def _upload_event_media(self, config, event, pending_parts):
        if (not isinstance(pending_parts, list) or not pending_parts
                or any(type(p) is not int or p < 0 for p in pending_parts)
                or len(set(pending_parts)) != len(pending_parts)):
            raise CollectionError('invalid_receipt', '云端返回的待传附件分片列表无效；保留本地数据')
        with self.collector.database() as db:
            rows = {
                r['part_index']: dict(r)
                for r in db.execute(
                    'SELECT * FROM outbox_media WHERE event_id=? ORDER BY part_index',
                    (event['event_id'],),
                ).fetchall()
            }
        final_resp = None
        for part_index in pending_parts:
            media_row = rows.get(part_index)
            if not media_row or media_row['status'] != 'pending_upload':
                raise CollectionError('local_media_corrupt', '本地不存在待上传附件记录；保留等待排查')
            resp = self._upload_media_part(config, event['event_id'], part_index, media_row)
            with self.collector.database() as db:
                db.execute(
                    'UPDATE outbox_media SET uploaded_at=COALESCE(uploaded_at,?) WHERE event_id=? AND part_index=?',
                    (self.clock(), event['event_id'], part_index),
                )
            final_resp = resp
        if not final_resp or final_resp.get('event_complete') is not True:
            raise CollectionError('cloud_retryable', '部分附件已上传但事件尚未完整确认；保留本地数据等待重试')
        receipt = final_resp.get('receipt')
        generation = final_resp.get('generation')
        if not isinstance(receipt, dict) or receipt.get('state') != 'stored':
            raise CollectionError('invalid_receipt', '缺少完整媒体确认回执；保留本地数据')
        self.record_receipt([event], dict(protocol=VERSION, generation=generation, receipts=[receipt]))

    def _process_batch_response(self, config, events, response, acked=None):
        try:
            if not isinstance(response, dict) or response.get('protocol') != VERSION:
                raise ValueError()
            receipts = response['receipts']
            if not isinstance(receipts, list) or len(receipts) != len(events):
                raise ValueError()
            expected = {e['event_id']: digest(e) for e in events}
            by_id = {}
            for receipt in receipts:
                if not isinstance(receipt, dict) or receipt.get('event_id') in by_id:
                    raise ValueError()
                if receipt.get('state') not in {'stored', 'awaiting_media'}:
                    raise ValueError()
                identifier(receipt['binding_id'])
                by_id[receipt['event_id']] = receipt
            if {eid: r['payload_hash'] for eid, r in by_id.items()} != expected:
                raise ValueError()
            self._generation(response['generation'])
        except (KeyError, ValueError, TypeError):
            raise CollectionError('invalid_receipt', '确认内容不完整或与待上传事件不一致；保留本地数据') from None

        stored_events, stored_receipts, media_events = [], [], []
        for event in events:
            receipt = by_id[event['event_id']]
            if receipt['state'] == 'stored':
                stored_events.append(event)
                stored_receipts.append(receipt)
            else:
                media_events.append((event, receipt.get('pending_parts')))

        batch_acked = 0
        if stored_events:
            self.record_receipt(
                stored_events,
                dict(protocol=VERSION, generation=response['generation'], receipts=stored_receipts),
            )
            if acked is not None:
                acked.extend(e['event_id'] for e in stored_events)
            batch_acked += len(stored_events)
        for event, pending_parts in media_events:
            self._upload_event_media(config, event, pending_parts)
            if acked is not None:
                acked.append(event['event_id'])
            batch_acked += 1
        return batch_acked

    def upload(self):
        config = self._config()
        self._session(config)
        count, errors = 0, []
        with self.collector.database() as db:
            streams = [r[0] for r in db.execute('SELECT id FROM streams ORDER BY rowid')]
        for stream in streams:
            acked = []
            try:
                with self.collector.database() as db:
                    rows = db.execute(
                        'SELECT * FROM outbox WHERE stream_id=? AND acknowledged_at IS NULL AND quarantined=0 ORDER BY sequence LIMIT ?',
                        (stream, MAX_BATCH),
                    ).fetchall()
                events = []
                body = {k: v for k, v in config['credentials'].items() if k != 'token'}
                for row in rows:
                    event = outbox_event(row)
                    candidate = dict(body, events=events + [event])
                    if len(encode(candidate)) > MAX_BODY:
                        break
                    events.append(event)
                if rows and not events:
                    raise CollectionError('invalid_event', '队首消息超过上传上限；保留等待处理')
                if not events:
                    continue
                body['events'] = events
                validate_batch(body)
                # Mark before the network boundary. A crash or lost ACK must
                # remain visible after restart, until a matching stored receipt.
                with self.collector.database() as db:
                    db.executemany('UPDATE outbox SET delivery_unknown=1 WHERE event_id=? AND acknowledged_at IS NULL',
                                   [(e['event_id'],) for e in events])
                response = self._request(config, '/api/v1/events', body)
                self._process_batch_response(config, events, response, acked)
                with self.collector.database() as db:
                    db.execute('UPDATE streams SET upload_error=NULL WHERE id=?', (stream,))
            except (CollectionError, ProtocolError) as exc:
                code = exc.code if isinstance(exc, CollectionError) else 'invalid_event'
                with self.collector.database() as db:
                    db.execute('UPDATE streams SET upload_error=? WHERE id=?', (code, stream))
                errors.append(dict(stream_id=stream, code=code))
            finally:
                count += len(acked)
        return dict(acknowledged_count=count, errors=errors, **self.collector.status())

    def retained(self):
        with self.collector.database() as db:
            rows = db.execute(
                'SELECT event_id,acknowledged_at,quarantined FROM outbox WHERE acknowledged_at IS NOT NULL OR quarantined=1 ORDER BY sequence'
            ).fetchall()
        return dict(events=[dict(r) for r in rows])

    def prune(self):
        # A restore must be noticed before old acknowledgments authorize deletion.
        self._session(self._config())
        cutoff = self.clock() - RETENTION_SECONDS
        stale_files = []
        with self.collector.database() as db:
            if db.execute("SELECT value FROM metadata WHERE key='recovery_required'").fetchone():
                raise CollectionError('recovery_required', '本地数据等待核对')
            if not db.execute('SELECT 1 FROM outbox WHERE acknowledged_at<=? AND quarantined=0 LIMIT 1', (cutoff,)).fetchone():
                return dict(deleted_count=0)
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT value FROM metadata WHERE key='recovery_required'").fetchone():
                raise CollectionError('recovery_required', '本地数据等待核对')
            expired_ids = [
                r[0] for r in db.execute(
                    'SELECT event_id FROM outbox WHERE acknowledged_at<=? AND quarantined=0',
                    (cutoff,),
                ).fetchall()
            ]
            if expired_ids:
                placeholders = ','.join('?' for _ in expired_ids)
                stale_files = [
                    r[0] for r in db.execute(
                        f"SELECT local_relpath FROM outbox_media WHERE event_id IN ({placeholders}) AND local_relpath<>''",
                        expired_ids,
                    ).fetchall()
                ]
                db.execute(f'DELETE FROM outbox_media WHERE event_id IN ({placeholders})', expired_ids)
            count = db.execute(
                'DELETE FROM outbox WHERE acknowledged_at<=? AND quarantined=0',
                (cutoff,),
            ).rowcount
        media_dir = (self.collector.root / 'media').resolve()
        for rel in stale_files:
            candidate = self.collector.root / rel
            try:
                if not candidate.is_symlink() and candidate.resolve().is_relative_to(media_dir):
                    candidate.unlink(missing_ok=True)
            except OSError:
                pass
        return dict(deleted_count=count)
