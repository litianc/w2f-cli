"""Structured metadata for ordinary WeChat file shares (including type 74)."""
import hashlib
import re
import os
import stat
import sys
from pathlib import Path
import xml.etree.ElementTree as ET

MAX_FILE_BYTES = 100 * 1024 * 1024


def file_share(row, *, with_type=False):
    for field in ('content', 'text'):
        raw = str(row.get(field) or '').strip()
        if not raw.startswith('<') or '<!DOCTYPE' in raw.upper():
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        app = root if root.tag == 'appmsg' else root.find('appmsg')
        if app is None or (app.findtext('type') or '').strip() not in {'6', '74'}:
            continue
        title = (app.findtext('title') or '').strip()
        size = (app.findtext('appattach/totallen') or '').strip()
        digest = (app.findtext('md5') or app.findtext('appattach/filemd5') or '').strip().lower()
        result = {'name': title, 'size': int(size) if re.fullmatch(r'[0-9]{1,15}', size) else 0,
                  'md5': digest if re.fullmatch(r'[a-f0-9]{32}', digest) else ''}
        if with_type:
            result['app_type'] = int(app.findtext('type'))
        return result
    return None


def safe_filename(name):
    name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', '_', name).strip(' .')
    if not name:
        return 'attachment.bin'
    # Keep the extension and leave room for filesystem UTF-8 byte limits.
    stem, dot, suffix = name.rpartition('.')
    if not dot or len(suffix) > 16:
        stem, dot, suffix = name, '', ''
    while len((stem + dot + suffix).encode()) > 220:
        stem = stem[:-1]
    return stem + dot + suffix


def _linked(path):
    info = path.lstat()
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def local_prefix(path):
    """Normalize only known macOS system prefixes, never user components."""
    if sys.platform == 'darwin' and path.anchor == '/' and path.parts[1:2] in (('var',), ('tmp',)):
        prefix = Path('/', path.parts[1])
        if prefix.resolve() == Path('/private', path.parts[1]):
            return Path('/private', *path.parts[1:])
    return path


def safe_local(path, roots=None):
    """Trust only the configured root alias, never a link beneath it."""
    try:
        path = Path(path)
        if not path.is_absolute() or '..' in path.parts:
            return False
        if roots is None:
            # Unscoped POSIX paths may have system aliases such as /var and /tmp.
            return (not _linked(path) and path.is_file()
                    and (os.name != 'nt' or not any(_linked(p) for p in path.parents)))
        if not isinstance(roots, (list, tuple)):
            return False
        path = local_prefix(path)
        for value in roots:
            root = local_prefix(Path(value))
            if not root.is_absolute() or '..' in root.parts:
                continue
            canonical = root.resolve()
            for prefix in (root, canonical):
                if not path.is_relative_to(prefix) or path == prefix:
                    continue
                current = prefix
                for part in path.relative_to(prefix).parts:
                    current /= part
                    if _linked(current):
                        return False
                return path.is_file() and path.resolve(strict=True).is_relative_to(canonical)
        return False
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def matches_file(path, metadata, *, roots=None):
    try:
        path = Path(path)
        size, digest = metadata['size'], metadata['md5']
        if (type(size) is not int or not 0 < size <= MAX_FILE_BYTES
                or not re.fullmatch('[a-f0-9]{32}', digest) or not safe_local(path, roots)):
            return False
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(path, flags), 'rb') as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size != size:
                return False
            computed = hashlib.md5()
            remaining = size
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                if not chunk:
                    return False
                computed.update(chunk)
                remaining -= len(chunk)
            after = path.stat()
            return (computed.hexdigest() == digest and os.path.samestat(before, after)
                    and after.st_size == size and before.st_mtime_ns == after.st_mtime_ns
                    and safe_local(path, roots))
    except (OSError, TypeError, KeyError, ValueError):
        return False
