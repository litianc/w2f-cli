"""One bounded, optional upgrade of an already staged ordinary group preview."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import sys
import threading
import time
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image, ImageChops, ImageFilter, ImageStat

from integrations import wxcdn_remote as remote

_GATE = threading.Lock()
_LOG = logging.getLogger(__name__)
_FORMATS = {'JPEG': 'jpg', 'PNG': 'png', 'GIF': 'gif', 'WEBP': 'webp', 'BMP': 'bmp'}


def _ticket(row):
    xml = row.get('content') or row.get('text')
    if not isinstance(xml, str) or len(xml) > 65536 or '<!' in xml or '\0' in xml:
        raise ValueError
    root = ET.fromstring(xml)
    if root.tag != 'msg' or len(root.findall('img')) != 1:
        raise ValueError
    image = root.find('img')
    value = image.get('aeskey', '')
    fileid = image.get('cdnbigimgurl', '')
    if (not re.fullmatch('[0-9a-fA-F]{32}', value) or not remote.FILE_ID.fullmatch(fileid)
            or value.lower() in fileid.lower()):
        raise ValueError
    return fileid, bytes.fromhex(value)


def _local_only(transport, secret):
    """Final outbound veto, including accidental collisions in opaque proof bytes."""
    marker = secret.hex().encode()

    def checked(origin, method, path, headers, body, limit, deadline):
        parts = (origin.encode(), path.encode(), repr(headers).encode(), body or b'')
        if any(secret in item or marker in item.lower() for item in parts):
            raise ValueError
        if body and re.search(rb'(?i)(?:(?:login|auth|aes|db|session|private)[_ -]?key|'
                              rb'(?:access|refresh|login)[_-]?token|password|bearer |key=)', body):
            _LOG.warning('中转验真材料疑含额外认证信息，已停止本次请求，请关闭插件并核查')
            raise ValueError
        response = transport(origin, method, path, headers, body, limit, deadline)
        if method == 'POST' and response[0] == 200:
            # Reject a collision before persisting the bearer for other messages.
            grant = json.loads(response[2])['token'].encode('ascii')
            if secret in grant or marker in grant.lower():
                raise ValueError
        return response

    return checked


def _bound_account(config, thumbnail):
    account = remote.local_path(Path(config['macos_wxcdn_account_dir']))
    thumbnail = remote.local_path(thumbnail)
    wxid = config['macos_wxcdn_wxid']
    source = config['macos_wxcdn_source_account']
    if (not isinstance(source, str) or not source.strip() or source != config.get('source_account')
            or account.parent.name != 'xwechat_files'
            or not re.fullmatch(r'[a-zA-Z0-9_-]{3,80}', wxid)
            or not re.fullmatch(re.escape(wxid) + r'(?:_[a-fA-F0-9]{4})?', account.name)
            or account not in thumbnail.parents or not thumbnail.name.endswith('_t.dat')):
        raise ValueError
    # The reader may have omitted siblings. Never try a relay in that case.
    with remote.directory(thumbnail.parent) as fd:
        item = os.stat(thumbnail.name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(item.st_mode) or not item.st_size:
            raise ValueError
        for suffix in ('.dat', '_h.dat', '_m.dat'):
            try:
                os.stat(thumbnail.name[:-6] + suffix, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ValueError
    return account, wxid, source


def _inspect(data, sample_size=(96, 96)):
    with Image.open(BytesIO(data), formats=list(_FORMATS)) as image:
        fmt = image.format
        width, height = image.size
        if width * height > 24_000_000:
            raise ValueError
        if ((fmt == 'PNG' and not data.endswith(b'\0\0\0\0IEND\xaeB\x60\x82'))
                or (fmt == 'JPEG' and not data.endswith(b'\xff\xd9'))
                or (fmt == 'GIF' and not data.endswith(b';'))
                or (fmt == 'WEBP' and int.from_bytes(data[4:8], 'little') + 8 != len(data))
                or (fmt == 'BMP' and int.from_bytes(data[2:6], 'little') != len(data))):
            raise ValueError
        image.verify()
    with Image.open(BytesIO(data), formats=[fmt]) as image:
        # Limit total decode work, including animations.
        for index in range(101):
            try:
                image.seek(index)
            except EOFError:
                break
            if index == 100 or (index + 1) * image.width * image.height > 40_000_000:
                raise ValueError
            image.load()
            if index == 0:
                sample = image.copy()
                sample.thumbnail(sample_size)
                if 'A' in sample.getbands() or 'transparency' in sample.info:
                    rgba = sample.convert('RGBA')
                    sample = Image.new('RGB', rgba.size, 'white')
                    sample.paste(rgba, mask=rgba.getchannel('A'))
                sample = sample.convert('L')
                contrast = ImageStat.Stat(sample).stddev[0]
                detail = ImageChops.difference(sample, sample.filter(ImageFilter.GaussianBlur(1)))
                sharpness = ImageStat.Stat(detail).rms[0]
    return _FORMATS[fmt], width, height, contrast, sharpness, sample.size


def _better_image(data, preview):
    _, pw, ph, pc, ps, sample_size = preview
    suffix, width, height, contrast, sharpness, _ = _inspect(data, sample_size)
    if (width < pw or height < ph or width * height <= pw * ph
            or contrast < max(1, pc / 2) or sharpness < ps / 2):
        raise ValueError
    return suffix


def _decrypt(data, secret):
    if not data or len(data) % 16:
        raise ValueError
    decryptor = Cipher(algorithms.AES(secret), modes.ECB()).decryptor()
    padded = decryptor.update(data) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _cache(fd, payload, suffix, limit):
    name = hashlib.md5(payload).hexdigest() + '.' + suffix
    try:
        if remote.read(fd, name, limit, private=True) != payload:
            raise ValueError
    except FileNotFoundError:
        remote.atomic(fd, name, payload)
    return name


def _fetch(config, row, preview, transport, deadline, validate):
    fileid, secret = _ticket(row)
    account, wxid, source = _bound_account(config, row['_wxcdn_thumbnail'])
    root = remote.local_path(Path(config['data_dir']).expanduser() / 'wxcdn')
    if any(part.lower() in {'xwechat_files', 'com.tencent.xinwechat'} for part in root.parts):
        raise ValueError
    limit = config.get('macos_wxcdn_max_bytes', 16 * 1024 * 1024)
    if type(limit) is not int or not 16 <= limit <= 32 * 1024 * 1024:
        raise ValueError
    with preview.open('rb') as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    reference = _inspect(data)
    relay = remote.Relay(config.get('macos_wxcdn_base_url', remote.BASE_URL), account, wxid,
                         source, _local_only(transport, secret), deadline)
    with remote.directory(root, private=True) as fd:
        ciphertext = relay.download(fd, fileid, 'orig', limit)
        if not ciphertext or time.monotonic() >= deadline:
            return None
        payload = _decrypt(ciphertext, secret)
        if secret in payload or secret.hex().encode() in payload.lower() or fileid.encode() in payload:
            raise ValueError
        suffix = validate(payload, reference)
        return root / _cache(fd, payload, suffix, limit)


def upgrade(config, row, preview, *, transport=None):
    """Only called before the first delivery. No background send or retry."""
    if (sys.platform != 'darwin' or config.get('macos_wxcdn_enabled', False) is not True
            or config.get('macos_wxcdn_media_types', ['image']) != ['image']
            or row.get('kind_name') != 'image' or type(row.get('local_type')) is not int
            or row['local_type'] != 3 or not row.get('_wxcdn_thumbnail')
            or row.get('talker') != config.get('wechat_talker')
            or not str(row.get('talker')).endswith('@chatroom')):
        return None
    seconds = config.get('macos_wxcdn_timeout_seconds', 3)
    if type(seconds) not in (int, float) or not 0.1 <= seconds <= 10 or not _GATE.acquire(False):
        return None
    done = threading.Event()
    result = None
    deadline = time.monotonic() + seconds

    def run():
        nonlocal result
        try:
            result = _fetch(config, row, Path(preview), transport or remote.request,
                            deadline, _better_image)
        except Exception:
            # Exceptions may contain a URL, path, server response or secrets.
            _LOG.warning('远程图片未通过获取或校验，保留本地缩略图')
        finally:
            _GATE.release()
            done.set()

    # DNS, header reads and a trickling peer can outlive a socket timeout.
    # Bound the caller as well. A late result cannot change delivery state.
    try:
        threading.Thread(target=run, daemon=True).start()
    except RuntimeError:
        _GATE.release()
        return None
    return result if done.wait(max(0, deadline - time.monotonic())) else None
