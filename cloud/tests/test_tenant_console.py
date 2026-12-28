"""Tenant console contracts through verified HTTPS and a private PostgreSQL cluster."""
from dataclasses import replace
import secrets
import time

from cloud.tests.test_tenant_pairing import ADMIN, HTTPSFixture, PASSWORD
from w2f_protocol.relay import fingerprint


class Console(HTTPSFixture):
    @classmethod
    def configure(cls, settings):
        # Keep the original P1 15-minute contract under an explicit short policy.
        return replace(settings, binding_minutes=15)

    def deliver(self, owner):
        target, _ = self.app(owner)
        device, auth, account = self.pair(owner)
        source = secrets.token_hex(32)
        self.call("PUT", "/device/sources", auth, account_ref=account, sources=[source])
        binding = self.call("POST", "/bindings", owner, device_id=device, source_ref=source, **target)
        header = dict(account_ref=account, source_ref=source, binding_id=binding["id"], event=secrets.token_hex(32),
                      alias=None, parent=None, part=0, total=1, expires=int(time.time()) + 240)
        text = "synthetic-body-" + secrets.token_hex(16)
        receipt = self.call("POST", "/device/relay", auth, **header, text=text,
                            digest=fingerprint(auth[7:], header, text))
        self.assertEqual(receipt["state"], "delivered")
        return binding["id"], auth, account

    def test_delivery_is_owner_only_counts_without_content_or_receipts(self):
        owner, other = self.tenant(), self.tenant()
        binding, device, _ = self.deliver(owner)
        row, = self.call("GET", "/delivery", owner)
        self.assertTrue(row.pop("last_received_at"))
        self.assertEqual(row, dict(binding_id=binding, kind="text", state="delivered", count=1))
        self.assertEqual(self.call("GET", "/delivery", other), [])
        self.call("GET", "/delivery", device, 401)
        self.assertEqual(self.http.get("/delivery", auth=ADMIN).status_code, 401)
        self.call("GET", "/delivery?binding_id=" + binding, other, 422)
        self.query("UPDATE access_relay SET created_at=now()-interval '25 hours' WHERE binding_id=%s", binding)
        self.assertEqual(self.call("GET", "/delivery", owner), [])

    def browser_account(self):
        import httpx
        import ssl
        browser = httpx.Client(base_url=self.http.base_url, trust_env=False,
                               verify=ssl.create_default_context(cafile=str(self.ca)),
                               headers={"Origin": self.url, "X-W2F-Browser": "1"})
        self.addCleanup(browser.close)
        invite = self.http.post("/admin/invitations", auth=ADMIN, headers={"X-W2F-Admin": "1"}, json={}).json()
        login = dict(login=secrets.token_hex(8), password=PASSWORD)
        browser.headers["X-W2F-CSRF"] = browser.get("/browser").json()["csrf"]
        response = browser.post("/redeem", json=dict(login, code=invite["code"]))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("token", response.json())
        for flag in ("__Host-", "Secure", "HttpOnly", "SameSite=strict", "Path=/"):
            self.assertIn(flag, response.headers["set-cookie"])
        return browser, login

    def test_browser_session_isolated_and_forgery_blocked(self):
        browser, login = self.browser_account()
        csrf = browser.get("/session").json()["csrf"]
        other = self.tenant()
        for headers in ({}, {"X-W2F-CSRF": "invalid"}, {"X-W2F-CSRF": csrf, "Origin": "https://evil.invalid"},
                        {"X-W2F-CSRF": csrf, "Sec-Fetch-Site": "same-site"}):
            response = browser.post("/pairings", json={}, headers=headers)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(browser.get("/apps", auth=ADMIN).status_code, 401)
        self.assertEqual(browser.get("/apps", headers={"Authorization": other}).status_code, 401)
        self.assertEqual(browser.get("/admin/health", auth=ADMIN).status_code, 401)
        self.assertEqual(browser.delete("/session", headers={"X-W2F-CSRF": csrf}).status_code, 200)
        self.assertFalse(browser.cookies)
        self.assertEqual(browser.get("/session").status_code, 401)
        self.assertEqual(browser.post("/login", json=login, headers={"Origin": "null"}).status_code, 403)
        browser.headers["X-W2F-CSRF"] = browser.get("/browser").json()["csrf"]
        self.assertEqual(browser.post("/login", json=login).status_code, 200)
        self.assertEqual(browser.delete("/session", headers={"X-W2F-CSRF": csrf}).status_code, 403)
        self.query("UPDATE access_sessions SET expires_at=now() WHERE tenant_id=%s",
                   browser.get("/session").json()["tenant_id"])
        self.assertEqual(browser.get("/session").status_code, 401)
        self.assertFalse(browser.cookies)

    def test_erase_revokes_every_identity_and_only_this_account(self):
        browser, login = self.browser_account()
        session = browser.get("/session").json()
        owner = "Bearer " + self.call("POST", "/login", **login)["token"]
        other = self.tenant()
        _, auth, account = self.deliver(owner)
        _, second, ref = self.pair(owner)
        ticket = self.ticket(owner)
        _, live, other_ref = self.deliver(other)
        before = self.call("GET", "/delivery", other)
        path = "/account/erase"
        body = dict(confirm="清除本租户", password=PASSWORD)
        self.assertEqual(browser.post(path, json=body).status_code, 403)
        browser.headers["X-W2F-CSRF"] = session["csrf"]
        for change, expected in [({"confirm": ""}, 422), ({"password": "incorrect"}, 403),
                                 ({"tenant_id": self.call("GET", "/session", other)["tenant_id"]}, 422)]:
            self.assertEqual(browser.post(path, json=body | change).status_code, expected)
        self.assertEqual(self.http.post(path, auth=ADMIN, json=body).status_code, 401)
        self.assertEqual(len(self.call("GET", "/devices", owner)), 2)
        result = browser.post(path, json=body)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), dict(erased=True, devices=2, apps=1, bindings=1, fragments=1, media=0))
        self.assertFalse(browser.cookies)
        self.call("GET", "/session", owner, 401)
        self.call("POST", "/login", status=401, **login)
        for token, value in [(auth, account), (second, ref)]:
            self.call("POST", "/device/relay/snapshot", token, 401, account_ref=value)
        self.call("POST", "/pair", auth, 403, account_ref=account, **ticket)
        for table in ("sessions", "apps", "devices", "bindings", "relay", "relay_media", "targets", "pairings", "budgets", "cooldowns"):
            self.assertFalse(self.query(f"SELECT 1 FROM access_{table} WHERE tenant_id=%s", session["tenant_id"]))
        self.assertEqual(self.call("GET", "/delivery", other), before)
        self.assertTrue(self.call("POST", "/device/status", live, account_ref=other_ref)["bindings"])

    def test_anonymous_browser_writes_and_all_cookie_writes_require_csrf(self):
        for path in ("/redeem", "/login"):
            self.assertEqual(self.http.post(path, headers={"Origin": self.url}, json={}).status_code, 403)
        browser, _ = self.browser_account()
        csrf = browser.get("/session").json()["csrf"]
        routes = {"POST": ("/apps", "/apps/x/credentials", "/apps/x/state", "/apps/x/preflight", "/pairings",
                           "/bindings", "/bindings/x/state", "/bindings/x/renew", "/account/erase", "/bindings/create"),
                  "DELETE": ("/session", "/sessions", "/devices/x", "/bindings/x", "/apps/x", "/pairings/x")}
        for method, paths in routes.items():
            for path in paths:
                for changes in ({"Origin": "null"}, {"Origin": "https://other.invalid"},
                                {"Sec-Fetch-Site": "cross-site"}, {"X-W2F-CSRF": ""}, {"X-W2F-CSRF": "x"}):
                    resp = browser.request(method, path, json={}, headers={"X-W2F-CSRF": csrf} | changes)
                    self.assertEqual(resp.status_code, 403, path)
                    self.assertIn("default-src 'none'", resp.headers["content-security-policy"])

    def test_login_and_invitation_throttling(self):
        for path, extra, error in [("/login", {}, 401), ("/redeem", {"code": "Z"*43}, 403)]:
            body = dict(login=secrets.token_hex(8), password=PASSWORD, **extra)
            codes = [self.http.post(path, json=body).status_code for _ in range(12)]
            self.assertEqual(codes[0], error)
            self.assertEqual(codes[-1], 429)

    def test_create_pause_resume_heartbeat_delete_and_foreign_cookie_denials(self):
        browser, _ = self.browser_account()
        browser.headers["X-W2F-CSRF"] = browser.get("/session").json()["csrf"]
        owner = self.tenant()
        app, appid = self.app(owner)
        device, auth, account = self.pair(owner)
        source = secrets.token_hex(32)
        spec = dict(device_id=device, source_ref=source, **app)
        spec.pop("chat_id")
        self.mock.departments[appid] = {"0": {"users": [dict(email="member@example.invalid", open_id="ou_peer")]}}
        spec["email"] = "member@example.invalid"
        self.call("PUT", "/device/sources", auth, account_ref=account, sources=[source])
        self.call("POST", "/bindings/create", owner, 422, **(spec | dict(confirmed=False)))
        bound = self.call("POST", "/bindings/create", owner, **spec)
        self.assertEqual(bound["id"], bound["stream_id"])
        path = "/bindings/" + bound["id"]
        app_path = "/apps/" + app["application_id"]
        device_path = "/devices/" + device
        ticket = self.ticket(owner)
        for method, url, body in [
            ("GET", app_path, None), ("GET", device_path, None), ("GET", device_path+"/sources", None),
            ("GET", path, None), ("DELETE", path, None), ("DELETE", app_path, None),
            ("DELETE", device_path, None), ("DELETE", "/pairings/"+ticket["pairing_id"], None),
            ("POST", app_path+"/state", dict(enabled=False, revision=1)),
            ("POST", app_path+"/credentials", dict(revision=1, app_secret="synthetic-rotated")),
            ("POST", app_path+"/preflight", {}), ("POST", path+"/state", dict(paused=True)),
            ("POST", "/bindings/create", spec), ("POST", "/bindings", dict(device_id=device, source_ref=source, **app)),
        ]:
            self.assertEqual(browser.request(method, url, json=body).status_code, 404, url)
        self.assertTrue(self.call("GET", device_path, owner)["online"])
        self.call("POST", path+"/state", owner, paused=True)
        for route in ("/device/status", "/device/relay/snapshot"):
            self.assertEqual(self.call("POST", route, auth, account_ref=account)["bindings"], [])
        self.call("POST", "/device/relay/check", auth, 403, account_ref=account,
                  binding_id=bound["id"], source_ref=source)
        self.call("POST", path+"/state", owner, paused=False)
        self.assertTrue(self.call("POST", "/device/relay/snapshot", auth, account_ref=account)["bindings"])
        self.call("DELETE", app_path, owner)
        self.assertEqual(self.call("GET", "/apps", owner), [])
        self.assertEqual(self.call("GET", "/bindings", owner), [])
        self.assertEqual(self.call("POST", "/device/status", auth, account_ref=account)["bindings"], [])

    def test_admin_rate_limit_is_separate_from_platform_throttling(self):
        owner = self.tenant()
        binding, auth, account = self.deliver(owner)
        tenant = self.call("GET", "/session", owner)["tenant_id"]
        route = "/admin/limits/" + tenant
        check = dict(binding_id=binding, account_ref=account,
                     source_ref=self.call("GET", "/bindings/"+binding, owner)["source_ref"])
        self.call("PUT", route, owner, 401, limited=True)
        for limited, state in ((True, "retry"), (False, "ready")):
            response = self.http.put(route, auth=ADMIN, json=dict(limited=limited), headers={"X-W2F-Admin":"1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.call("POST", "/device/relay/check", auth, **check)["state"], state)
            quota, = [q for q in self.http.get("/admin/quotas", auth=ADMIN).json() if q["tenant_id"] == tenant]
            self.assertEqual(quota["limited"], limited)
            self.assertEqual(set(quota), {"tenant_id", "app_limit", "limited"})

    def test_foreign_source_and_scope_projection(self):
        browser, login = self.browser_account()
        browser.headers["X-W2F-CSRF"] = browser.get("/session").json()["csrf"]
        owner = "Bearer " + self.call("POST", "/login", **login)["token"]
        app, appid = self.app(owner)
        device, _, _ = self.pair(owner)
        other = self.tenant()
        _, auth, account = self.pair(other)
        source = secrets.token_hex(32)
        self.call("PUT", "/device/sources", auth, account_ref=account, sources=[source])
        self.assertEqual(browser.post("/bindings", json=dict(device_id=device, source_ref=source, **app)).status_code, 404)
        self.mock.app_modes[appid] = "permission_create"
        result = browser.post("/apps/"+app["application_id"]+"/preflight", json=dict(confirm_side_effects=True))
        self.assertEqual(result.json()["missing_scopes"], {"create_chat":["im:chat", "im:chat:create"]})
        self.assertNotIn(self.mock.apps[appid], result.text)

    def test_erase_while_probing_or_awaiting_a_text_receipt(self):
        from concurrent.futures import ThreadPoolExecutor

        other = self.tenant()
        _, peer, ref = self.deliver(other)
        for before_send in (True, False):
            owner = self.tenant()
            binding, auth, account = self.deliver(owner)
            resource = self.call("GET", "/bindings/"+binding, owner)
            chat = resource["chat_id"]
            header = dict(binding_id=binding, account_ref=account, source_ref=resource["source_ref"],
                          expires=int(time.time())+240, part=0, total=1, event=secrets.token_hex(32),
                          alias=None, parent=None)
            text = "in-flight-" + secrets.token_hex(10)
            body = dict(header, text=text, digest=fingerprint(auth[7:], header, text))
            self.mock.accepted.clear()
            self.mock.release.clear()
            (self.mock.probe_modes if before_send else self.mock.chat_modes)[chat] = "slow"
            with ThreadPoolExecutor(2) as workers:
                sending = workers.submit(self.http.post, "/device/relay", headers={"Authorization":auth}, json=body)
                try:
                    self.assertTrue(self.mock.accepted.wait(4))
                    erase = workers.submit(self.call, "POST", "/account/erase", owner,
                                           confirm="清除本租户", password=PASSWORD)
                    if before_send:
                        self.assertTrue(erase.result(3)["erased"])
                    self.assertTrue(self.call("POST", "/device/status", peer, account_ref=ref)["bindings"])
                finally:
                    self.mock.release.set()
                self.assertTrue(erase.result(4)["erased"])
                self.assertEqual(sending.result(4).status_code, 401 if before_send else 200)
            self.call("POST", "/device/relay", auth, 401, **body)
            self.assertEqual(sum(m["text"] == text for m in self.mock.sent_messages), int(not before_send))
            self.assertFalse(self.query("SELECT 1 FROM access_relay WHERE binding_id=%s", binding))

    def test_logout_all_cookies_and_admin_read_boundary(self):
        browser, login = self.browser_account()
        browser.headers["X-W2F-CSRF"] = browser.get("/session").json()["csrf"]
        first = browser.cookies.get("__Host-w2f")
        second = self.call("POST", "/login", **login)["token"]
        for path in ("/apps", "/devices", "/bindings", "/delivery", "/diagnostics", "/session"):
            self.assertEqual(self.http.get(path, auth=ADMIN).status_code, 401)
            self.assertEqual(self.http.get(path).status_code, 401)
        for path in ("/api/v1/messages/id", "/api/v1/media/id/content", "/api/admin/diagnostics"):
            self.assertEqual(self.http.get(self.url+path, auth=ADMIN).status_code, 404)
        self.assertEqual(browser.delete("/sessions").status_code, 200)
        self.assertFalse(browser.cookies)
        for token in (first, second):
            response = self.http.get("/session", headers={"Cookie":"__Host-w2f="+token})
            self.assertEqual(response.status_code, 401)

    def test_manual_renew_only_while_authorized_no_earlier_deadline_rewritten(self):
        owner, other = self.tenant(), self.tenant()
        binding, _, _ = self.deliver(owner)
        path = "/bindings/" + binding
        deadline = self.query("SELECT expires FROM access_relay WHERE binding_id=%s", binding)
        self.query("UPDATE access_bindings SET expires_at=now()+interval '1 minute' WHERE id=%s", binding)
        self.call("POST", path+"/renew", other, 404, confirmed=True)
        self.call("POST", path+"/renew", owner, 422, confirmed=False)
        self.call("POST", path+"/state", owner, paused=True)
        self.call("POST", path+"/renew", owner, 409, confirmed=True)
        self.call("POST", path+"/state", owner, paused=False)
        result = self.call("POST", path+"/renew", owner, confirmed=True)
        self.assertEqual(result["id"], binding)
        self.assertTrue(self.query("""SELECT 1 FROM access_bindings WHERE id=%s AND
            expires_at BETWEEN now()+interval '14 minutes' AND now()+interval '15 minutes'""", binding))
        self.assertEqual(self.query("SELECT expires FROM access_relay WHERE binding_id=%s", binding), deadline)
        self.query("UPDATE access_bindings SET expires_at=now() WHERE id=%s", binding)
        self.call("POST", path+"/renew", owner, 409, confirmed=True)
