"""v0.5 only. One bounded fragment per request, no envelope from the archive protocol."""
import hmac
import json
import re

API_PREFIX = "/api/v05"
VERSION = "relay-v1"
CAPABILITY = "snapshot-check-v1"
HEADER = "X-W2F-Relay"
PROTOCOL = f"{VERSION}/{CAPABILITY}"

PART_BYTES = 1024
MAX_PARTS = 256
LIFETIME = 600
MESSAGE_ID = re.compile(r"om_[A-Za-z0-9_-]{1,128}")


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def fingerprint(token, identity, text):
    # A database dump must not enable guessing short messages from a public hash.
    return hmac.digest(token.encode(), encode([VERSION, identity, text]), "sha256").hex()
