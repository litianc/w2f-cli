"""Joint E/P1 proof through HTTPS, with an independent PostgreSQL and mock IM server."""
from concurrent.futures import ThreadPoolExecutor
import time
from unittest.mock import patch

from cloud import tenant_media
from cloud.store import StoreError
from cloud.tests.test_tenant_media import MEDIA, PNG, MediaFixture
from cloud.tests.test_tenant_pairing import PASSWORD
from w2f_protocol.relay import encode
from w2f_protocol.relay_media import META


class MediaConsole(MediaFixture):
    def test_delivery_projection_and_retention(self):
        root, owner, app, _, binding = self.device()
        other = self.tenant()
        for kind in ("image", "file", "file", "image", "file"):
            self.add(root, kind)
        self.attach(root, 1, PNG)
        self.attach(root, 2, b"")
        with self.attach(root, 3, b"").open("wb") as stream:
            stream.truncate(30*1024**2+1)
        self.attach(root, 5, b"")
        self.assertEqual(self.cli(root)["media_pending"], 1)
        expected = dict(kind="media", binding_id=binding, delivered=1, pending=1, failed=3, unknown=0,
                        error_code="media_oversize", error_codes=["media_corrupt", "media_oversize"])
        with self.store.authenticated(owner.split()[1]) as tenant:
            row, = tenant_media.summary(tenant)
            self.assertEqual(dict(row, binding_id=str(row["binding_id"]), kind="media"), expected)
        text, media = self.call("GET", "/delivery", owner)
        self.assertEqual(media, expected)
        self.assertTrue(text.pop("last_received_at"))
        self.assertEqual(text, dict(kind="text", state="delivered", binding_id=binding, count=5))
        self.assertEqual(self.call("GET", "/delivery", other), [])
        # No upstream/legacy error text, even if a bad value reached storage.
        self.query("""UPDATE access_relay_media SET error_code=%s,state='unknown'
                      WHERE binding_id=%s AND state='waiting'""", self.mark, binding)
        self.assertEqual(self.call("GET", "/delivery", owner)[1], dict(expected, pending=0, unknown=1))
        self.query("""UPDATE access_relay_media SET created_at=clock_timestamp()-interval '24 hours'
                      WHERE binding_id=%s""", binding)
        self.assertEqual(len(self.call("GET", "/delivery", owner)), 1)

    def clear(self, device, erase, status=200):
        _, owner, _, spec, _ = device
        if erase:
            return self.call("POST", "/account/erase", owner, status, confirm="清除本租户", password=PASSWORD)
        return self.call("DELETE", "/apps/"+spec["application_id"], owner, status)

    def test_purge_precedes_binding_delete_and_rolls_back_with_owner(self):
        device = self.device()
        root, owner, app, spec, binding = device
        self.add(root, "image")
        self.attach(root, 1, PNG)
        self.assertEqual(self.cli(root)["media_delivered"], 1)
        before = self.call("GET", "/delivery", owner)
        purge = tenant_media.purge
        for erase in (False, True):
            observed = []

            def interrupt(tenant, **kwargs):
                count = purge(tenant, **kwargs)
                row = tenant.db.execute("""SELECT id FROM access_bindings
                    WHERE tenant_id=%s AND id=%s""", (tenant.id, binding)).fetchone()
                observed.append((count, str(row["id"]), str(kwargs.get("application", ""))))
                raise StoreError("test_rollback", 503)

            with patch.object(tenant_media, "purge", interrupt):
                self.assertEqual(self.clear(device, erase, 503), {"error": "test_rollback"})
            self.assertEqual(observed, [(1, binding, "" if erase else spec["application_id"])])
            self.assertEqual(self.call("GET", "/delivery", owner), before)
            self.assertEqual(self.cli(root)["media_pending"], 0)
            self.assertEqual((len(self.uploads(app)), len(self.messages(app))), (1, 2))

    def test_remove_app_only_purges_its_own_media(self):
        first = self.device()
        root, owner, app, spec, binding = first
        self.add(root, "image")
        self.assertEqual(self.cli(root)["media_pending"], 1)
        tenant = self.call("GET", "/session", owner)["tenant_id"]
        self.store.set_quota(tenant, 2)
        with patch.object(self, "tenant", return_value=owner):
            second = self.device()
        self.add(second[0], "image")
        self.assertEqual(self.cli(second[0])["media_pending"], 1)
        self.assertEqual(self.clear(first, False), dict(deleted=True))
        self.assertEqual({r["binding_id"] for r in self.call("GET", "/delivery", owner)}, {second[4]})
        self.attach(second[0], 1, PNG)
        self.wait_media_due(second[0])
        self.assertEqual(self.cli(second[0])["media_delivered"], 1)
        self.assertEqual(len(self.uploads(second[2])), 1)
        self.assertFalse(self.uploads(app))

    def test_erase_and_remove_in_flight(self):
        survivor = self.device()
        for erase in (False, True):
            for stage in ("probe", "upload", "send"):
                with self.subTest(erase=erase, stage=stage):
                    self.race(survivor, erase, stage)

    def race(self, survivor, erase, stage):
        device = self.device()
        root, owner, app, spec, binding = device
        self.add(root, "image")
        self.assertEqual(self.cli(root)["media_pending"], 1)
        auth, item = self.identity(device, 0, None)
        chat = spec["chat_id"]
        self.mock.accepted.clear()
        self.mock.release.clear()
        if stage == "probe":
            self.mock.probe_modes[chat] = "slow"
        elif stage == "upload":
            self.mock.fail_once_modes[app+":/open-apis/im/v1/images"] = "hold_upload"
        else:
            self.mock.chat_modes[chat] = "slow"
        peer, _, peer_app, _, _ = survivor
        self.add(peer, "image")
        self.attach(peer, len(self.inputs[peer]["rows"])-1, PNG)
        sent = len(self.messages(peer_app))
        with ThreadPoolExecutor(2) as pool:
            sending = pool.submit(self.http.post, MEDIA, headers={
                "Authorization": auth, META: encode(item).decode(),
                "Content-Type": "application/octet-stream"}, content=PNG)
            try:
                self.assertTrue(self.mock.accepted.wait(4))
                clearing = pool.submit(self.clear, device, erase)
                if stage == "probe":
                    clearing.result(3)  # No external write has been admitted yet.
                else:
                    deadline = time.monotonic()+3
                    while not self.query("""SELECT 1 FROM pg_stat_activity WHERE datname=current_database()
                        AND query LIKE 'SELECT t.id,t.app_limit%%' AND cardinality(pg_blocking_pids(pid))>0"""):
                        if time.monotonic() >= deadline:
                            self.fail("No teardown waiting for the tenant lock")
                        time.sleep(.02)
                self.assertEqual(self.cli(peer)["media_delivered"], 1)
                self.assertEqual(len(self.messages(peer_app)), sent+2)
                if stage != "probe":
                    self.assertFalse(clearing.done())
            finally:
                self.mock.release.set()
            result = clearing.result(4)
            response = sending.result(4)
        self.assertEqual(result, dict(erased=True, devices=1, apps=1, bindings=1, fragments=1, media=1)
                         if erase else dict(deleted=True))
        if stage == "send":
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["state"], "delivered")
        else:
            self.assertIn(response.status_code, (401 if erase else 403, 503))
        # Replay the same bytes and poll with the old identity after commit.
        self.binary(auth, item, status=401 if erase else 403)
        item.pop("parent_message_id")
        self.call("POST", MEDIA+"/status", auth, 401 if erase else 403, **item)
        self.assertEqual(len(self.uploads(app)), int(stage != "probe"))
        self.assertEqual(len(self.messages(app)), 1 + int(stage == "send"))
        self.assertEqual(self.mock.count_requests(method="POST", path_prefix="/open-apis/im/v1/messages",
                                                  app_id=app), 1 + int(stage == "send"))
        for table, column in (("relay_media", "binding_id"), ("relay", "binding_id"), ("bindings", "id")):
            self.assertFalse(self.query(f"SELECT 1 FROM access_{table} WHERE {column}=%s", binding))
        self.assertFalse(self.query("SELECT 1 FROM access_apps WHERE id=%s", spec["application_id"]))
        self.assertEqual(self.cli(peer)["media_pending"], 0)
        self.assertEqual(len(self.messages(peer_app)), sent+2)
        self.assertNotIn(self.mark.encode(), b"".join(self.logs))
