"""Local reader client. Only transport and negotiation failures permit P0."""

import json
import os
import shutil
import socket
import stat
import sys
import threading
import time
from contextvars import ContextVar
import subprocess
from contextlib import contextmanager
from pathlib import Path


class RPCError(RuntimeError):
    pass


class Unavailable(OSError):
    pass


def checked_page(page):
    if (
        not isinstance(page, dict)
        or page.get('contract') != 'ordered_sync_v1'
        or not isinstance(page.get('messages'), list)
        or type(page.get('through_local_id')) is not int
        or type(page.get('has_more')) is not bool
        or 'next' not in page
    ):
        raise RPCError('invalid_page')
    return page


class Client:
    def __init__(self, runtime, cli='rion-wechat-cli', timeout=12, *, fallback=True):
        self.fallback = fallback
        self.stopped = threading.Event()
        self.watcher = None
        self.path = Path(runtime) / 'reader.sock'
        self.cli, self.timeout = cli, timeout

    @contextmanager
    def connect(self):
        for path, mode in ((self.path.parent, stat.S_IFDIR | 0o700), (self.path, stat.S_IFSOCK | 0o600)):
            info = path.lstat()
            if info.st_uid != os.getuid() or info.st_mode != mode:
                raise RPCError('unsafe_endpoint')
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(self.timeout)
            sock.connect(str(self.path))
            with sock.makefile('rb') as stream:
                yield sock, stream

    def _call(self, channel, method, params):
        sock, stream = channel
        sock.sendall(
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode() + b'\n'
        )
        line = stream.readline()
        if not line.endswith(b'\n'):
            raise Unavailable
        try:
            response = json.loads(line)
            if response['jsonrpc'] != '2.0' or response['id'] != 1:
                raise ValueError
            if 'error' in response:
                code = response['error']['message']
                if method == 'capabilities' and code == 'method_not_found':
                    raise Unavailable
                raise RPCError(safe_code(code))
            return response['result']
        except (KeyError, TypeError, ValueError):
            if method == 'capabilities':
                raise Unavailable from None
            raise RPCError('invalid_response') from None

    def call(self, method, **params):
        with self.connect() as channel:
            return self._call(channel, method, params)

    def _require(self, channel, feature):
        caps = self._call(channel, 'capabilities', {})
        if (
            not isinstance(caps, dict)
            or not isinstance(caps.get('contracts'), list)
            or 'ordered_sync_v1' not in caps['contracts']
            or (
                feature
                and (not isinstance(caps.get('features'), list) or feature not in caps['features'])
            )
        ):
            raise Unavailable
        return caps

    @contextmanager
    def _negotiated(self, feature):
        try:
            with self.connect() as channel:
                self._require(channel, feature)
                yield channel
        except RPCError as exc:
            if str(exc) != 'method_not_found':
                raise
            raise Unavailable from None
        except OSError:
            raise Unavailable from None

    def _p0(self, params):
        args = [str(self.cli), 'sync-page']
        for key in (
            'talker',
            'after_local_id',
            'through_local_id',
            'page_after_time',
            'page_after_local_id',
            'limit',
        ):
            if params.get(key) is not None:
                args.extend(['--' + key.replace('_', '-'), str(params[key])])
        try:
            proc = subprocess.run(args, check=False, capture_output=True, timeout=self.timeout)
            result = json.loads(proc.stdout)
            if proc.returncode or result['ok'] is not True:
                detail = result.get('error') if isinstance(result, dict) else None
                raise RPCError(safe_code(detail.get('code') if isinstance(detail, dict) else None))
            return checked_page(result['data'])
        except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
            raise RPCError('p0_failed') from None

    def page(self, **params):
        try:
            with self._negotiated(None) as channel:
                return checked_page(self._call(channel, 'sync.page', params))
        except Unavailable:
            if not self.fallback:
                raise
            return self._p0(params)

    def batch(self, requests):
        try:
            with self._negotiated('sync_batch_v1') as channel:
                batches = self._call(channel, 'sync.batch', {'requests': requests})
                if (
                    not isinstance(batches, list)
                    or len(batches) != len(requests)
                    or not all(isinstance(p, list) and p for p in batches)
                ):
                    raise RPCError('invalid_batch')
                for pages in batches:
                    for i, page in enumerate(pages):
                        if checked_page(page)['has_more'] != (i + 1 < len(pages)):
                            raise RPCError('invalid_batch')
                return batches
        except Unavailable:
            if not self.fallback:
                raise
            return [self._drain(dict(r)) for r in requests]

    def _drain(self, params):
        pages = []
        base = params.get('after_local_id', 0)
        high = params.get('through_local_id')
        while True:
            page = self._p0(params)
            if high is None:
                high = page['through_local_id']
            if page['through_local_id'] != high or not base <= high < 2**63:
                raise RPCError('invalid_page')
            pages.append(page)
            nxt = page['next']
            if nxt is None and not page['has_more']:
                return pages
            previous = params.get('page_after_time')
            if (
                not isinstance(nxt, dict)
                or type(nxt.get('time')) is not int
                or type(nxt.get('local_id')) is not int
                or not 0 <= nxt['time'] < 2**63
                or not base < nxt['local_id'] <= high
                or (
                    previous is not None
                    and (nxt['time'], nxt['local_id'])
                    <= (previous, params.get('page_after_local_id', 0))
                )
            ):
                raise RPCError('invalid_page')
            if not page['has_more']:
                return pages
            params.update(
                through_local_id=high,
                page_after_time=nxt['time'],
                page_after_local_id=nxt['local_id'],
            )

    def media(self, **params):
        try:
            with self._negotiated('media_batch_v1') as channel:
                return checked_media(params, self._call(channel, 'media.resolve', params))
        except Unavailable:
            if not self.fallback:
                raise
            return self._p0_media(params)

    def media_batch(self, requests):
        try:
            with self._negotiated('media_batch_v1') as channel:
                values = self._call(channel, 'media.batch', {'requests': requests})
                if not isinstance(values, list) or len(values) != len(requests):
                    raise RPCError('invalid_batch')
                return [checked_media(p, v) for p, v in zip(requests, values)]
        except Unavailable:
            if not self.fallback:
                raise
            return [self._p0_media(r) for r in requests]

    def _p0_media(self, params):
        args = [str(self.cli), params['kind'] + '-resource']
        for key, value in params.items():
            if key == 'indexed_only':
                if value:
                    args.append('--indexed-only')
            elif key != 'kind' and value is not None:
                args.extend(['--' + key.replace('_', '-'), str(value)])
        try:
            proc = subprocess.run(args, capture_output=True, timeout=self.timeout)
            result = json.loads(proc.stdout)
            if proc.returncode or result['ok'] is not True:
                raise RPCError('p0_failed')
            return checked_media(params, result['data'])
        except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
            raise RPCError('p0_failed') from None

    def stop(self):
        self.stopped.set()
        obj = self.watcher
        try:
            if isinstance(obj, socket.socket):
                obj.shutdown(socket.SHUT_RDWR)
            elif obj is not None:
                obj.terminate()
        except OSError:
            pass

    def subscribe(self, talkers, profile_mode='balanced', interval=None, *, ready=False):
        try:
            with self._negotiated('change_stream_v1') as channel:
                sock, stream = channel
                self.watcher = sock
                if self.stopped.is_set():
                    return
                if self._call(channel, 'watch.subscribe', {'talkers': talkers}) != {'subscribed': True}:
                    raise RPCError('invalid_response')
                sock.settimeout(None)
                if ready:
                    yield {'change': True}  # close the initial scan / registration gap
                for line in stream:
                    if not line.endswith(b'\n'):
                        raise Unavailable
                    event = json.loads(line)
                    if event.get('method') != 'watch.change':
                        raise RPCError(safe_code(event['params']['message']))
                    yield event['params']
                raise Unavailable
        except Unavailable:
            if self.stopped.is_set():
                return
            if not self.fallback:
                raise
            args = [self.cli, 'watch-changes', '--profile-mode', profile_mode]
            if interval is not None:
                args.extend(['--interval', str(interval)])
            for command in (args, [self.cli, 'watch-changes']):
                with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                    self.watcher = proc
                    try:
                        if self.stopped.is_set():
                            return
                        for line in proc.stdout:
                            yield json.loads(line)
                        if proc.wait() != 2 or command is not args:
                            raise RPCError('p0_closed')
                    finally:
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=1)
                            except subprocess.TimeoutExpired:
                                proc.kill()
        finally:
            self.watcher = None


