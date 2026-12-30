"""w2f-readerd. Run beside the pinned engine with explicit --config and --runtime."""

import argparse
import ctypes
import fcntl
import json
import os
import queue
import select
import socket
import socketserver
import stat
import sys
import threading
import time
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

if __package__:
    from . import snapshot_io as io
    from .reader_stats import Meter
    from .reader_media import Batch
    from .kqueue_watch import Watch, PROFILES
    from .poll_guard import fingerprint, stamp
    from .shard_router import ReadError, Request, ShardRouter
else:
    import snapshot_io as io
    from reader_stats import Meter
    from reader_media import Batch
    from kqueue_watch import Watch, PROFILES
    from poll_guard import fingerprint, stamp
    from shard_router import ReadError, Request, ShardRouter


CAPABILITIES = {
    'contracts': ['ordered_sync_v1'],
    'features': ['sync_batch_v1', 'change_stream_v1', 'io_stats_v1', 'media_batch_v1'],
}
FAULTS = {
    'media_invalid',
    'source_missing',
    'source_gap',
    'source_collision',
    'shard_uncovered',
    'snapshot_unstable',
    'snapshot_limited',
    'lease_timeout',
    'invalid_params',
    'method_not_found',
    'parse_error',
    'invalid_request',
    'reader_error',
}


def fault(exc):
    code = getattr(exc, 'code', None)
    return code if code in FAULTS else 'reader_error'


class Lease:
    """Serialize SQLite calls with timeout cleanup, even if Python decoding stalls."""

    def __init__(self, conn, stack, deadline):
        self.conn, self.stack, self.deadline = conn, stack, deadline
        self.lock = threading.Lock()
        self.timer = threading.Timer(max(0, deadline - time.monotonic()), self.expire)
        conn.set_progress_handler(self.expired, 500)
        self.timer.start()

    def expired(self):
        return time.monotonic() >= self.deadline

    def expire(self):
        with self.lock:
            self.stack.close()

    def close(self):
        self.timer.cancel()
        self.timer.join()
        self.expire()

    def call(self, fn, *args):
        with self.lock:
            if self.expired():
                raise ReadError('lease_timeout')
            return fn(*args)

    def execute(self, *args):
        return Cursor(self, self.call(self.conn.execute, *args))


class Cursor:
    def __init__(self, lease, cursor):
        self.lease, self.cursor = lease, cursor

    def __iter__(self):
        return self

    def __next__(self):
        return self.lease.call(next, self.cursor)

    def fetchone(self):
        return self.lease.call(self.cursor.fetchone)

    def fetchall(self):
        return self.lease.call(self.cursor.fetchall)


