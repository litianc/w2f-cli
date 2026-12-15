"""Isolated v0.5 device authorization. No legacy state or archive calls."""
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import json
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import urllib.error
import urllib.request
import uuid

from client import device_state
from client.collector import CollectionError
from client.device_state import atomic_write, private_json, read_private
from client.upload import NoRedirect, endpoint_material
from w2f_protocol.relay import API_PREFIX, HEADER, PROTOCOL, encode


class DeviceRevoked(CollectionError):
    """Positive, authenticated revocation. A bare HTTP rejection is insufficient."""


def device_key(path):
    key = read_private(path.with_name("device.key"))
    if len(key) != 32:
        raise device_state.unsafe()
    return key


def save(path, state):
    # Keep credentials out of even the short-lived atomic replacement file.
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = path.with_name("device.key")
    if not path.exists() or not key.exists():
        atomic_write(key, secrets.token_bytes(32))
    cipher = AESGCM(device_key(path))
    sealed = dict(state, sealed=True)
    for field in ("token", "local_key"):
        nonce = secrets.token_bytes(12)
        sealed[field] = (nonce + cipher.encrypt(nonce, state[field].encode(), field.encode())).hex()
    atomic_write(path, encode(sealed))


def load(path):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    state = private_json(path)
    if state.pop("sealed", False):
        cipher = AESGCM(device_key(path))
        for field in ("token", "local_key"):
            data = bytes.fromhex(state[field])
            try:
                state[field] = cipher.decrypt(data[:12], data[12:], field.encode()).decode()
            except InvalidTag:
                raise ValueError() from None
    return state


def register(sub):
    pair = sub.add_parser("pair", help="在独立目录配对自托管设备，重试沿用原目录")
    for arg in ("reader", "url", "ca-file", "code-file"):
        pair.add_argument("--" + arg, required=True)
    sub.add_parser("pair-status", help="重新核验设备与白名单绑定")
    sources = sub.add_parser("pair-sources", help="仅同步明确同意的群的脱敏标识，空列表撤销")
    sources.add_argument("--consent-file", required=True)


def reference(state, kind, value):
    return hmac.digest(bytes.fromhex(state["local_key"]), (kind + "\0" + value).encode(), "sha256").hex()


