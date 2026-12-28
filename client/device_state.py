"""Private v0.5 state. Choose locks by host OS, never by CLI platform selection."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import secrets
import stat

from client.collector import CollectionError


def unsafe():
    return CollectionError("pairing_directory", "请使用独立的私有目录和仅当前用户可读写的普通文件")


def busy():
    return CollectionError("state_busy", "另一进程正在使用设备状态，请稍后重试")


class _Posix:
    lock_name = None

    def check_path(self, path):
        # macOS exposes /tmp and /var as system-owned aliases. Never follow
        # a user-controlled link while locating the state directory.
        for parent in reversed(path.parents):
            try:
                info = parent.lstat()
            except FileNotFoundError:
                break
            if stat.S_ISLNK(info.st_mode) and not (
                    info.st_uid == 0 and str(parent) in ("/tmp", "/var")):
                raise unsafe()
            if stat.S_ISDIR(info.st_mode) and (
                    info.st_uid not in (0, os.geteuid())
                    or (parent == path.parent and info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                raise unsafe()

    def __init__(self):
        self.flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        try:
            import fcntl
        except ModuleNotFoundError as exc:
            if exc.name != "fcntl" or os.uname().sysname not in ("Darwin", "Linux"):
                raise
            # Same kernel flock namespace as the original POSIX client. Never
            # substitute a separate lock file when only the Python module is absent.
            import ctypes
            flock = ctypes.CDLL(None, use_errno=True).flock
            flock.argtypes = (ctypes.c_int, ctypes.c_int)
            flock.restype = ctypes.c_int

            def acquire(fd):
                if flock(fd, 2 | 4):  # LOCK_EX | LOCK_NB on Darwin and Linux
                    number = ctypes.get_errno()
                    raise OSError(number, os.strerror(number))
            self.acquire = acquire
        else:
            flags = fcntl.LOCK_EX | fcntl.LOCK_NB
            self.acquire = lambda fd: fcntl.flock(fd, flags)

    def mkdir(self, path):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)

    def create_file(self, path):
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)

    def verify(self, path, info, directory):
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise unsafe()

    @contextmanager
    def lock(self, root):
        fd = os.open(root, self.flags)
        try:
            try:
                self.acquire(fd)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise busy() from None
                raise CollectionError("state_protection_unavailable", "无法锁定设备状态") from None
            if not os.path.samestat(os.fstat(fd), root.lstat()):
                raise unsafe()
            yield
        finally:
            os.close(fd)


def _backend():
    if os.name == "nt":
        from client.windows_state import WindowsState
        return WindowsState()
    if os.name == "posix":
        return _Posix()
    raise ImportError()


def backend():
    try:
        return _backend()
    except (ImportError, AttributeError, OSError):
        raise CollectionError("state_protection_unavailable", "缺少本机锁或私有权限支持，不能使用设备状态") from None


def _check(path, provider, *, directory=False):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or (not directory and info.st_nlink != 1)):
        raise unsafe()
    provider.verify(path, info, directory)
    return info


def read_private(path):
    path = Path(path)
    provider = backend()
    if os.name == "nt":
        provider.check_path(path)
    info = _check(path, provider)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise unsafe()
        return stream.read()


def private_json(path):
    return json.loads(read_private(path).decode("utf-8"))


def atomic_write(path, data):
    """Only called under the device lock. Flush before replacing in the same directory."""
    provider = backend()
    name = path.parent / f".w2f-{secrets.token_hex(16)}.tmp"
    fd = provider.create_file(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            _check(name, provider)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if os.name == "posix":
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    finally:
        name.unlink(missing_ok=True)


def database_path(root):
    path = root / "relay.sqlite3"
    provider = backend()
    if not path.exists():
        os.close(provider.create_file(path))
    _check(path, provider)
    return path


@contextmanager
def locked(root, *, create=False, before_create=None):
    provider = backend()
    if not root.is_absolute() or root == root.parent or ".." in root.parts:
        raise unsafe()
    provider.check_path(root)
    if create and not root.exists():
        if before_create is not None:
            before_create()
        provider.mkdir(root)
        provider.check_path(root)
    _check(root, provider, directory=True)
    with provider.lock(root):
        _check(root, provider, directory=True)
        # Include SQLite journals, WAL and SHM before SQLite can replay any of them.
        for item in root.iterdir():
            if item.name == provider.lock_name:
                continue
            if item.name.lower() in {"collector.sqlite3", "cloud.json"}:
                raise unsafe()
            _check(item, provider)
        yield
