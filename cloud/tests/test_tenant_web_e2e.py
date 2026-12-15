"""P1 browser proof. Opt in with W2F_CONSOLE_E2E=1 and a local Playwright Chromium."""
import base64
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import unittest

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from client import pairing
from cloud.tests.test_tenant_media import MediaFixture, PNG, SYNTHETIC
from cloud.tests.test_tenant_relay import ADMIN, PASSWORD


@unittest.skipUnless(os.environ.get("W2F_CONSOLE_E2E") == "1", "requires local Chromium")
class Web(MediaFixture):
    def setUp(self):
        super().setUp()
        from playwright.sync_api import sync_playwright

        spki = x509.load_pem_x509_certificate((self.root/"tls/server.crt").read_bytes()).public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        pin = base64.b64encode(hashlib.sha256(spki).digest()).decode()
        api = sync_playwright().start()
        self.addCleanup(api.stop)
        self.browser = api.chromium.launch(channel="chromium", args=[
            "--ignore-certificate-errors-spki-list=" + pin, "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
        self.addCleanup(self.browser.close)
        self.errors, self.responses, self.pages = [], [], []
        self.server_logs = []
        capture = logging.Handler()
        capture.emit = lambda record: self.server_logs.append(record.getMessage())
        logging.getLogger().addHandler(capture)
        self.addCleanup(logging.getLogger().removeHandler, capture)
        self.private = [PASSWORD, ADMIN[1], self.mark, "mock-token-"]
        self.evidence = Path(".qa-results/tenant-console")
        self.evidence.mkdir(parents=True, exist_ok=True)

    def page(self, admin=False, mobile=False):
        context = self.browser.new_context(viewport=dict(width=390, height=844) if mobile else dict(width=1280, height=900),
                                           is_mobile=mobile, has_touch=mobile, service_workers="block")
        self.addCleanup(context.close)
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(self.url+"/")
                      else route.abort())
        page = context.new_page()
        self.pages.append(page)
        page.set_default_timeout(5000)
        page.add_init_script("""window.violations = 0;
            document.addEventListener("securitypolicyviolation", () => window.violations++);""")
        page.on("console", lambda msg: self.errors.append("console") if msg.type == "error" else None)
        page.on("pageerror", lambda _: self.errors.append("pageerror"))
        page.on("requestfailed", lambda _: self.errors.append("failed"))
        page.on("response", lambda r: self.responses.append(r))
        page.on("dialog", lambda dialog: (self.errors.append("dialog"), dialog.dismiss()))
        page.goto(self.url + ("/console/admin" if admin else "/console"))
        self.assertTrue(all(r.status == 200 for r in self.responses))
        return page

    def click(self, page, label):
        page.get_by_role("button", name=label, exact=True).click()

    def admin(self):
        page = self.page(admin=True)
        page.get_by_label("管理员账号").fill(ADMIN[0])
        page.get_by_label("管理员口令").fill(ADMIN[1])
        self.click(page, "管理员登录")
        page.get_by_text("一次性邀请", exact=True).wait_for()
        return page

    def invite(self, page):
        self.click(page, "签发邀请码")
        code = page.locator("#invite").inner_text()
        self.assertEqual(len(code), 43)
        self.click(page, "隐藏邀请码")
        return code

    def test_two_tenants(self):
        admin = self.admin()
        self.invite(admin)
        self.click(admin, "撤销邀请")
        admin.get_by_text("邀请已撤销").wait_for()
        codes = [self.invite(admin) for _ in range(2)]
        self.assertFalse(codes[0] == codes[1])
        people = [self.onboard(code, index) for index, code in enumerate(codes)]
        devices = [self.bind(page, app, index) for index, (page, _, app) in enumerate(people)]
        a, b = people[0][0], people[1][0]
        extra = self.page()
        self.login(extra, people[0][1])
        self.assertFalse(admin.get_by_text("飞书应用", exact=True).count())
        credentials = [next(c["value"] for c in p.context.cookies() if c["name"] == "__Host-w2f")
                       for p in (a, extra)]
        state = pairing.load(devices[0]/"state/pairing.json")
        root = devices[0]
        for kind in ("image", "file", "file", "image"):
            self.add(root, kind)
        self.attach(root, 2, PNG)
        self.attach(root, 3, b"")
        with self.attach(root, 4, b"").open("wb") as stream:
            stream.truncate(30*1024**2+1)
        counts = self.cli(root)
        self.assertEqual([counts[k] for k in ("media_delivered", "media_pending", "media_corrupt",
                                              "media_oversize")], [1, 1, 1, 1])
        self.click(a, "刷新")
        a.get_by_text("成功 5", exact=True).wait_for()
        media = a.get_by_text("媒体原件 · 单独计数", exact=True).locator("xpath=following-sibling::div[1]")
        for label in ("成功 1", "待补 1", "失败 2", "待核对 0", "media_corrupt", "media_oversize"):
            media.get_by_text(label, exact=True).wait_for()
        self.capture(a, "media")
        self.click(b, "刷新")
        b.get_by_text("成功 1", exact=True).wait_for()
        self.assertNotIn("media_corrupt", b.locator("body").inner_text())
        self.assertNotIn("媒体原件 · 单独计数", b.locator("h2").all_text_contents())
        a.get_by_text("账号与数据").click()
        self.click(a, "清除本租户数据")
        self.capture(a, "erase")
        self.click(a, "取消")
        self.click(a, "清除本租户数据")
        a.get_by_label("输入“清除本租户”").fill("清除本租户")
        a.get_by_label("再次输入登录口令").fill(PASSWORD)
        self.click(a, "确认清除")
        a.get_by_text("本租户已清除", exact=False).wait_for()
        self.assertFalse(any(c["name"] == "__Host-w2f" for c in a.context.cookies()))
        for cookie in credentials:
            self.assertEqual(self.http.get("/session", headers={"Cookie":"__Host-w2f="+cookie}).status_code, 401)
        self.call("POST", "/device/relay/snapshot", "Device "+state["token"], 401, account_ref=state["account_ref"])
        self.assertFalse(self.query("SELECT 1 FROM access_bindings WHERE device_id=%s", state["device_id"]))
        self.assertFalse(self.query("SELECT 1 FROM access_relay WHERE binding_id=%s", state["bindings"][0]["binding_id"]))
        self.assertFalse(self.query("SELECT 1 FROM access_relay_media WHERE binding_id=%s",
                                    state["bindings"][0]["binding_id"]))
        self.assertEqual(self.cli(root, fail=True)["error"]["code"], "device_unauthorized")
        self.assertFalse(self.local(root, "SELECT 1 FROM relay_media"))
        self.assertEqual(len(self.query("SELECT 1 FROM access_apps")), 1)
        self.click(b, "3 选群绑定")
        self.click(b, "暂停投递")
        self.click(b, "恢复投递")
        self.click(b, "手动续期")
        self.assertIn("24 小时", b.locator("dialog").inner_text())
        self.click(b, "确认续期")
        b.get_by_text("已续期", exact=False).wait_for()
        self.click(b, "4 投递状态")
        b.get_by_text("成功 1", exact=True).wait_for()
        b.get_by_text("在线", exact=True).wait_for()
        self.append(devices[1], "second-"+self.mark)
        self.assertEqual(self.cli(devices[1])["pending"], 0)
        self.click(b, "刷新")
        b.get_by_text("成功 2", exact=True).wait_for()
        self.capture(b, "survivor")
        self.click(b, "3 选群绑定")
        self.click(b, "解绑")
        self.click(b, "确认解绑")
        b.get_by_text("绑定已解除").wait_for()
        self.click(b, "2 配对设备")
        self.click(b, "吊销设备")
        self.click(b, "确认吊销设备")
        b.get_by_text("设备已吊销").wait_for()
        self.click(b, "1 飞书应用")
        b.get_by_text("管理应用").click()
        self.click(b, "禁用")
        self.click(b, "确认禁用")
        b.get_by_text("应用已禁用").wait_for()
        b.get_by_text("管理应用").click()
        self.click(b, "启用")
        self.click(b, "确认启用")
        b.get_by_text("应用已启用").wait_for()
        b.get_by_text("管理应用").click()
        self.click(b, "删除应用")
        self.click(b, "确认删除应用")
        b.get_by_text("应用已删除").wait_for()
        self.click(admin, "刷新")
        admin.get_by_text("1 个租户", exact=False).wait_for()
        self.click(admin, "限流 10 分钟")
        self.click(admin, "确认限流")
        self.click(admin, "解除限流")
        self.click(admin, "确认解除限流")
        admin.get_by_label("应用名额").fill("2")
        self.click(admin, "保存配额")
        admin.get_by_text("配额已保存").wait_for()
        self.verify_safe()

    def onboard(self, code, index):
        page = self.page(mobile=bool(index))
        login = secrets.token_hex(6)
        self.click(page, "邀请码注册")
        page.get_by_label("邀请码", exact=True).fill(code)
        page.get_by_label("登录名").fill(login)
        page.get_by_label("登录口令").fill(PASSWORD)
        self.click(page, "注册并登录")
        self.click(page, "退出登录")
        self.login(page, login)
        app = "cli_verify_" + secrets.token_hex(12)
        secret = "synthetic-" + secrets.token_hex(20)
        self.private.extend([app, secret])
        self.mock.apps[app] = secret
        self.mock.departments[app] = {"0": {"users": [dict(email="member@example.invalid", open_id="ou_peer")]}}
        page.get_by_label("App ID").fill(app)
        page.get_by_label("App Secret").fill(secret)
        self.click(page, "登记应用")
        page.get_by_text("管理应用").click()
        self.click(page, "轮换凭据")
        updated = "synthetic-" + secrets.token_hex(20)
        self.private.append(updated)
        page.get_by_label("新 App Secret").fill(updated)
        self.click(page, "确认轮换")
        page.get_by_text("凭据已轮换", exact=False).wait_for()
        self.mock.apps[app] = updated
        self.assertTrue(page.get_by_role("button", name="完整体检").is_disabled())
        self.click(page, "只读体检")
        page.get_by_text("需确认写入", exact=True).first.wait_for()
        self.assertFalse(self.mock.count_requests(path_prefix="/open-apis/im", app_id=app))
        self.mock.app_modes[app] = "permission_create"
        page.get_by_label("我已获同意").check()
        self.click(page, "完整体检")
        page.get_by_text("缺少权限 im:chat、im:chat:create").wait_for()
        content = page.content()
        self.assertFalse(any(s in content for s in self.private))
        self.mock.app_modes[app] = "success"
        page.get_by_label("飞书邮箱").fill("member@example.invalid")
        page.get_by_label("我已获同意").check()
        self.click(page, "完整体检")
        page.get_by_text("五项均通过", exact=True).wait_for()
        self.assertEqual(page.get_by_text("通过", exact=True).count(), 5)
        self.capture(page, "checks-" + str(index))
        return page, login, app

    def login(self, page, login):
        page.get_by_label("登录名").fill(login)
        page.get_by_label("登录口令").fill(PASSWORD)
        self.click(page, "登录")
        page.get_by_role("button", name="退出登录", exact=True).wait_for()

    def capture(self, page, name):
        if self._testMethodName != "test_two_tenants":
            return
        content = page.content()
        self.assertFalse(any(s in content for s in self.private))
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        page.screenshot(path=self.evidence/(name+".png"), full_page=True)

    def bind(self, page, app, index):
        root = self.root / secrets.token_hex(8)
        root.mkdir(mode=0o700)
        (root/"temp").mkdir()
        reader = root/"reader"
        reader.write_text(f"#!{sys.executable}\n" + SYNTHETIC)
        reader.chmod(0o700)
        self.inputs[root] = dict(account="acct-"+self.mark, nickname="nick-"+self.mark, name="file-"+self.mark,
                                 groups=[self.group, "hidden@chatroom"], rows=[])
        self.append(root, self.history)
        self.click(page, "2 配对设备")
        if index:
            self.click(page, "生成六位码")
            self.click(page, "撤销配对码")
            page.get_by_text("配对码已撤销").wait_for()
        self.click(page, "生成六位码")
        code = page.locator("#code").inner_text()
        self.assertRegex(code, "^[0-9]{6}$")
        ticket = root/"ticket"
        request_id = page.locator("#request").inner_text()
        if index:
            with page.expect_download() as download:
                self.click(page, "保存配对票")
            download.value.save_as(ticket)
            saved = json.loads(ticket.read_text())
            self.assertTrue(saved["code"] == code and saved["id"] == request_id)
        else:
            ticket.write_text(json.dumps(dict(pairing_id=request_id, code=code)))
        ticket.chmod(0o600)
        self.cli(root, "pair", "--reader", reader, "--code-file", ticket, "--url", self.url, "--ca-file", self.ca)
        ticket.unlink()
        consent = root/"allow"
        consent.write_text(json.dumps([self.group]))
        consent.chmod(0o600)
        self.cli(root, "pair-sources", "--consent-file", consent)
        consent.unlink()
        self.click(page, "3 选群绑定")
        source = page.get_by_label("授权来源")
        self.assertFalse(source.is_checked())
        source.check()
        chat = "oc_" + secrets.token_hex(16)
        self.mock.chats[app][chat] = dict(chat_id=chat, name=self.mark)
        if index:
            page.get_by_label("新建飞书群并邀请本人").check()
            page.get_by_label("本人飞书邮箱").fill("member@example.invalid")
        else:
            page.get_by_label("目标群 ID").fill(chat)
        self.click(page, "建立绑定")
        self.assertIn("24 小时", page.locator("dialog").inner_text())
        self.click(page, "确认绑定")
        page.get_by_text("暂无投递", exact=True).wait_for()
        self.assertEqual(self.cli(root)["initialized"], 1)
        self.append(root, "body-"+self.mark)
        self.assertEqual(self.cli(root)["pending"], 0)
        self.click(page, "刷新")
        page.get_by_text("成功 1", exact=True).wait_for()
        self.capture(page, "delivery-" + str(index))
        return root

    def verify_safe(self):
        for page in self.pages:
            self.assertEqual(page.evaluate("window.violations"), 0)
            self.assertEqual(page.evaluate("localStorage.length + sessionStorage.length"), 0)
            self.assertEqual(page.evaluate("document.cookie"), "")
            self.assertIn("投递成功后清除云端中继内容", page.locator("body").inner_text())
            values = page.eval_on_selector_all("input", "xs => xs.map(x => x.value)")
            content = page.content() + str(values)
            self.assertFalse(any(s in content for s in self.private))
        for response in self.responses:
            self.assertLess(response.status, 400)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertEqual(response.headers["x-frame-options"], "DENY")
            self.assertIn("default-src 'none'", response.headers["content-security-policy"])
            data = response.body()
            self.assertFalse(any(s.encode() in data for s in self.private))
        self.assertFalse(any(s.encode() in b"".join(self.logs) for s in self.private))
        self.assertFalse(any(s in str(self.server_logs) for s in self.private))
        self.assertEqual(self.errors, [])
        print(f"normal responses={len(self.responses)} contexts={len(self.pages)} "
              "pageerror=0 console.error=0 csp=0 unexpected_http=0 failed_requests=0")

    def test_untrusted_text_and_expected_rejection(self):
        admin = self.admin()
        page, _, app = self.onboard(self.invite(admin), 0)
        self.bind(page, app, 0)
        self.click(page, "3 选群绑定")
        self.click(page, "解绑")
        self.click(page, "确认解绑")
        page.get_by_label("授权来源").check()
        hostile = "<script>alert(1)</script><img src=x onerror=alert(2)>\u202e"
        page.get_by_label("目标群 ID").fill(hostile)
        self.click(page, "建立绑定")
        modal = page.locator("dialog")
        self.assertIn(hostile[:-1], modal.inner_text())
        self.assertNotIn(hostile[-1], modal.inner_text())
        self.assertEqual(modal.locator("img, script").count(), 0)
        self.assertFalse(self.errors)
        self.click(page, "确认绑定")
        page.get_by_text("请检查输入格式与长度后重试。").wait_for()
        self.assertEqual([r.status for r in self.responses if r.status >= 400], [422])
        self.assertNotIn(hostile, self.responses[-1].text())
        self.assertEqual(page.evaluate("window.violations"), 0)
        self.assertIn(self.errors, ([], ["console"]))  # Chromium may log the expected 422.