class Sources:
    """One instance per configuration generation. No key material crosses IPC."""

    def __init__(self, reader, config, directory, stats):
        self.reader, self.directory, self.stats = reader, directory, stats
        self.db = reader.DatabaseSet(config)
        self.self_username = self.db.self_username
        self.observe_snapshot = None
        self.cache = {}
        self.discovered = set()
        self.version = self.signature()

    def signature(self):
        try:
            keys = stamp(self.db.keys_path)
        except FileNotFoundError:
            keys = None
        return stamp(self.db.config_path), keys

    def paths(self):
        paths = set(self.db.message_dbs)
        if not paths or any(not p.is_absolute() for p in paths):
            raise ReadError('shard_uncovered')
        for directory in {p.parent for p in paths}:
            paths.update(p for p in directory.iterdir() if p.suffix.lower() == '.db')
        if self.discovered - paths or any(p.is_symlink() or not p.is_file() for p in paths):
            raise ReadError('shard_uncovered')
        self.discovered = paths
        return sorted(paths)

    def contact_index(self):
        return self.db.contact_index()

    @contextmanager
    def snapshot_shard(self, path, *, drain=False):
        deadline = time.monotonic() + (5 if drain else 0.95)
        try:
            with ExitStack() as stack:
                copy = stack.enter_context(io.snapshot(path, self.directory, stats=self.stats))
                if self.observe_snapshot is not None:
                    stack.enter_context(self.observe_snapshot(copy))
                self.stats['snapshots'] += 1
                self.stats['snapshot_mode'] = 'snapshot_limited' if copy.parent.name == 'limited' else None
                self.stats['limited_snapshots' if copy.parent.name == 'limited' else 'clones'] += 1
                self.stats['snapshot_bytes'] += copy.stat().st_size
                wal = Path(str(copy) + '-wal')
                if wal.exists():
                    self.stats['snapshot_bytes'] += wal.stat().st_size
                with copy.open('rb') as stream:
                    identity = stamp(path)[:2], stream.read(16), self.version
                cached = self.cache.get(path)
                if cached and cached[0] == identity:
                    spec = cached[1]
                    self.stats['key_hits'] += 1
                else:
                    self.cache.pop(path, None)
                    raw = self.db.key_spec_for(path)
                    if not raw:
                        raise ReadError('shard_uncovered')
                    spec = self.db.validated_key_spec(raw, path.name)
                driver, _ = self.reader.sqlcipher_driver()
                conn = stack.enter_context(
                    closing(
                        driver.connect(
                            copy.resolve().as_uri() + '?mode=rw',
                            uri=True,
                            timeout=0,
                            check_same_thread=False,
                        )
                    )
                )
                conn.row_factory = driver.Row
                with closing(Lease(conn, stack, deadline)) as lease:
                    lease.execute(f"""PRAGMA key="x'{spec['key']}'" """)
                    for name in (
                        'cipher_compatibility',
                        'cipher_page_size',
                        'kdf_iter',
                        'cipher_use_hmac',
                        'cipher_plaintext_header_size',
                        'cipher_hmac_algorithm',
                        'cipher_kdf_algorithm',
                    ):
                        if name in spec:
                            lease.execute(f'PRAGMA {name}={spec[name]}')
                    lease.call(io.configure, conn)
                    if not lease.execute('PRAGMA cipher_version').fetchone():
                        raise ReadError('shard_uncovered')
                    lease.execute('SELECT count(*) FROM sqlite_master').fetchone()
                    self.cache[path] = identity, spec
                    if time.monotonic() >= deadline:
                        raise ReadError('lease_timeout')
                    yield lease
                    if time.monotonic() >= deadline:
                        raise ReadError('lease_timeout')
        except io.SnapshotUnstable:
            raise
        except Exception as exc:
            code = fault(exc)
            if time.monotonic() >= deadline:
                code = 'lease_timeout'
            elif code == 'reader_error':
                code = 'shard_uncovered'
            if code == 'shard_uncovered':
                self.cache.pop(path, None)
            raise ReadError(code) from None


