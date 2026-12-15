"""Five receipt-based checks. Never return platform bodies, identifiers or exception text."""
import base64
from email.utils import parsedate_to_datetime
import math
import json
import re
import uuid

from cloud.feishu import DeliveryError, Feishu, PERMISSION_CODES, extract_missing_scopes


# Never echo arbitrary tokens from an upstream error, even if they look like scopes.
SAFE_SCOPES = frozenset({
    "im:chat", "im:chat:create", "im:chat:update", "im:chat:members:write_only",
    "im:chat.members:write_only", "im:resource", "im:message", "im:message:send_as_bot",
    "contact:user.id:readonly",
})


def retry_after(value, now):
    try:
        if value.isascii() and value.isdigit():
            digits = value.lstrip("0")
            # Keep hostile fields within PostgreSQL timestamp arithmetic.
            return 10**12 if len(digits) > 12 else max(1, int(digits or "0"))
        return max(1, math.ceil(parsedate_to_datetime(value).timestamp() - now))
    except (ValueError, TypeError, OverflowError, OSError):
        return 5


class Throttled(DeliveryError):
    def __init__(self, scope, delay):
        super().__init__("rate_limited", "retry", delay)
        self.scope = scope


class ProbeTransport(Feishu):
    def _request_multipart(self, *args, **kwargs):
        status, body, headers = super()._request_multipart(*args, **kwargs)
        if status == 429 or (status < 500 and body.get("code") in (230020, 99991400)):
            level = headers.get("X-RateLimit-Scope")
            if level not in ("tenant", "application", "chat"):
                level = "application"
            raise Throttled(level, retry_after(headers.get("Retry-After", "").strip(), self.clock()))
        if status >= 500:
            # Explicit server failure at the resource endpoint only. A lost
            # response or malformed upload receipt remains unknown.
            raise Throttled("application", 5)
        return status, body, headers

    def token(self, app_id, user_id):
        try:
            return super().token(app_id, user_id)
        finally:
            # v0.5 transports are request-local. Retain neither the secret key nor token.
            self.cache.clear()
            self.credentials_provider = None

    def _request(self, path, *args, **kwargs):
        # Preserve explicit permission errors even for legacy methods which
        # normally collapse them to an ambiguous send or authentication error.
        status, body, headers = super()._request(path, *args, **kwargs)
        code = body.get("code")
        if status == 429 or (type(code) is int and code in (230020, 99991400) and status < 500):
            level = headers.get("X-RateLimit-Scope")
            if level not in ("tenant", "application", "chat"):
                level = "chat" if code == 230020 else "application"
            raise Throttled(level, retry_after(headers.get("Retry-After", "").strip(), self.clock()))
        if type(body.get("code")) is int and body["code"] in PERMISSION_CODES:
            raise DeliveryError("permission_denied", "failed", missing_scopes=extract_missing_scopes(body))
        if path.endswith("/internal") and body.get("code") == 0:
            token = body.get("tenant_access_token")
            if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token):
                raise DeliveryError("invalid_auth_response")
        if "/members?" in path and body.get("code") == 0:
            data = body.get("data")
            if not isinstance(data, dict) or not all(
                isinstance(data.get(k), list) for k in ("invalid_id_list", "not_existed_id_list")
            ) or data.get("pending_approval_id_list"):
                raise DeliveryError("membership_unconfirmed", "unknown")
        return status, body, headers


def attempt(checks, name, operation):
    try:
        result = operation()
        checks[name] = "verified" if result else "unconfirmed"
        return result
    except DeliveryError as error:
        if error.code == "permission_denied":
            checks[name] = "permission_denied"
            scopes = sorted(SAFE_SCOPES.intersection(error.missing_scopes))
            if scopes:
                checks.setdefault("missing_scopes", {})[name] = scopes
        else:
            checks[name] = {"failed": "rejected", "unknown": "unconfirmed"}.get(error.outcome, "unavailable")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OSError):
        checks[name] = "unavailable"
    return None


def preflight(settings, owner, app_id, secret, email, confirm_side_effects):
    checks = dict(token="not_checked", create_chat="not_checked", add_member="not_checked",
                  message_and_resource="not_checked", lookup_id="not_checked")

    def credential(requested_app, user_id):
        if user_id != owner or requested_app != app_id:
            raise DeliveryError("credential_unavailable", "failed")
        return dict(user_id=owner, app_secret=secret)

    # A new transport for each check forces fresh authentication. No token
    # cache survives a request, a credential rotation, or a tenant boundary.
    transport = ProbeTransport(settings.environment, None, settings.feishu_base_url,
                               credentials_provider=credential)
    token = attempt(checks, "token", lambda: transport.token(app_id, owner))
    if not token:
        return checks

    def lookup():
        result = transport.directory_search(token, email=email)
        if result["permission_denied"]:
            raise DeliveryError("permission_denied", "failed", missing_scopes=result["missing_scopes"])
        if len(result["candidates"]) == 1:
            return result["candidates"][0]["open_id"]

    member = attempt(checks, "lookup_id", lookup) if email else None
    if not confirm_side_effects:
        for name in ("create_chat", "add_member", "message_and_resource"):
            checks[name] = "requires_side_effects"
        return checks

    chat = attempt(checks, "create_chat", lambda: transport.create_chat(token, "W2F permission test"))
    if not chat:
        return checks
    if member:
        attempt(checks, "add_member", lambda: transport.add_chat_members(token, chat["chat_id"], [member])["ok"])

    def message_and_resource():
        # Only fixed synthetic data, only to the group just created by this app.
        pixel = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        transport.upload_image(token, pixel)
        transport.upload_file(token, b"W2F permission test", "probe.txt")
        return transport.send(dict(receive_id=chat["chat_id"], msg_type="text",
                                   content=json.dumps({"text": "W2F permission test"}),
                                   uuid=str(uuid.uuid4())), token)

    attempt(checks, "message_and_resource", message_and_resource)
    return checks
