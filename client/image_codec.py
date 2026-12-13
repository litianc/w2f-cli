"""Zero-dependency client image decoder for macOS/Windows WeChat .dat, WXGF, and plain images.

Uses cryptography AES-ECB when installed, with a stdlib-only pure-Python AES-128-ECB
fallback so isolated LaunchAgent venvs without third-party packages can decrypt v4 .dat files.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys

try:
    from cryptography.hazmat.primitives.ciphers import Cipher as _Cipher, algorithms as _algorithms, modes as _modes
    _CRYPTO_AES = (_Cipher, _algorithms, _modes)
except ImportError:
    _CRYPTO_AES = None

V1_MAGIC = b'\x07\x08V1\x08\x07'
V2_MAGIC = b'\x07\x08V2\x08\x07'
V1_DEFAULT_KEY = (b'cfcd208495d565ef', 0x88)
MAX_DECODE_INPUT_BYTES = 100 * 1024 * 1024

_JPEG_START_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC4,
    0xDB, 0xDD,
    0xE0, 0xE1, 0xE2, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7,
    0xE8, 0xE9, 0xEA, 0xEB, 0xEC, 0xED, 0xEE, 0xEF,
    0xFE,
})

# Standard FIPS-197 AES-128 tables (forward S-box for KeyExpansion, inverse S-box + GF(2^8) mul for decryption)
_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_INV_SBOX = (
    0x52, 0x09, 0x6A, 0xD5, 0x30, 0x36, 0xA5, 0x38, 0xBF, 0x40, 0xA3, 0x9E, 0x81, 0xF3, 0xD7, 0xFB,
    0x7C, 0xE3, 0x39, 0x82, 0x9B, 0x2F, 0xFF, 0x87, 0x34, 0x8E, 0x43, 0x44, 0xC4, 0xDE, 0xE9, 0xCB,
    0x54, 0x7B, 0x94, 0x32, 0xA6, 0xC2, 0x23, 0x3D, 0xEE, 0x4C, 0x95, 0x0B, 0x42, 0xFA, 0xC3, 0x4E,
    0x08, 0x2E, 0xA1, 0x66, 0x28, 0xD9, 0x24, 0xB2, 0x76, 0x5B, 0xA2, 0x49, 0x6D, 0x8B, 0xD1, 0x25,
    0x72, 0xF8, 0xF6, 0x64, 0x86, 0x68, 0x98, 0x16, 0xD4, 0xA4, 0x5C, 0xCC, 0x5D, 0x65, 0xB6, 0x92,
    0x6C, 0x70, 0x48, 0x50, 0xFD, 0xED, 0xB9, 0xDA, 0x5E, 0x15, 0x46, 0x57, 0xA7, 0x8D, 0x9D, 0x84,
    0x90, 0xD8, 0xAB, 0x00, 0x8C, 0xBC, 0xD3, 0x0A, 0xF7, 0xE4, 0x58, 0x05, 0xB8, 0xB3, 0x45, 0x06,
    0xD0, 0x2C, 0x1E, 0x8F, 0xCA, 0x3F, 0x0F, 0x02, 0xC1, 0xAF, 0xBD, 0x03, 0x01, 0x13, 0x8A, 0x6B,
    0x3A, 0x91, 0x11, 0x41, 0x4F, 0x67, 0xDC, 0xEA, 0x97, 0xF2, 0xCF, 0xCE, 0xF0, 0xB4, 0xE6, 0x73,
    0x96, 0xAC, 0x74, 0x22, 0xE7, 0xAD, 0x35, 0x85, 0xE2, 0xF9, 0x37, 0xE8, 0x1C, 0x75, 0xDF, 0x6E,
    0x47, 0xF1, 0x1A, 0x71, 0x1D, 0x29, 0xC5, 0x89, 0x6F, 0xB7, 0x62, 0x0E, 0xAA, 0x18, 0xBE, 0x1B,
    0xFC, 0x56, 0x3E, 0x4B, 0xC6, 0xD2, 0x79, 0x20, 0x9A, 0xDB, 0xC0, 0xFE, 0x78, 0xCD, 0x5A, 0xF4,
    0x1F, 0xDD, 0xA8, 0x33, 0x88, 0x07, 0xC7, 0x31, 0xB1, 0x12, 0x10, 0x59, 0x27, 0x80, 0xEC, 0x5F,
    0x60, 0x51, 0x7F, 0xA9, 0x19, 0xB5, 0x4A, 0x0D, 0x2D, 0xE5, 0x7A, 0x9F, 0x93, 0xC9, 0x9C, 0xEF,
    0xA0, 0xE0, 0x3B, 0x4D, 0xAE, 0x2A, 0xF5, 0xB0, 0xC8, 0xEB, 0xBB, 0x3C, 0x83, 0x53, 0x99, 0x61,
    0x17, 0x2B, 0x04, 0x7E, 0xBA, 0x77, 0xD6, 0x26, 0xE1, 0x69, 0x14, 0x63, 0x55, 0x21, 0x0C, 0x7D,
)

_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _gf_mul_table(factor: int) -> tuple[int, ...]:
    out = []
    for val in range(256):
        a, b, p = val, factor, 0
        for _ in range(8):
            if b & 1:
                p ^= a
            hi = a & 0x80
            a = (a << 1) & 0xFF
            if hi:
                a ^= 0x1B
            b >>= 1
        out.append(p)
    return tuple(out)


_MUL9 = _gf_mul_table(9)
_MUL11 = _gf_mul_table(11)
_MUL13 = _gf_mul_table(13)
_MUL14 = _gf_mul_table(14)


class ImageDecodeError(ValueError):
    pass


def _expand_aes128_round_keys(key: bytes) -> list[bytes]:
    if len(key) != 16:
        raise ImageDecodeError('AES-128 key must be 16 bytes')
    w = list(key)
    for r in range(10):
        t0, t1, t2, t3 = _SBOX[w[-3]], _SBOX[w[-2]], _SBOX[w[-1]], _SBOX[w[-4]]
        t0 ^= _RCON[r]
        base = len(w) - 16
        w.extend((w[base] ^ t0, w[base + 1] ^ t1, w[base + 2] ^ t2, w[base + 3] ^ t3))
        for _ in range(3):
            base = len(w) - 16
            prev = len(w) - 4
            w.extend((
                w[base] ^ w[prev],
                w[base + 1] ^ w[prev + 1],
                w[base + 2] ^ w[prev + 2],
                w[base + 3] ^ w[prev + 3],
            ))
    return [bytes(w[i * 16:(i + 1) * 16]) for i in range(11)]


def _aes128_ecb_decrypt_pure(key: bytes, data: bytes) -> bytes:
    """Pure-Python FIPS-197 AES-128-ECB decryption (fallback when cryptography is absent)."""
    if len(data) % 16 != 0:
        raise ImageDecodeError('AES-ECB input length must be a multiple of 16')
    round_keys = _expand_aes128_round_keys(key)
    rk10 = round_keys[10]
    rk0 = round_keys[0]
    inv = _INV_SBOX
    mul9, mul11, mul13, mul14 = _MUL9, _MUL11, _MUL13, _MUL14
    out = bytearray(len(data))

    for offset in range(0, len(data), 16):
        b = data[offset:offset + 16]
        s0 = b[0] ^ rk10[0]
        s1 = b[1] ^ rk10[1]
        s2 = b[2] ^ rk10[2]
        s3 = b[3] ^ rk10[3]
        s4 = b[4] ^ rk10[4]
        s5 = b[5] ^ rk10[5]
        s6 = b[6] ^ rk10[6]
        s7 = b[7] ^ rk10[7]
        s8 = b[8] ^ rk10[8]
        s9 = b[9] ^ rk10[9]
        s10 = b[10] ^ rk10[10]
        s11 = b[11] ^ rk10[11]
        s12 = b[12] ^ rk10[12]
        s13 = b[13] ^ rk10[13]
        s14 = b[14] ^ rk10[14]
        s15 = b[15] ^ rk10[15]

        for r in range(9, 0, -1):
            rk = round_keys[r]
            # InvShiftRows + InvSubBytes + AddRoundKey
            t0 = inv[s0] ^ rk[0]
            t1 = inv[s13] ^ rk[1]
            t2 = inv[s10] ^ rk[2]
            t3 = inv[s7] ^ rk[3]
            t4 = inv[s4] ^ rk[4]
            t5 = inv[s1] ^ rk[5]
            t6 = inv[s14] ^ rk[6]
            t7 = inv[s11] ^ rk[7]
            t8 = inv[s8] ^ rk[8]
            t9 = inv[s5] ^ rk[9]
            t10 = inv[s2] ^ rk[10]
            t11 = inv[s15] ^ rk[11]
            t12 = inv[s12] ^ rk[12]
            t13 = inv[s9] ^ rk[13]
            t14 = inv[s6] ^ rk[14]
            t15 = inv[s3] ^ rk[15]

            # InvMixColumns
            s0 = mul14[t0] ^ mul11[t1] ^ mul13[t2] ^ mul9[t3]
            s1 = mul9[t0] ^ mul14[t1] ^ mul11[t2] ^ mul13[t3]
            s2 = mul13[t0] ^ mul9[t1] ^ mul14[t2] ^ mul11[t3]
            s3 = mul11[t0] ^ mul13[t1] ^ mul9[t2] ^ mul14[t3]

            s4 = mul14[t4] ^ mul11[t5] ^ mul13[t6] ^ mul9[t7]
            s5 = mul9[t4] ^ mul14[t5] ^ mul11[t6] ^ mul13[t7]
            s6 = mul13[t4] ^ mul9[t5] ^ mul14[t6] ^ mul11[t7]
            s7 = mul11[t4] ^ mul13[t5] ^ mul9[t6] ^ mul14[t7]

            s8 = mul14[t8] ^ mul11[t9] ^ mul13[t10] ^ mul9[t11]
            s9 = mul9[t8] ^ mul14[t9] ^ mul11[t10] ^ mul13[t11]
            s10 = mul13[t8] ^ mul9[t9] ^ mul14[t10] ^ mul11[t11]
            s11 = mul11[t8] ^ mul13[t9] ^ mul9[t10] ^ mul14[t11]

            s12 = mul14[t12] ^ mul11[t13] ^ mul13[t14] ^ mul9[t15]
            s13 = mul9[t12] ^ mul14[t13] ^ mul11[t14] ^ mul13[t15]
            s14 = mul13[t12] ^ mul9[t13] ^ mul14[t14] ^ mul11[t15]
            s15 = mul11[t12] ^ mul13[t13] ^ mul9[t14] ^ mul14[t15]

        # Final round (no InvMixColumns)
        out[offset:offset + 16] = bytes((
            inv[s0] ^ rk0[0], inv[s13] ^ rk0[1], inv[s10] ^ rk0[2], inv[s7] ^ rk0[3],
            inv[s4] ^ rk0[4], inv[s1] ^ rk0[5], inv[s14] ^ rk0[6], inv[s11] ^ rk0[7],
            inv[s8] ^ rk0[8], inv[s5] ^ rk0[9], inv[s2] ^ rk0[10], inv[s15] ^ rk0[11],
            inv[s12] ^ rk0[12], inv[s9] ^ rk0[13], inv[s6] ^ rk0[14], inv[s3] ^ rk0[15],
        ))
    return bytes(out)


def aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    """Decrypt AES-128-ECB blocks using cryptography if present, else pure Python."""
    if _CRYPTO_AES is not None:
        cipher_cls, alg_mod, mode_mod = _CRYPTO_AES
        decryptor = cipher_cls(alg_mod.AES(key), mode_mod.ECB()).decryptor()
        return decryptor.update(data) + decryptor.finalize()
    return _aes128_ecb_decrypt_pure(key, data)


def detect_plain_image_format(data: bytes) -> tuple[str, str] | None:
    """Return (content_type, extension) if bytes start with a recognized plain image signature."""
    if len(data) < 4:
        return None
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg', '.jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png', '.png'
    if data.startswith(b'GIF87a') or data.startswith(b'GIF89a'):
        return 'image/gif', '.gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp', '.webp'
    if len(data) >= 26 and data[:2] == b'BM' and struct.unpack('<I', data[2:6])[0] == len(data):
        return 'image/bmp', '.bmp'
    return None


def decode_wxgf(data: bytes) -> bytes:
    """Convert a single HEVC-backed WXGF image into PNG via local FFmpeg."""
    if len(data) < 19 or not data.startswith(b'wxgf') or not 11 <= data[4] <= len(data):
        raise ImageDecodeError('wxgf_invalid: 图片容器头无效')
    width, height = struct.unpack('>HH', data[7:11])
    if not width or not height or width * height > 16000000:
        raise ImageDecodeError('wxgf_invalid: 图片尺寸超出限制')
    match = re.search(rb'\x00\x00(?:\x00)?\x01\x40\x01', data[data[4]:65536])
    if not match:
        raise ImageDecodeError('wxgf_unsupported: 未找到可识别的 HEVC 图片流')
    stream = data[data[4] + match.start():]
    executable = shutil.which('ffmpeg')
    if not executable and sys.platform == 'darwin':
        executable = shutil.which('ffmpeg', path='/opt/homebrew/bin:/usr/local/bin')
    if not executable:
        raise ImageDecodeError('wxgf_decoder_missing: WXGF 图片需要 FFmpeg')
    try:
        result = subprocess.run(
            [
                executable, '-hide_banner', '-loglevel', 'error', '-nostdin',
                '-threads', '1', '-protocol_whitelist', 'pipe', '-f', 'hevc',
                '-max_pixels', '16000000', '-i', 'pipe:0', '-frames:v', '2',
                '-threads', '1', '-f', 'image2pipe', '-c:v', 'png', 'pipe:1',
            ],
            input=stream, capture_output=True, timeout=25,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ImageDecodeError('wxgf_decode_failed: WXGF 图片转换失败或超时') from None
    output = result.stdout
    if result.returncode or not output.startswith(b'\x89PNG\r\n\x1a\n') or len(output) > MAX_DECODE_INPUT_BYTES:
        raise ImageDecodeError('wxgf_decode_failed: WXGF 图片转换失败')
    pos, kind = 8, b''
    while pos + 12 <= len(output):
        size = int.from_bytes(output[pos:pos + 4], 'big')
        kind = output[pos + 4:pos + 8]
        pos += size + 12
        if kind == b'IEND':
            break
    if pos != len(output) or kind != b'IEND' or len(output) < 33 or output[12:16] != b'IHDR':
        raise ImageDecodeError('wxgf_unsupported: 多帧或不完整 WXGF 图片需要专用转换')
    png_w, png_h = struct.unpack('>II', output[16:24])
    if (png_w, png_h) != (width, height):
        raise ImageDecodeError('wxgf_decode_failed: 转换图片尺寸不匹配')
    return output


def macos_dat_key_candidates(source: Path):
    """Derive per-account WeChat v4 AES+XOR candidates from kvcomm statistic filenames."""
    source = source.resolve()
    account = next((p for p in source.parents if p.parent.name == 'xwechat_files'), None)
    if account is None:
        return
    documents = account.parent.parent
    names = [account.name]
    normalized = re.sub(r'_[0-9a-fA-F]{4}$', '', account.name)
    if normalized != account.name:
        names.append(normalized)
    roots = [documents / 'app_data' / family / 'kvcomm' for family in ('net', 'ilink')]
    roots += [
        documents / 'xwechat/net/kvcomm',
        documents.parent / 'Library/Application Support/com.tencent.xinWeChat/xwechat/net/kvcomm',
        documents.parent / 'Library/Application Support/com.tencent.xinWeChat/net/kvcomm',
    ]
    seen = set()
    for root in roots:
        try:
            files = sorted(root.glob('key_*.statistic'))[:256]
        except OSError:
            continue
        for file in files:
            match = re.fullmatch(r'key_(\d+)_.+\.statistic', file.name)
            if not match:
                continue
            code = int(match.group(1))
            for name in names:
                key = hashlib.md5(f'{code}{name}'.encode()).hexdigest()[:16].encode('ascii')
                candidate = (key, code & 255)
                if candidate not in seen:
                    seen.add(candidate)
                    yield candidate


def _xor_bytes(data: bytes, xor_key: int) -> bytes:
    if xor_key == 0 or not data:
        return data
    table = bytes(i ^ xor_key for i in range(256))
    return data.translate(table)


def decode_image_bytes(
    data: bytes,
    source: Path | None = None,
    *,
    keys=(),
    allow_macos_derivation: bool = True,
) -> tuple[bytes, str, str]:
    """Decode plain, WXGF, WeChat v4 V1/V2 .dat, or legacy XOR .dat bytes into (bytes, content_type, ext)."""
    if not data:
        raise ImageDecodeError('empty_image: 空图片文件')
    if len(data) > MAX_DECODE_INPUT_BYTES:
        raise ImageDecodeError('resource_too_large: 图片超过 100 MB')

    plain = detect_plain_image_format(data)
    if plain is not None:
        return data, plain[0], plain[1]

    if data.startswith(b'wxgf'):
        return decode_wxgf(data), 'image/png', '.png'

    if data[:6] in (V1_MAGIC, V2_MAGIC):
        if len(data) < 15:
            raise ImageDecodeError('invalid_image_header: 图片文件头不完整')
        head, tail = struct.unpack('<II', data[6:14])
        pad = 16 - (head % 16)
        end = 15 + head + pad
        raw_end = len(data) - tail
        if head == 0 or end > raw_end or end > len(data):
            raise ImageDecodeError('invalid_image_header: 图片分段长度无效')
        candidates = list(keys)
        if data[:6] == V1_MAGIC:
            candidates.append(V1_DEFAULT_KEY)
        elif allow_macos_derivation and source is not None:
            candidates.extend(macos_dat_key_candidates(source))
        if not candidates:
            raise ImageDecodeError('image_key_missing: V2 图片需要本机解码参数')
        expected_pad = bytes([pad]) * pad
        for key, xor in candidates:
            key_bytes = bytes(key)
            if len(key_bytes) != 16 or not 0 <= int(xor) <= 255:
                continue
            first = aes_ecb_decrypt(key_bytes, data[15:end])
            if first[head:] != expected_pad:
                continue
            decoded = first[:head] + data[end:raw_end] + _xor_bytes(data[raw_end:], int(xor))
            if decoded.startswith(b'wxgf'):
                return decode_wxgf(decoded), 'image/png', '.png'
            fmt = detect_plain_image_format(decoded)
            if fmt is not None:
                return decoded, fmt[0], fmt[1]
        raise ImageDecodeError('decode_failed: V2 图片解码或完整性校验失败')

    # Legacy 1-byte XOR .dat formats
    for sig, ctype, ext in (
        (b'\x89PNG\r\n\x1a\n', 'image/png', '.png'),
        (b'GIF87a', 'image/gif', '.gif'),
        (b'GIF89a', 'image/gif', '.gif'),
        (b'RIFF', 'image/webp', '.webp'),
        (b'\xff\xd8\xff', 'image/jpeg', '.jpg'),
    ):
        if len(data) < max(len(sig), 4):
            continue
        xor_key = data[0] ^ sig[0]
        if xor_key == 0:
            continue
        if bytes(b ^ xor_key for b in data[:len(sig)]) != sig:
            continue
        if ext == '.webp' and (len(data) < 12 or bytes(b ^ xor_key for b in data[8:12]) != b'WEBP'):
            continue
        if ext == '.jpg':
            marker_second = data[3] ^ xor_key
            if marker_second not in _JPEG_START_MARKERS and (source is None or source.suffix.lower() != '.dat'):
                continue
        decoded = _xor_bytes(data, xor_key)
        fmt = detect_plain_image_format(decoded)
        if fmt is not None:
            return decoded, fmt[0], fmt[1]

    raise ImageDecodeError('decode_failed: 不支持或损坏的本机图片资源')


def decode_image_file(
    source: Path,
    *,
    max_bytes: int,
    keys=(),
    allow_macos_derivation: bool = True,
) -> tuple[bytes, str, str]:
    """Read and decode one local image/.dat resource within bounded size limits."""
    size = source.stat().st_size
    if size <= 0:
        raise ImageDecodeError('empty_image: 空图片文件')
    # Allow small framing overhead before checking decoded byte length against max_bytes.
    if size > min(MAX_DECODE_INPUT_BYTES, max_bytes + 1024 * 1024):
        raise OverflowError('exceeds_max_media_bytes')
    data = source.read_bytes()
    decoded, ctype, ext = decode_image_bytes(
        data,
        source=source,
        keys=keys,
        allow_macos_derivation=allow_macos_derivation,
    )
    if len(decoded) > max_bytes:
        raise OverflowError('exceeds_max_media_bytes')
    return decoded, ctype, ext