def safe_code(value):
    return value if value in ('source_gap', 'source_missing', 'source_collision', 'shard_uncovered',
                              'snapshot_unstable', 'snapshot_limited', 'invalid_params', 'lease_timeout',
                              'method_not_found', 'media_invalid', 'reader_error') else 'reader_error'


def _wx_cli_shim(reader):
    """Recognize install_wx_cli_reader's --output under arbitrary names."""
    path = os.fspath(reader)
    if not os.path.dirname(path):
        path = shutil.which(path) or path
    try:
        if not stat.S_ISREG(os.stat(path).st_mode) or not os.access(path, os.X_OK):
            return False
        # Recheck after opening, without blocking if replaced by a FIFO.
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            return b'# w2f wx-cli reader' in os.read(fd, 512).splitlines()[:2]
        finally:
            os.close(fd)
    except OSError:
        return False


def native(reader, *, timeout=12, fallback=False):
    """A custom CLI must explicitly select its matching account's socket."""
    if os.environ.get('W2F_READERD_DISABLE') == '1':
        return None
    runtime = os.environ.get('W2F_READERD_RUNTIME')
    if sys.platform != 'darwin':
        return None
    name = Path(reader).name.lower()
    if 'wda' in name or (name != 'rion-wechat-cli' and any(
            tag in name for tag in ('wx_cli_reader', 'wx-cli', 'wechat-cli'))):
        return None
    if not runtime and name != 'rion-wechat-cli' and not (
            name == 'reader.sh' and Path(reader).is_file()):
        return None
    if _wx_cli_shim(reader):
        return None
    return Client(Path(runtime or '~/.cache/w2f/readerd').expanduser(), reader, timeout, fallback=fallback)