def context(reader):
    # This capability asks only for account and group identities. Never fall back to sync-page.
    try:
        proc = subprocess.run([reader, "pairing-context"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, check=True, timeout=10)
        result = json.loads(proc.stdout)
        data = result["data"]
        account, groups = data["account"], data["groups"]
        if (result["ok"] is not True or data.get("partial", False) is not False
                or data.get("has_more", False) is not False or data.get("complete", True) is not True
                or not isinstance(account, str) or not account.strip()
                or not isinstance(groups, list) or not all(isinstance(g, str) for g in groups)):
            raise ValueError()
        return account, {g for g in groups if re.fullmatch(r"[^\s@]{1,128}@chatroom", g)}
    except (subprocess.SubprocessError, OSError, KeyError, TypeError, ValueError):
        raise CollectionError("reader_unavailable", "无法核验当前账号和群列表，已暂停") from None


def request(root, state, path, **data):
    method = {"device": "DELETE", "device/sources": "PUT"}.get(path, "POST")
    req = urllib.request.Request(state["url"] + API_PREFIX + "/" + path,
                                 data=json.dumps(data).encode() if data else None, method=method,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Device " + state["token"]})
    return exchange(trusted_ca(root, state), req)


def exchange(ca, req):
    context = ssl.create_default_context(cadata=ca.decode("ascii"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                         urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(req, timeout=15) as response:
            raw = response.read(16385)
            if response.status != 200 or not raw or len(raw) > 16384:
                raise ValueError()
            if response.headers.get(HEADER) != PROTOCOL:
                raise CollectionError("protocol_mismatch", "服务端中继协议不匹配，请核对端云版本")
            return json.loads(raw)
    except urllib.error.HTTPError as error:
        if req.full_url.endswith("/health/ready") and error.code == 503:
            with error:
                try:
                    if json.loads(error.read(513)) == {"error": "incompatible_database"}:
                        raise CollectionError("protocol_mismatch", "云端数据库版本不匹配，已暂停中继") from None
                except (OSError, http.client.HTTPException, ValueError, RecursionError):
                    pass
            raise CollectionError("pairing_unconfirmed", "服务暂不可用，已暂停") from None
        if req.full_url.endswith("/health/ready") and error.code in (404, 405, 426):
            error.close()
            raise CollectionError("protocol_mismatch", "缺少中继就绪探针，请核对端云版本") from None
        if error.code == 401:
            with error:
                if error.headers.get(HEADER) != PROTOCOL:
                    raise CollectionError("protocol_mismatch", "服务端中继协议不匹配，请核对端云版本")
                try:
                    raw = error.read(513)
                    proof = json.loads(raw) if len(raw) <= 512 else None
                except (OSError, http.client.HTTPException, ValueError, RecursionError):
                    proof = None
                if proof == {"error": "device_unauthorized"} and req.has_header("Authorization"):
                    raise DeviceRevoked("device_unauthorized", "设备尚未配对或授权已失效") from None
            raise CollectionError("device_unauthorized", "设备尚未配对或授权已失效") from None
        error.close()
        if 500 <= error.code < 600:
            raise CollectionError("pairing_unconfirmed", "服务暂不可用，已暂停") from None
        if error.code == 429:
            raise CollectionError("pairing_rate_limit", "配对请求过多，请稍后重新申请") from None
        raise CollectionError("pairing_rejected", "请求被拒绝，请检查配对码和设备授权") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise CollectionError("pairing_unconfirmed", "未收到有效回执，请沿用原目录重试") from None


def identifier(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError()
    return value


def ticket(path):
    data = private_json(path)
    if set(data) == {"id", "code", "expires_at"}:
        data = dict(pairing_id=data["id"], code=data["code"])
    if set(data) != {"pairing_id", "code"} or not re.fullmatch("[0-9]{6}", data["code"]):
        raise ValueError()
    identifier(data["pairing_id"])
    return data


def valid_until(value):
    if datetime.fromisoformat(value) <= datetime.now(timezone.utc):
        raise ValueError()
    return value


def accept(path, state, body):
    device = identifier(body["device_id"])
    if (device != state.get("device_id", device) or body["pairing_id"] != state["pairing_id"]
            or not isinstance(body["bindings"], list)):
        raise ValueError()
    bindings = []
    for row in body["bindings"]:
        binding = identifier(row["binding_id"])
        ref = row["source_ref"]
        if (row["stream_id"] != binding or ref not in state["sources"]
                or any(b["source_ref"] == ref or b["binding_id"] == binding for b in bindings)):
            raise ValueError()
        bindings.append(dict(binding_id=binding, stream_id=binding, source_ref=ref,
                             expires_at=valid_until(row["expires_at"])))
    result = dict(device_id=device, bindings=bindings, expires_at=valid_until(body["expires_at"]))
    state.update(result)
    state["pending_sources"] = False
    save(path, state)
    return dict(result, sources=state["sources"])


def trusted_ca(root, state):
    name = state["ca"]
    if not re.fullmatch(r"cloud-ca-[a-f0-9]{64}\.pem", name):
        raise device_state.unsafe()
    ca = read_private(root / name)
    if name != "cloud-ca-" + hashlib.sha256(ca).hexdigest() + ".pem":
        raise device_state.unsafe()
    return ca


def check_ready(ca, endpoint):
    ready = exchange(ca, urllib.request.Request(endpoint["url"] + "/health/ready"))
    if ready != dict(status="ok", api=API_PREFIX, protocol=PROTOCOL):
        raise CollectionError("protocol_mismatch", "服务端中继协议不匹配，请核对端云版本")


def synchronize(root, args, *, identities=None):
    path = root / "pairing.json"
    new = not path.exists()
    if new:
        if args.command != "pair":
            raise ValueError()
        reader = Path(args.reader)
        if not reader.is_absolute() or not reader.is_file():
            raise ValueError()
        proof = ticket(args.code_file)
        endpoint, ca = endpoint_material(args.url, args.ca_file)
        # A crash before the first atomic proof may leave a key, pinned CA
        # and private staging files. No pairing POST was issued at this point.
        allowed = {"device.key", endpoint["ca"], device_state.backend().lock_name}
        for item in root.iterdir():
            if (item.name not in allowed
                    and not re.fullmatch(r"\.w2f-[a-z0-9_]+\.tmp", item.name)):
                raise device_state.unsafe()
        # Verify the tenant endpoint without sending the ticket or any device secret.
        check_ready(ca, endpoint)
        account, _ = context(reader)
        if not (root / endpoint["ca"]).exists():
            atomic_write(root / endpoint["ca"], ca)
        trusted_ca(root, endpoint)
        state = dict(endpoint, reader=str(reader.resolve()),
                     token=secrets.token_urlsafe(32), local_key=secrets.token_hex(32),
                     pairing_id=proof["pairing_id"], sources=[], bindings=[], pending_sources=False)
        state["account_ref"] = reference(state, "account", account)
        # Persist the proof before the first POST. Never save the six-digit code.
        save(path, state)
    else:
        state = load(path)
        trusted_ca(root, state)
        if args.command == "pair":
            endpoint, _ = endpoint_material(args.url, args.ca_file)
            if (any(endpoint[k] != state[k] for k in endpoint)
                    or str(Path(args.reader).resolve()) != state["reader"]):
                raise CollectionError("pairing_conflict", "请使用原服务地址、CA 和读取器")
        if args.command == "pair-sources":
            consent = private_json(args.consent_file)
        # No previous binding is active while offline or if validation fails.
        state["bindings"] = []
        save(path, state)
        if not state.get("revoking"):
            account, groups = context(state["reader"])
            actual = reference(state, "account", account)
            if actual != state["account_ref"]:
                state["revoking"] = True
                save(path, state)
        if state.get("revoking"):
            # Retry after an outage even if the old account reappears. Don't upload the new identity.
            revoked = request(root, state, "device")
            if revoked == {"id": state.get("device_id"), "enabled": False}:
                raise DeviceRevoked("account_changed", "账号已切换，请在新目录重新配对")
            raise CollectionError("account_changed", "账号已切换，请在新目录重新配对")
        available = {reference(state, "group", g): g for g in groups}
        if identities is not None:
            identities.update(available)
        selected = [ref for ref in state["sources"] if ref in available]
        if args.command == "pair-sources":
            if "device_id" not in state:
                raise CollectionError("pairing_unconfirmed", "请先完成设备配对")
            if (not isinstance(consent, list) or len(consent) > 10 or len(set(consent)) != len(consent)
                    or any(g not in groups for g in consent)):
                raise CollectionError("invalid_consent", "仅可明确选择当前账号可见的群，最多十个")
            requested = [reference(state, "group", g) for g in consent]
            if state["pending_sources"] and set(requested) - set(selected):
                # A new consent must never overwrite an unacknowledged removal.
                body = request(root, state, "device/sources", account_ref=actual, sources=selected)
                accept(path, state, body)
            selected = requested
        if selected != state["sources"] or args.command == "pair-sources":
            state.update(sources=selected, pending_sources=True)
            save(path, state)
        if state["pending_sources"]:
            body = request(root, state, "device/sources", account_ref=actual, sources=selected)
            return accept(path, state, body)
        try:
            endpoint = "device/relay/snapshot" if args.command == "relay" else "device/status"
            body = request(root, state, endpoint, account_ref=actual)
        except CollectionError as error:
            if error.code != "device_unauthorized" or "device_id" in state or args.command != "pair":
                raise
            proof = ticket(args.code_file)
            if proof["pairing_id"] != state["pairing_id"]:
                raise CollectionError("pairing_conflict", "未完成的配对不能切换配对请求")
        else:
            return accept(path, state, body)
    body = request(root, state, "pair", account_ref=state["account_ref"], **proof)
    return accept(path, state, body)


def run(args):
    root = Path(args.state_dir).expanduser()
    # A retry after a lost response need not have the original ticket.
    with device_state.locked(root, create=args.command == "pair", before_create=lambda: ticket(args.code_file)):
        try:
            # Negotiate once per online round before modifying the pairing or sweeping queues.
            if (root / "pairing.json").exists() and not getattr(args, "cleanup_only", False):
                state = load(root / "pairing.json")
                try:
                    check_ready(trusted_ca(root, state), state)
                except CollectionError as error:
                    # An outage must not lose a withdrawal. Never add a source offline,
                    # and keep all local files untouched on a protocol mismatch.
                    if error.code == "pairing_unconfirmed" and args.command == "pair-sources":
                        consent = private_json(args.consent_file)
                        if (isinstance(consent, list) and len(consent) <= 10
                                and all(isinstance(g, str) for g in consent)):
                            requested = {reference(state, "group", g) for g in consent}
                            kept = [ref for ref in state["sources"] if ref in requested]
                            if kept != state["sources"]:
                                state.update(sources=kept, pending_sources=True, bindings=[])
                                save(root / "pairing.json", state)
                    raise
            if args.command == "relay":
                from client.relay import tick
                return tick(root, args)
            result = synchronize(root, args)
            if (root/"relay.sqlite3").exists():
                from client.relay import reconcile_media
                reconcile_media(root, load(root/"pairing.json"))
            return result
        except DeviceRevoked:
            # The directory lock is still held, and relay workers have joined.
            if (root/"relay.sqlite3").exists():
                from client.relay import reconcile_media
                reconcile_media(root, None)
            raise