class Service:
    def __init__(self, reader, config, directory, profile_mode='balanced', interval=None):
        self.media = Batch()
        self.profile_mode, self.interval = profile_mode, interval
        self.meter = Meter()
        self.reader, self.config, self.directory = reader, config, directory
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.stats = Counter(
            snapshots=0,
            snapshot_bytes=0,
            max_probes=0,
            noise_filtered=0,
            wal_bytes=0,
            large_wal_warning=False,
            classes={},
        )
        self.router = ShardRouter(reader, directory, self.stats)
        self.db = None
        self.subscribers = {}
        self.warning = None

    def invalidate(self):
        self.media.close()
        self.router.invalidate()
        if self.db is not None:
            self.db.cache.clear()
            # Break the connect hook cycle when discarding this generation.
            del self.db.db.connect
            self.db = None

    def sources(self):
        try:
            if self.db is None or self.db.signature() != self.db.version:
                self.invalidate()
                before = stamp(self.config)
                db = Sources(self.reader, self.config, self.directory, self.stats)
                # The first load locates keys_path. Fence both files around the authoritative load.
                version = db.version
                db = Sources(self.reader, self.config, self.directory, self.stats)
                if version != db.version:
                    raise ReadError('snapshot_unstable')
                if db.version[0] != before:
                    raise ReadError('snapshot_unstable')
                db.db.connect = db.snapshot_shard
                self.db = db
            return self.db.version, self.db.paths()
        except ReadError:
            raise
        except Exception:
            self.invalidate()
            raise ReadError('shard_uncovered') from None

    def wal_stats(self, sample):
        sizes = [wal[2] for path, (_, wal) in sample.items() if wal and
                 (path not in self.router.shards or self.router.shards[path].kind != 'EXCLUDED')]
        self.stats['wal_bytes'] = sum(sizes)
        self.stats['large_wal_warning'] = any(n > 64 * 1024**2 for n in sizes)
        return self.stats['large_wal_warning']

    def scan(self, requests, **options):
        for attempt in range(2):
            try:
                version, paths = self.sources()
                self.wal_stats({p: fingerprint(p) for p in paths})
                result = self.router.run(self.db, requests, **options)
                if version != self.db.signature():
                    raise ReadError('snapshot_unstable')
                self.warning = None
                return result
            except Exception as exc:
                self.warning = fault(exc)
                if attempt or self.warning not in ('shard_uncovered', 'snapshot_unstable'):
                    raise ReadError(self.warning) from None

    def dispatch(self, method, params):
        if method == 'capabilities':
            return CAPABILITIES
        if method == 'shutdown':
            self.stop.set()
            return True
        with self.lock:
            if method == 'health':
                return {'ok': self.warning is None, 'warning': self.warning}
            if method == 'stats.io':
                return self.meter.report(self)
            if method == 'stats.capture':
                return self.meter.record(params.get('samples'))
            if method in ('media.resolve', 'media.batch'):
                try:
                    if method == 'media.batch' and set(params) != {'requests'}:
                        raise ReadError('invalid_params')
                    self.sources()
                    items = [params] if method == 'media.resolve' else params.get('requests')
                    values = self.media.resolve(self.db, items)
                    return values[0] if method == 'media.resolve' else values
                except Exception as exc:
                    self.media.close()
                    if fault(exc) != 'invalid_params':
                        self.warning = fault(exc)
                    raise ReadError(fault(exc)) from None
            try:
                if method == 'sync.page':
                    requests = [Request(**params)]
                elif method == 'sync.batch':
                    requests = [Request(**r) for r in params['requests']]
                elif method == 'watch.subscribe':
                    if not isinstance(params['talkers'], list):
                        raise ValueError
                    requests = [Request(t) for t in params['talkers']]
                else:
                    raise ReadError('method_not_found')
                if not requests or len(requests) != len({r.talker for r in requests}):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise ReadError('invalid_params') from None
            if method == 'watch.subscribe':
                stream = queue.Queue(maxsize=1)
                self.subscribers[stream] = self.scan(requests, probe=True)
                return stream
            pages = self.scan(requests, drain=method == 'sync.batch')
            return self.reader.json_safe(pages[0][0] if method == 'sync.page' else pages)

    def notify(self):
        with self.lock:
            if not self.subscribers:
                return None
            talkers = {t for baseline in self.subscribers.values() for t in baseline}
            current = self.scan([Request(t) for t in talkers], probe=True)
            growth = False
            for stream, baseline in self.subscribers.items():
                if any(current[t] < n for t, n in baseline.items()):
                    raise ReadError('source_gap')
                if any(current[t] > n for t, n in baseline.items()):
                    growth = True
                    baseline.update({t: current[t] for t in baseline})
                    if not stream.full():
                        stream.put_nowait(True)
            return growth

    def watch_error(self, exc):
        with self.lock:
            self.warning = fault(exc)
            for stream in self.subscribers:
                if not stream.full():
                    stream.put_nowait(self.warning)


def peer_uid(sock):
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if ctypes.CDLL(None).getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise PermissionError
    return uid.value


def error(code):
    return {
        'code': {
            'parse_error': -32700,
            'invalid_request': -32600,
            'method_not_found': -32601,
            'invalid_params': -32602,
        }.get(code, -32000),
        'message': code,
    }


