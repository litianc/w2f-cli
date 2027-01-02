"""Optional WxCDN transport. Never accepts an XML message or a decryption key."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
import stat
import sys
import time
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

BASE_URL = 'https://wxcdn.c3o.re'
CONFIG_KEYS = {'macos_wxcdn_' + field for field in (
    'enabled', 'base_url', 'media_types', 'source_account', 'wxid', 'account_dir',
    'max_bytes', 'timeout_seconds',
)}
TOKEN_LIMIT = 64 * 1024
FILE_ID = re.compile(r'(?:[0-9a-fA-F]{2}){17,1024}')


def endpoint(value):
    # No arbitrary hostname, userinfo, path, percent escapes, query or fragment.
    if value == BASE_URL:
        return value
    if (not re.fullmatch(r'https?://(?:127\.0\.0\.1|\[::1\]):[1-9][0-9]{0,4}', value)
            or urlsplit(value).port is None):
        raise ValueError
    return value


def request(origin, method, path, headers, body, limit, deadline):
    """Direct, verified TLS. No implicit proxy, redirect, cookies or retries."""
    url = urlsplit(endpoint(origin))
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError
    if url.scheme == 'https':
        conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=timeout,
                                           context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=timeout)
    conn.set_debuglevel(0)
    try:
        conn.request(method, path, body, headers)
        with conn.getresponse() as response:
            if response.status != 200:
                return response.status, response.getheader('Retry-After'), b''
            length = response.getheader('Content-Length')
            if length is not None and not 0 < int(length) <= limit:
                raise ValueError
            data = bytearray()
            while len(data) <= limit and time.monotonic() < deadline:
                chunk = response.read1(min(65536, limit + 1 - len(data)))
                if not chunk:
                    if length is not None and len(data) != int(length):
                        raise ValueError
                    return 200, None, bytes(data)
                data.extend(chunk)
            raise ValueError
    finally:
        conn.close()


def local_path(path: Path) -> Path:
    """Expand only Darwin's two system aliases, without following any links."""
    if path.anchor != '/' or '..' in path.parts or len(path.parts) < 2:
        raise ValueError
    if sys.platform == 'darwin' and path.parts[1] in ('var', 'tmp'):
        return Path('/private').joinpath(*path.parts[1:])
    return path


@contextmanager
def directory(path: Path, *, private=False):
    """Pin each path component. Only the final private directory may be created."""
    path = local_path(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open('/', flags)
    try:
        for index, name in enumerate(path.parts[1:], 1):
            if private and index == len(path.parts) - 1:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if private and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError
        yield fd
    finally:
        os.close(fd)


def read(fd, name, limit, *, private=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or not 0 < info.st_size <= limit
                or private and stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError
        return data


def atomic(fd, name, data):
    tmp = '.' + secrets.token_hex(16)
    handle = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=fd)
        except FileNotFoundError:
            pass


def proof(wxid, config_dir):
    with directory(config_dir) as fd:
        fields = [
            ('weixinIDFolder', wxid.encode('ascii')),
            ('global_config', read(fd, 'global_config', 1024 * 1024)),
            ('global_config.crc', read(fd, 'global_config.crc', 4096)),
        ]
    boundary = secrets.token_hex(24)
    chunks = []
    for name, value in fields:
        disposition = f'Content-Disposition: form-data; name="{name}"'
        if name != 'weixinIDFolder':
            disposition += f'; filename="{name}"\r\nContent-Type: application/octet-stream'
        chunks.extend([f'--{boundary}\r\n{disposition}\r\n\r\n'.encode(), value, b'\r\n'])
    chunks.append(f'--{boundary}--\r\n'.encode())
    return {'Content-Type': f'multipart/form-data; boundary={boundary}'}, b''.join(chunks)


def retry_at(value):
    now = time.time()
    try:
        if value.isdecimal():
            return now + max(4, int(value))
        return max(now + 4, parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError, OverflowError, AttributeError):
        return now + 60


def bearer(value):
    if not re.fullmatch(r'[A-Za-z0-9._~+/-]{1,4096}={0,2}', value):
        raise ValueError
    return value


class Relay:
    """One account and origin. Serialize workers with a nonblocking directory lock."""

    def __init__(self, origin, account, wxid, source, transport, deadline):
        self.origin = endpoint(origin)
        self.wxid = wxid
        self.config_dir = account.parent / 'all_users' / 'config'
        identity = json.dumps([origin, str(account), wxid, source]).encode()
        self.scope = hashlib.sha256(identity).hexdigest()
        self.name = self.scope + '.json'
        self.transport = transport
        self.deadline = deadline

    def _save(self):
        atomic(self.fd, self.name, json.dumps(self.state, allow_nan=False).encode())

    def _exchange(self, method, path, headers, body, limit):
        try:
            if time.monotonic() >= self.deadline:
                raise TimeoutError
            status, retry, data = self.transport(self.origin, method, path, headers, body,
                                                  limit, self.deadline)
            if status == 200 and (not data or len(data) > limit):
                raise ValueError
        except Exception:
            self.state['pause'] = time.time() + 30
            self._save()
            raise
        if status not in (200, 401, 404):
            self.state['pause'] = (retry_at(retry) if status == 429 else
                                   time.time() + (3600 if status == 403 else 30))
            self._save()
        return status, data

    def _issue(self):
        now = time.time()
        if now < self.state.get('issue_after', 0) or time.monotonic() >= self.deadline:
            return None
        # Reserve the slot durably before I/O, including process interruption.
        self.state.update(issue_after=now + 30, token=None)
        self._save()
        headers, body = proof(self.wxid, self.config_dir)
        status, data = self._exchange('POST', '/token', headers, body, TOKEN_LIMIT)
        if status != 200:
            return None
        result = json.loads(data)
        token = bearer(result['token'])
        ttl = min(int(result.get('expires_in', 3600)), 86400)
        if ttl <= 0:
            return None
        self.state.update(token=token, expires=now + ttl, issue_after=now + 4)
        self._save()
        return token

    def download(self, fd, fileid, kind, limit):
        import fcntl

        if kind not in ('orig', 'normal') or not FILE_ID.fullmatch(fileid):
            raise ValueError
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.fd = fd
        try:
            self.state = json.loads(read(fd, self.name, TOKEN_LIMIT, private=True))
        except FileNotFoundError:
            self.state = {'scope': self.scope}
        now = time.time()
        if self.state['scope'] != self.scope or now < self.state.get('pause', 0):
            return None
        token = self.state.get('token') if self.state.get('expires', 0) > now else None
        # Only a rejected cached token can be refreshed within this attempt.
        for _ in range(2):
            cached = bool(token)
            if not token:
                token = self._issue()
            if not token:
                return None
            status, data = self._exchange('GET', f'/download?fileid={fileid}&type={kind}',
                                          {'Authorization': 'Bearer ' + bearer(token)}, None, limit)
            if status == 200:
                return data
            if status != 401:
                return None
            self.state['token'] = token = None
            if not cached:
                self.state['pause'] = time.time() + 30
            self._save()
            if not cached:
                return None
        return None