def checked_media(params, value):
    kind = params['kind']
    fields = ['talker', 'local_id']
    if kind != 'voice':
        fields.extend(['server_id', 'create_time'])
    if kind == 'forward':
        fields.append('item_path')
    if (not isinstance(value, dict) or value.get('contract') != kind + '_resource_v1'
            or any(value.get(k) != params.get(k, 0) for k in fields)
            or (kind != 'voice' and not isinstance(value.get('resources'), list))):
        raise RPCError('invalid_media')
    return value


def descriptor(row, kind, **options):
    return dict(kind=kind, talker=row['talker'], local_id=int(row['local_id']),
                server_id=int(row.get('server_id') or 0), create_time=int(row['create_time']), **options)


_prefetched = ContextVar('media_results', default=None)


@contextmanager
def prefetch(reader, requests):
    """Batch exact identities. Never persist RPC data in source payloads."""
    client = native(reader)
    values = {}
    if client and requests:
        try:
            # Avoid accumulating many large base64 voice responses.
            for i in range(0, len(requests), 64):
                batch = requests[i:i + 64]
                for req, value in zip(batch, client.media_batch(batch)):
                    values[json.dumps(req, sort_keys=True)] = value
        except Unavailable:
            pass  # caller still owns its original CLI fallback
        except RPCError as exc:
            # A pre-indexed-only daemon cannot accept this batch. Individual
            # forward lookups keep the flag and safely produce placeholders.
            if str(exc) != 'invalid_params' or not any(req.get('indexed_only') for req in requests):
                raise
    token = _prefetched.set(values)
    try:
        yield
    finally:
        _prefetched.reset(token)


def lookup(reader, row, kind, *, timeout=12, **options):
    client = native(reader, timeout=timeout)
    if not client or row.get('create_time') is None:
        return None
    params = descriptor(row, kind, **options)
    values = _prefetched.get()
    if values:
        hit = values.pop(json.dumps(params, sort_keys=True), None)
        if hit is not None:
            return hit
    try:
        return client.media(**params)
    except Unavailable:
        return None


def health(reader='rion-wechat-cli'):
    client = native(reader, timeout=.5)
    if not client:
        return None
    try:
        with client.connect() as channel:
            caps = client._require(channel, 'io_stats_v1')
            result = client._call(channel, 'stats.io', {})
            if isinstance(result, dict) and 'degraded' in result:
                if not {'media_batch_v1', 'sync_batch_v1', 'change_stream_v1'}.issubset(caps['features']):
                    return dict(result, degraded=True, degraded_reason='capabilities')
                return result
            return dict(degraded=True, degraded_reason='capabilities')
    except (OSError, RPCError):
        return dict(degraded=True, degraded_reason='readerd_unavailable')


def captured(reader, rows):
    """Best-effort latency estimates. Only send durations after durable commit."""
    client = native(reader, timeout=.25)
    if client and rows:
        now = time.time()
        samples = [round((now - r['create_time']) * 1000) for r in rows
                   if type(r.get('create_time')) is int and 0 < r['create_time'] <= now]
        if samples:
            try:
                client.call('stats.capture', samples=samples)
            except (RPCError, OSError):
                pass


class Listener:
    def __init__(self, wake):
        self.wake = wake
        self.scope = self.client = self.thread = None
        self.error = None

    def start(self, reader, talkers, profile_mode='balanced', interval=None):
        scope = reader, tuple(sorted(set(talkers))), profile_mode, interval
        if self.scope == scope:
            return
        self.close()
        self.scope = scope
        client = native(reader, fallback=True)
        if not client or not talkers:
            return
        self.client = client

        def run():
            while not client.stopped.is_set():
                try:
                    for _ in client.subscribe(list(scope[1]), profile_mode, interval, ready=True):
                        self.error = None
                        self.wake.set()
                except (OSError, RPCError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    self.error = safe_code(str(exc))
                    self.wake.set()
                client.stopped.wait(5)

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def close(self):
        if self.client:
            self.client.stop()
            self.thread.join(timeout=2)
            self.thread = self.client = None
        self.scope = None
