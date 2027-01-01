"""Private atomic staging. Deduplicate only within one destination directory."""

import hashlib
import os
from pathlib import Path
import sys
import threading
import uuid
from collections import OrderedDict

_cache = OrderedDict()
_lock = threading.Lock()


def copy(source, destination, limit=None):
    destination = Path(destination)
    tmp = destination.with_name('.copy-' + uuid.uuid4().hex)
    # A scoped caller can pin every component with openat before staging.
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    fd = os.dup(source) if isinstance(source, int) else os.open(source, flags)
    with os.fdopen(fd, 'rb') as src:
        before = os.fstat(src.fileno())
        if limit is not None and before.st_size > limit:
            raise OverflowError
        try:
            if sys.platform == 'darwin' and before.st_dev == tmp.parent.stat().st_dev:
                from integrations.snapshot_io import clone
                directory = os.open(tmp.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    clone(src.fileno(), directory, tmp.name)
                    tmp.chmod(0o600)
                except OSError:
                    tmp.unlink(missing_ok=True)
                finally:
                    os.close(directory)
            if not tmp.exists():
                with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                                       | getattr(os, 'O_BINARY', 0), 0o600), 'wb') as out:
                    remaining = before.st_size
                    while remaining:
                        data = src.read(min(remaining, 1024 * 1024))
                        if not data:
                            raise OSError
                        out.write(data)
                        remaining -= len(data)
            after = os.fstat(src.fileno())
            if (before.st_size != tmp.stat().st_size or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns):
                raise OSError
            with tmp.open('r+b') as out:
                os.fsync(out.fileno())
            os.replace(tmp, destination)
        finally:
            tmp.unlink(missing_ok=True)


def decoded(destination, data, source=None):
    """Keep independent names/lifetimes for pruning and uncertain receipts."""
    path = Path(destination)
    digest = hashlib.sha256(data).hexdigest()
    key = path.parent.resolve(), digest
    tmp = path.with_name('.stage-' + uuid.uuid4().hex)
    with _lock:
        previous = _cache.pop(key, None)
        try:
            if previous and not previous.is_symlink() and previous.is_file():
                try:
                    if previous.stat().st_size == len(data) and hashlib.sha256(previous.read_bytes()).hexdigest() == digest:
                        os.link(previous, tmp)
                except OSError:
                    pass
            if not tmp.exists() and source is not None and sys.platform == 'darwin':
                try:
                    if source.stat().st_size == len(data) and hashlib.sha256(source.read_bytes()).hexdigest() == digest:
                        copy(source, tmp, len(data))
                        if hashlib.sha256(tmp.read_bytes()).hexdigest() != digest:
                            tmp.unlink()
                except (OverflowError, OSError):
                    tmp.unlink(missing_ok=True)
            if not tmp.exists():
                with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                                       | getattr(os, 'O_BINARY', 0), 0o600), 'wb') as out:
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
            os.replace(tmp, path)
            _cache[key] = path
            if len(_cache) > 512:
                _cache.popitem(last=False)
        finally:
            tmp.unlink(missing_ok=True)
    return digest