class Handler(socketserver.StreamRequestHandler):
    def send(self, **data):
        self.wfile.write(json.dumps(dict(jsonrpc='2.0', **data), allow_nan=False).encode() + b'\n')

    def stream(self, stream):
        service = self.server.service
        try:
            self.send(id=self.ident, result={'subscribed': True})
            while not service.stop.is_set():
                if select.select([self.connection], [], [], 0)[0]:
                    return
                try:
                    item = stream.get(timeout=0.25)
                except queue.Empty:
                    continue
                if item is not True:
                    self.send(method='watch.error', params=error(item))
                    return
                self.send(method='watch.change', params={'change': True})
        finally:
            with service.lock:
                service.subscribers.pop(stream, None)

    def handle(self):
        self.connection.settimeout(10)
        while not self.server.service.stop.is_set():
            line = self.rfile.readline(1024 * 1024)
            if not line or not line.endswith(b'\n'):
                return
            self.ident = None
            try:
                req = json.loads(line)
                if (
                    not isinstance(req, dict)
                    or req.get('jsonrpc') != '2.0'
                    or type(req.get('id')) not in (str, int)
                    or not isinstance(req.get('method'), str)
                ):
                    raise ReadError('invalid_request')
                self.ident = req['id']
                params = req.get('params', {})
                if not isinstance(params, dict):
                    raise ReadError('invalid_params')
                result = self.server.service.dispatch(req['method'], params)
                if isinstance(result, queue.Queue):
                    return self.stream(result)
                self.send(id=self.ident, result=result)
            except (ValueError, RecursionError):
                self.send(id=self.ident, error=error('parse_error'))
            except Exception as exc:
                self.send(id=self.ident, error=error(fault(exc)))


class Server(socketserver.ThreadingUnixStreamServer):
    def verify_request(self, request, address):
        try:
            return peer_uid(request) == os.getuid()
        except Exception:
            return False

    def handle_error(self, request, address):
        # Never let socketserver print upstream exception text.
        self.service.stats['connection_errors'] += 1


@contextmanager
def singleton(directory):
    directory = io.private(directory)
    if stat.S_IMODE(directory.lstat().st_mode) != 0o700:
        raise PermissionError
    fd = os.open(directory / 'reader.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+'):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / 'reader.sock'
        if path.is_symlink():
            raise PermissionError
        if path.exists():
            if not path.is_socket() or path.stat().st_uid != os.getuid():
                raise PermissionError
            with socket.socket(socket.AF_UNIX) as check:
                check.settimeout(0.2)
                try:
                    check.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise BlockingIOError
        io.reap_orphans(directory)
        yield path


@contextmanager
def endpoint(path, service):
    with ExitStack() as stack:
        server = Server(str(path), Handler, bind_and_activate=False)
        server.service = service
        stack.enter_context(server)
        server.server_bind()
        stack.callback(path.unlink, missing_ok=True)
        path.chmod(0o600)
        server.server_activate()
        yield server


def serve(reader, config, directory, profile_mode='balanced', interval=None):
    with singleton(directory) as path, ExitStack() as stack:
        if not io.doctor(directory)['ok']:
            raise ReadError('snapshot_unstable')
        service = Service(reader, config, directory, profile_mode, interval)
        stack.callback(service.invalidate)
        watch = Watch(service)
        stack.callback(watch.nodes.close)
        server = stack.enter_context(endpoint(path, service))
        thread = threading.Thread(target=watch.run)
        thread.start()
        stack.callback(thread.join)
        stack.callback(service.stop.set)
        server.timeout = 0.2
        while not service.stop.is_set():
            server.handle_request()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(prog='w2f-readerd')
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--profile-mode', choices=PROFILES, default='balanced')
    parser.add_argument('--interval', type=float)
    args = parser.parse_args()
    try:
        import rion_wechat_reader

        serve(rion_wechat_reader, args.config, args.runtime, args.profile_mode, args.interval)
    except Exception as exc:
        sys.exit(fault(exc))
