"""Bounded container identification, shared with the standalone wx-cli shim."""
import os
from pathlib import Path
import stat


_BMFF = {'.mp4', '.mov', '.m4v'}
_BRANDS = {b'isom', b'mp41', b'mp42', b'avc1', b'M4V ', b'M4VH', b'qt  ',
           b'iso2', b'iso3', b'iso4', b'iso5', b'iso6', b'iso7', b'iso8', b'iso9'}
_IMAGES = {b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1', b'avif', b'avis'}


def _bmff(stream, size, complete):
    # Reserve up to eight 16-byte box headers within the 4 KiB read budget.
    data = stream.read(4096 - 8 * 16)
    end = int.from_bytes(data[:4], 'big')
    if (data[4:8] != b'ftyp' or not 16 <= end <= len(data) or end % 4
            or data[8:12] not in _BRANDS):
        return False
    if any(data[i:i+4] in _IMAGES for i in range(16, end, 4)):
        return False
    # Seek over padding, even when it extends far beyond the initial read.
    movie = media = False
    for _ in range(8):
        box = data[end:end+16]
        if len(box) < 16:
            stream.seek(end)
            box = stream.read(16)
        length = int.from_bytes(box[:4], 'big')
        tag = box[4:8]
        header = 8
        if length == 1:
            header = 16
            length = int.from_bytes(box[8:16], 'big')
        elif length == 0:
            length = size - end
        if len(box) < header or not header <= length <= size - end:
            return False
        if tag not in {b'free', b'wide', b'skip'} and not (movie or media):
            if tag not in {b'mdat', b'moov', b'moof'} or length <= header:
                return False
            if not complete:
                return True
        if complete:
            # A fast-start moov alone can already decode the first frame.
            # Require the declared mdat too, in either order.
            if tag in {b'mdat', b'moov', b'moof'} and length <= header:
                return False
            movie |= tag == b'moov'
            media |= tag == b'mdat'
            if movie and media:
                return True
        end += length
    return False


def _vint(data, offset):
    """Decode an EBML element size within the buffered header."""
    width = 9 - data[offset].bit_length()
    if width > 8 or offset + width > len(data):
        raise ValueError
    end = offset + width
    return int.from_bytes(data[offset:end], 'big') & ((1 << (7 * width)) - 1), end


def _ebml(data, suffix, size):
    if not data.startswith(b'\x1a\x45\xdf\xa3'):
        return False
    length, pos = _vint(data, 4)
    end = pos + length
    if data[end:end+4] != b'\x18\x53\x80\x67':
        return False
    segment, start = _vint(data, end + 4)
    unknown_size = (1 << (7 * (start - end - 4))) - 1
    if start >= size or not (segment == unknown_size or 0 < segment <= size - start):
        return False
    doc_type = None
    while pos < end:
        # Standard EBML header fields have two-byte IDs.
        tag = data[pos:pos+2]
        length, pos = _vint(data, pos + 2)
        if tag == b'\x42\x82':
            doc_type = data[pos:pos+length]
        pos += length
    return pos == end and doc_type == (b'webm' if suffix == '.webm' else b'matroska')


def is_video(path, *, complete=False):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in _BMFF and suffix not in {'.webm', '.mkv', '.avi'}:
        return False
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(path, flags), 'rb', buffering=0) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return False
            if suffix in _BMFF:
                return _bmff(stream, info.st_size, complete)
            data = stream.read(4096)
        if suffix == '.avi':
            return (data[:4] == b'RIFF' and data[8:16] == b'AVI LIST' and data[20:24] == b'hdrl'
                    and 24 < int.from_bytes(data[4:8], 'little') + 8 <= info.st_size)
        return _ebml(data, suffix, info.st_size)
    except (OSError, IndexError, ValueError):
        return False
