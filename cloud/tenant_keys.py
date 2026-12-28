"""Versioned tenant-mode keys. No database-password or legacy file fallback."""
import base64
import json
import re
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from cloud.store import StoreError


def decode(value):
    return base64.b64decode(value, altchars=b"-_", validate=True)


class Keyring:
    def __init__(self, settings, *, excluded=()):
        try:
            path = settings.master_key_file
            if not path or not path.is_absolute():
                raise ValueError()
            config = json.loads(path.read_text(encoding="utf-8"))
            self.active = config["active"]
            self.keys = {}
            for version, value in config["keys"].items():
                if not re.fullmatch(r"v[1-9][0-9]{0,8}", version):
                    raise ValueError()
                raw = decode(value)
                # Reject obvious repeated-byte fixtures and reused deployment secrets.
                if (len(raw) != 32 or (excluded and (len(set(raw)) < 12 or raw[:16] == raw[16:]))
                        or value in (settings.admin_password, settings.database_password, *excluded)):
                    raise ValueError()
                self.keys[version] = AESGCM(raw)
            if self.active not in self.keys:
                raise ValueError()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise StoreError("master_key_unavailable", 503) from None

    @staticmethod
    def context(version, row):
        return f"w2f-access:{version}:{row['tenant_id']}:{row['id']}:{row['app_hash'].hex()}".encode()

    def seal(self, row, credentials):
        nonce = secrets.token_bytes(12)
        data = self.keys[self.active].encrypt(nonce, json.dumps(credentials).encode(), self.context(self.active, row))
        return self.active + "." + base64.urlsafe_b64encode(nonce + data).decode()

    def open(self, row):
        try:
            version, value = row["secret_cipher"].split(".", 1)
            data = decode(value)
            raw = self.keys[version].decrypt(data[:12], data[12:], self.context(version, row))
            return json.loads(raw)
        except (InvalidTag, ValueError, TypeError, KeyError, AttributeError):
            raise StoreError("credential_unavailable", 503) from None
