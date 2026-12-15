"""Only opaque event identity and a per-device MAC travel with binary requests."""
import hmac

from w2f_protocol.media import MAX_FILE_BYTES, MAX_IMAGE_BYTES
from w2f_protocol.relay import API_PREFIX, encode

TTL = 1800
CHUNK = 65536
LIMIT = {"image": MAX_IMAGE_BYTES, "file": MAX_FILE_BYTES}
LABEL = {"image": "[图片]", "file": "[文件]"}
PATH = API_PREFIX + "/device/relay/media"
META = "X-W2F-Media"


def mac(token, item):
    identity = {k: v for k, v in item.items() if k != "digest"}
    return hmac.new(token.encode(), encode(["media-v1", identity]), "sha256")


def image_type(data):
    # Cheap structural checks only. Never expand untrusted image pixels.
    if (len(data) >= 45 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR"
            and data[-8:-4] == b"IEND"):
        return "image/png", ".png"
    if len(data) >= 12 and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "image/jpeg", ".jpg"
    if len(data) >= 14 and data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";"):
        return "image/gif", ".gif"
    if data.startswith(b"BM") and len(data) >= 26 and int.from_bytes(data[2:6], "little") == len(data):
        return "image/bmp", ".bmp"
    if (data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 20
            and int.from_bytes(data[4:8], "little") == len(data)-8):
        return "image/webp", ".webp"
    return None
