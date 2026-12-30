"""Private, short-lived Darwin snapshots. Never open the live database with SQLite."""

import ctypes
import errno
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from contextlib import contextmanager, ExitStack
from pathlib import Path

RETRIES = (0, 0.05, 0.15, 0.4)
BUDGET = 2_000_000_000
WAL_ABSENT, WAL_EMPTY, WAL_VALID = 'absent', 'empty', 'valid'


class SnapshotUnstable(RuntimeError):
    code = 'snapshot_unstable'


class Limited(SnapshotUnstable):
    code = 'snapshot_limited'


def root_dir():
    return Path(os.environ.get('W2F_SNAPSHOT_DIR', '~/Library/Caches/w2f/snap.noindex')).expanduser()


def private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SnapshotUnstable('unsafe_snapshot_directory')
    return path


def clone(fd, directory, name):
    fn = getattr(ctypes.CDLL(None, use_errno=True), 'fclonefileat', None)
    if fn is None:
        raise OSError(errno.ENOTSUP, 'clone unavailable')
    fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if fn(fd, directory, os.fsencode(name), 0):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _open(stack, path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise SnapshotUnstable('not_regular')
    return fd


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _wal(fd):
    if fd is None:
        return WAL_ABSENT, b''
    if not os.fstat(fd).st_size:
        return WAL_EMPTY, b''
    header = os.pread(fd, 32, 0)
    if len(header) != 32:
        raise SnapshotUnstable('partial_wal')
    return WAL_VALID, header


def _identity(path, fd):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if fd is None:
            return
        raise SnapshotUnstable('removed') from None
    if fd is None or not os.path.samestat(info, os.fstat(fd)):
        raise SnapshotUnstable('replaced')


def _fence(source, db, before, wal, state, target, strict=False):
    _identity(source, db)
    _identity(Path(str(source) + '-wal'), wal)
    after = _stamp(os.fstat(db))
    if strict or state[0] != WAL_VALID:
        if before != after:
            raise SnapshotUnstable('db_changed')
    if after[2] < before[2] or target.stat().st_size < before[2]:
        raise SnapshotUnstable('db_truncated')
    with ExitStack() as stack:
        copy = _open(stack, str(target) + '-wal') if wal is not None else None
        if _wal(copy) != state or _wal(wal) != state:
            raise SnapshotUnstable('wal_epoch_changed')


def reap_orphans(root):
    # Remove only abandoned private clones. A live process always owns its PID.
    for path in root.glob('snap-*-*'):
        try:
            pid = int(path.name.split('-')[1])
            if pid > 0:
                os.kill(pid, 0)
        except ProcessLookupError:
            if not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
        except (ValueError, OverflowError, PermissionError):
            pass


@contextmanager
def _scratch(root):
    reap_orphans(root)
    with tempfile.TemporaryDirectory(dir=root, prefix=f'snap-{os.getpid()}-') as tmp:
        yield Path(tmp) / 'snap.db'


def _save(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _load(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def _transfer(fd, path, offset, end):
    with path.open('r+b' if offset else 'wb') as out:
        out.seek(offset)
        while offset < end:
            chunk = os.pread(fd, min(end - offset, 1024 * 1024), offset)
            if not chunk:
                raise SnapshotUnstable('short_read')
            out.write(chunk)
            offset += len(chunk)
        out.truncate(end)


def _prefix(fd, path, size):
    # RESTART can overwrite frames in place. Never trust length alone.
    if not path.exists() or path.stat().st_size > size:
        return 0
    with path.open('rb') as cached:
        pos = 0
        while chunk := cached.read(1024 * 1024):
            if chunk != os.pread(fd, len(chunk), pos):
                return 0
            pos += len(chunk)
        return pos


@contextmanager
def _fallback(root, source, db, before, wal, state):
    import fcntl

    key = hashlib.sha256(os.fsencode(source.absolute())).hexdigest()
    cache = private(root / 'limited')
    target = cache / (key + '.db')
    tail = Path(str(target) + '-wal')
    meta = cache / (key + '.json')
    ledger = cache / 'budget.json'
    # Pin this shard through connection close. The global budget lock only
    # covers reservation, so a reader can open contacts inside a message scan.
    with (cache / (key + '.lock')).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SnapshotUnstable('cache_busy') from None
        now = time.time()
        day = int(now // 86400)
        info = _load(meta)
        wstat = list(_stamp(os.fstat(wal))) if wal is not None else None
        base = list(before)
        reuse = info.get('base') == base and target.exists() and target.stat().st_size == base[2]
        complete = (tail.exists() and tail.stat().st_size == wstat[2]) if wstat else not tail.exists()
        if not reuse or not complete or info.get('wal') != wstat:
            if now < info.get('next', 0):
                raise Limited('copy_rate_limited')
            size = wstat[2] if wstat else 0
            offset = _prefix(wal, tail, size) if size and reuse else 0
            cost = (0 if reuse else base[2]) + size - offset
            with (cache / 'guard').open('a') as budget_lock:
                fcntl.flock(budget_lock, fcntl.LOCK_EX)
                usage = _load(ledger)
                spent = usage.get('bytes', 0) if usage.get('day') == day else 0
                if cost + spent > BUDGET:
                    step = min(info.get('step', 0), 2)
                    info.update(next=now + (60, 300, 900)[step], step=step + 1)
                    _save(meta, info)
                    raise Limited('copy_budget_exhausted')
                # Reserve before writing. An interrupted copy can never be a cache hit.
                _save(ledger, dict(day=day, bytes=spent + cost))
            _save(meta, dict(next=now + 60))
            if not reuse:
                _transfer(db, target, 0, base[2])
            if wal is None:
                tail.unlink(missing_ok=True)
            else:
                _transfer(wal, tail, offset, size)
            _fence(source, db, before, wal, state, target, strict=True)
            if wal is not None and list(_stamp(os.fstat(wal))) != wstat:
                raise SnapshotUnstable('wal_changed')
            _save(meta, dict(base=base, wal=wstat, next=now + 60))
        else:
            _fence(source, db, before, wal, state, target, strict=True)
        print('w2f: snapshot_limited (60s, 2GB/day)', file=sys.stderr)
        yield target


@contextmanager
def snapshot(source, root=None, *, allow_copy=True, stats=None):
    root = private(root or root_dir())
    source = Path(source)
    for delay in RETRIES:
        if stats is not None:
            stats['snapshot_attempts'] += 1
            if delay:
                stats['fence_retries'] += 1
        if delay:
            time.sleep(delay)
        with ExitStack() as stack:
            try:
                db = _open(stack, source)
                before = _stamp(os.fstat(db))
                try:
                    wal = _open(stack, str(source) + '-wal')
                except FileNotFoundError:
                    wal = None
                state = _wal(wal)
                target = stack.enter_context(_scratch(root))
                directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
                stack.callback(os.close, directory)
                try:
                    clone(db, directory, target.name)
                    if wal is not None:
                        clone(wal, directory, target.name + '-wal')
                except OSError as exc:
                    if not allow_copy or exc.errno not in (errno.EXDEV, errno.ENOTSUP):
                        raise
                    target = stack.enter_context(_fallback(root, source, db, before, wal, state))
                else:
                    _fence(source, db, before, wal, state, target)
            except Limited:
                raise
            except (FileNotFoundError, SnapshotUnstable) as exc:
                reason = str(exc) if isinstance(exc, SnapshotUnstable) else 'source_missing'
                continue
            # Caller exceptions must never restart the generator.
            yield target
            return
    raise SnapshotUnstable(reason)


def no_checkpoint(conn):
    import sqlite3

    op = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', 1006)
    if hasattr(conn, 'setconfig') and hasattr(conn, 'getconfig'):
        conn.setconfig(op, True)
        if conn.getconfig(op):
            return
    elif sys.implementation.name == 'cpython' and not hasattr(sys, 'getobjects'):
        # Only the known CPython pysqlite layout: PyObject_HEAD, sqlite3 *db.
        # Resolve the symbol in the exact extension that owns this connection.
        import importlib

        mod = type(conn).__module__.split('.')[0]
        if mod in ('sqlite3', 'sqlcipher3', 'pysqlcipher3'):
            driver = importlib.import_module('_sqlite3' if mod == 'sqlite3' else mod + '._sqlite3')
            fn = getattr(ctypes.CDLL(driver.__file__), 'sqlite3_db_config', None)
            if (
                fn
                and type(conn) is driver.Connection
                and object.__basicsize__ == 2 * ctypes.sizeof(ctypes.c_void_p)
            ):
                ptr = ctypes.c_void_p.from_address(id(conn) + object.__basicsize__)
                fn.argtypes = [ctypes.c_void_p, ctypes.c_int]  # fixed part of variadic ABI
                result = ctypes.c_int()
                for value in (1, -1):
                    if (
                        not ptr.value
                        or fn(ptr, op, ctypes.c_int(value), ctypes.byref(result))
                        or result.value != 1
                    ):
                        break
                else:
                    return
    raise SnapshotUnstable('no_ckpt_on_close_unavailable')


def configure(conn):
    no_checkpoint(conn)
    for key, value, expected in (
        ('locking_mode', 'EXCLUSIVE', 'exclusive'),
        ('temp_store', 'MEMORY', 2),
        ('wal_autocheckpoint', 0, 0),
        ('query_only', 'ON', 1),
    ):
        conn.execute(f'PRAGMA {key}={value}')
        if conn.execute(f'PRAGMA {key}').fetchone()[0] != expected:
            raise SnapshotUnstable('pragma_' + key)


@contextmanager
def provider(source, legacy, error):
    if sys.platform != 'darwin':
        with legacy(source) as target:
            yield target
        return
    try:
        with snapshot(source) as target:
            yield target
    except SnapshotUnstable as exc:
        raise error(str(exc), exc.code) from None
    except OSError:
        raise error('snapshot_io_error', 'snapshot_unstable') from None


def _apfs(path):
    # Darwin <sys/mount.h>, struct statfs64. Use the versioned ABI so the
    # filesystem check needs no shell, external command or mount listing.
    class StatFS64(ctypes.Structure):
        _fields_ = [
            ('block_size', ctypes.c_uint32), ('io_size', ctypes.c_int32),
            ('counts', ctypes.c_uint64 * 5), ('fsid', ctypes.c_int32 * 2),
            ('owner', ctypes.c_uint32), ('kind', ctypes.c_uint32),
            ('flags', ctypes.c_uint32), ('subtype', ctypes.c_uint32),
            ('fstypename', ctypes.c_char * 16), ('mount_names', ctypes.c_char * 2048),
            ('extended_and_reserved', ctypes.c_uint32 * 8),
        ]

    info = StatFS64()
    fn = getattr(ctypes.CDLL(None), 'statfs64', None)
    if fn is None:
        return False
    fn.argtypes = (ctypes.c_char_p, ctypes.POINTER(StatFS64))
    return fn(os.fsencode(path), ctypes.byref(info)) == 0 and info.fstypename == b'apfs'


def doctor(root=None):
    """Exercise the actual provider with a synthetic, uncheckpointed WAL."""
    import sqlite3
    from contextlib import closing

    report = dict(
        ok=False,
        fclonefileat=hasattr(ctypes.CDLL(None), 'fclonefileat'),
        same_volume=False,
        apfs=False,
        no_shm=False,
        unchanged=False,
        cleanup=False,
    )
    if sys.platform != 'darwin':
        return dict(report, reason='macOS_required')
    try:
        root = private(root or root_dir())
        report['residue'] = len(list(root.glob('snap-*-*')))
        report['limited_cache'] = (root / 'limited').exists()
        report['apfs'] = _apfs(root)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            source = Path(tmp) / 'probe.db'
            with closing(sqlite3.connect(source, isolation_level=None)) as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('PRAGMA wal_autocheckpoint=0')
                db.execute('CREATE TABLE probe(n)')
                db.execute('INSERT INTO probe VALUES(42)')
                report['same_volume'] = source.stat().st_dev == root.stat().st_dev
                with snapshot(source, root, allow_copy=False) as target:
                    shm = Path(str(target) + '-shm')
                    before = target.read_bytes()
                    with closing(sqlite3.connect(target.as_uri() + '?mode=rw', uri=True)) as conn:
                        configure(conn)
                        report['wal_read'] = conn.execute('SELECT n FROM probe').fetchone() == (42,)
                        report['no_shm'] = not shm.exists()
                    report['unchanged'] = before == target.read_bytes()
                    report['no_shm'] &= not shm.exists()
                report['cleanup'] = not target.parent.exists()
        report['ok'] = all(
            report[k]
            for k in ('fclonefileat', 'apfs', 'same_volume', 'no_shm', 'unchanged', 'cleanup', 'wal_read')
        )
    except SnapshotUnstable as exc:
        report['reason'] = str(exc)
    except (OSError, sqlite3.Error) as exc:
        report['reason'] = type(exc).__name__
    return report
