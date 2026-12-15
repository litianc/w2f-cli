"""A browser session uses the same revocable session row, never a JS bearer token."""
import hashlib
import re
import secrets
import threading
import time
from collections import Counter

from cloud.store import StoreError

COOKIE = "__Host-w2f"
START = "__Host-w2f-start"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'")


class Attempts:
    """Bound scrypt work per process even without a gateway. Never key by a raw login or code."""
    def __init__(self):
        self.lock = threading.Lock()
        self.counts = Counter()
        self.until = 0

    def check(self, request, login):
        with self.lock:
            now = time.monotonic()
            if now >= self.until:
                self.counts.clear()
                self.until = now + 60
            peer = request.client.host if request.client else ""
            identity = (request.url.path, hashlib.sha256(login.encode()).digest())
            if self.counts[peer] >= 120 or self.counts[identity] >= 10 or len(self.counts) >= 8192:
                raise StoreError("too_many_attempts", 429)
            self.counts.update([peer, identity])


def boot(store, request, response):
    token = request.cookies.get(COOKIE)
    if token:
        try:
            with store.authenticated(token) as tenant:
                return dict(csrf=csrf(token), tenant_id=tenant.id, app_limit=tenant.app_limit)
        except StoreError as error:
            if error.status != 401:
                raise
            forget(response)
    seed = request.cookies.get(START) or secrets.token_urlsafe(32)
    response.set_cookie(START, seed, secure=True, httponly=True, samesite="strict", max_age=3600)
    return dict(csrf=csrf(seed))


def protect(request):
    cookie = request.cookies.get(COOKIE)
    headers = request.headers
    origin = headers.get("origin")
    if "authorization" in headers and request.url.path.endswith(("/browser", "/login", "/redeem")):
        raise StoreError("unauthorized", 401)
    if request.method != "GET" and origin is not None and origin != "https://" + headers["host"]:
        raise StoreError("invalid_origin", 403)
    if headers.get("sec-fetch-site") in ("same-site", "cross-site") and request.method != "GET":
        raise StoreError("invalid_origin", 403)
    if request.method != "GET" and (origin is not None or "x-w2f-browser" in headers):
        if request.url.path.endswith(("/login", "/redeem")):
            seed = request.cookies.get(START)
            if not origin or not seed or not secrets.compare_digest(
                    headers.get("x-w2f-csrf", "").encode(), csrf(seed).encode()):
                raise StoreError("invalid_csrf", 403)
    if cookie is not None:
        if "authorization" in headers or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", cookie):
            raise StoreError("unauthorized", 401)
        if request.method != "GET" and (not origin or not secrets.compare_digest(
                headers.get("x-w2f-csrf", "").encode(), csrf(cookie).encode())):
            raise StoreError("invalid_csrf", 403)


def csrf(token):
    return hashlib.sha256(("w2f-csrf/" + token).encode()).hexdigest()


def session(request, response, data):
    if request.headers.get("x-w2f-browser") == "1" or "origin" in request.headers:
        response.delete_cookie(START, secure=True, httponly=True, samesite="strict")
        token = data.pop("token")
        response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="strict", max_age=43200)
        data["csrf"] = csrf(token)
    return data


def forget(response):
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
