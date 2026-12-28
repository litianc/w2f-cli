"""Real CLI + HTTPS with a single synthetic clock in a disposable PostgreSQL cluster."""
from dataclasses import replace
from datetime import datetime, timezone
import json
import time
from unittest.mock import patch

from client.pairing import load
from cloud import tenant_pairing, tenant_relay
from cloud.store import Database
from cloud.tests.test_tenant_media import MediaFixture, PNG, MEDIA
from w2f_protocol.relay import HEADER, PROTOCOL

# Only the test CLI's wall clock changes. Never change the host clock, TLS,
# monotonic timeouts, application sources or the timestamps of business rows.
CLI = """
from datetime import datetime
import runpy, sys, time
from client import pairing
epoch = int(sys.argv.pop(1))
class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(epoch, tz)
pairing.datetime = Clock
time.time = lambda: epoch
runpy.run_module('client', run_name='__main__', alter_sys=True)
"""


class TimedMedia(MediaFixture):
    @classmethod
    def configure(cls, settings):
        # start_cluster has created and verified a fresh Unix-socket-only DB.
        # Install before migrate so even column defaults consult this clock.
        with Database(settings).connection() as db:
            db.execute("""CREATE SCHEMA fixture;
                CREATE TABLE fixture.wall(epoch bigint NOT NULL);
                INSERT INTO fixture.wall VALUES (floor(extract(epoch FROM pg_catalog.clock_timestamp())));
                CREATE FUNCTION fixture.clock_timestamp() RETURNS timestamptz LANGUAGE SQL VOLATILE
                    AS 'SELECT to_timestamp(epoch) FROM fixture.wall';
                ALTER DATABASE w2f SET search_path TO public, fixture, pg_catalog""")
        return settings

    def setUp(self):
        super().setUp()
        self.base = int(time.time())
        self.advance(0)

    def advance(self, seconds):
        self.epoch = self.base + seconds
        self.query("UPDATE fixture.wall SET epoch=%s", self.epoch)
        self.assertEqual(self.query("SELECT clock_timestamp() AS t")[0]["t"],
                         datetime.fromtimestamp(self.epoch, timezone.utc))
        tenant_relay.cleanup(self.store)

    def client_entry(self):
        return ["-c", CLI, str(self.epoch)]

    def call(self, method, path, *args, **body):
        if path == "/login":
            self.login = body
        return super().call(method, path, *args, **body)

    def pending_media(self, root):
        return self.local(root, "SELECT binding,expires,length(ciphertext),ready FROM relay_media ORDER BY binding")

    def lease(self, binding):
        return self.query("""SELECT extract(epoch FROM b.expires_at)::bigint AS binding,
            extract(epoch FROM d.expires_at)::bigint AS device
            FROM access_bindings b JOIN access_devices d ON d.id=b.device_id WHERE b.id=%s""", binding)[0]


class DefaultLease(TimedMedia):
    def test_manual_renew_preserves_longer_lease_and_never_revives_prior_binding(self):
        from cloud.app import create_app

        device = self.device()
        root, owner, app, spec, binding = device
        self.add(root, "image")
        self.assertEqual(self.cli(root)["media_pending"], 1)
        self.advance(600)
        path = "/bindings/"+binding
        self.call("POST", path+"/renew", owner, confirmed=True)
        self.assertEqual(self.lease(binding)["binding"], self.epoch + 86400)
        self.assertEqual(self.pending_media(root)[0][1], self.base + 1800)
        self.assertEqual(self.query("SELECT expires FROM access_relay_media WHERE binding_id=%s", binding),
                         [dict(expires=self.base+1800)])
        # Restart the API with a shorter policy over the same database.
        with patch.object(self.faults, "app", create_app(replace(self.store.settings, binding_minutes=2))):
            self.advance(660)
            self.call("POST", path+"/renew", owner, confirmed=True)
            self.assertEqual(self.lease(binding)["binding"], self.base + 600 + 86400)
            self.call("DELETE", path, owner)
            self.call("POST", path+"/renew", owner, 409, confirmed=True)
            new = self.call("POST", "/bindings", owner, **spec)["id"]
            self.assertNotEqual(new, binding)
            self.call("POST", path+"/renew", owner, 409, confirmed=True)
            self.assertEqual(self.lease(new)["binding"], self.epoch + 120)
        # Restoring the default must not silently renew a short lease.
        self.advance(779)
        self.cli(root)
        self.call("GET", "/bindings/"+new, owner)
        self.assertEqual(self.lease(new)["binding"], self.base+780)
        self.advance(780)
        self.call("POST", "/bindings/"+new+"/renew", owner, 409, confirmed=True)
        self.assertFalse(self.uploads(app))

    def test_manual_renew_device_cap_and_revocation(self):
        root, owner, _, spec, binding = self.device()
        path = "/bindings/"+binding+"/renew"
        self.query("UPDATE access_devices SET expires_at=clock_timestamp()+interval '10 minutes' WHERE id=%s",
                   spec["device_id"])
        self.call("POST", path, owner, confirmed=True)
        self.assertEqual(self.lease(binding), dict(device=self.base+600, binding=self.base+600))
        self.call("DELETE", "/devices/"+spec["device_id"], owner)
        self.call("POST", path, owner, 409, confirmed=True)

    def test_console_pause_denies_upload_preserves_pending_then_resumes_once(self):
        device = self.device()
        root, owner, app, spec, binding = device
        self.add(root, "image")
        self.assertEqual(self.cli(root)["media_pending"], 1)
        before = self.pending_media(root)
        anchor = self.messages(app)[0]["message_id"]
        self.attach(root, 1, PNG)
        auth, item = self.identity(device, 0, anchor)
        path = "/bindings/"+binding
        self.call("POST", path+"/state", owner, paused=True)
        self.advance(660)
        self.binary(auth, item, status=403)
        check = dict(account_ref=item["account_ref"], bindings=[binding])
        self.assertEqual(self.call("POST", MEDIA+"/retired", auth, **check)["retired"], [])
        self.assertFalse(self.cli(root, "pair-status")["bindings"])
        result = self.cli(root)
        self.assertEqual((result["media_pending"], result["media_retired"]), (1, 0))
        self.assertEqual(self.pending_media(root), before)
        self.assertFalse(self.uploads(app))
        self.advance(1740)
        self.call("POST", path+"/state", owner, paused=False)
        self.assertEqual(self.lease(binding)["binding"], self.base+86400)
        self.assertEqual(self.cli(root)["media_delivered"], 1)
        self.assertEqual(self.cli(root)["media_pending"], 0)
        self.assertEqual(self.binary(auth, item)["state"], "already_delivered")
        self.assertEqual(self.messages(app)[1]["parent_message_id"], anchor)
        self.assertEqual(len(self.uploads(app)), 1)
        self.assertEqual(len(self.messages(app)), 2)
        self.call("DELETE", path, owner)
        self.binary(auth, item, status=403)
        self.assertEqual(self.call("POST", MEDIA+"/retired", auth, **check)["retired"], [binding])

    def test_reader_partial_and_transient_target_then_confirmed_removal(self):
        root, owner, app, spec, binding = self.device()
        self.add(root, "image")
        self.cli(root)
        before = self.pending_media(root)
        reader = root/"reader"
        script = reader.read_text()
        reader.write_text(script.replace("groups=source['groups']", "groups=[], partial=True"))
        self.assertEqual(self.cli(root, fail=True)["error"]["code"], "reader_unavailable")
        self.assertEqual(self.pending_media(root), before)
        reader.write_text(script)
        self.mock.app_modes[app] = "auth_rate"
        self.assertFalse(self.cli(root, "pair-status")["bindings"])
        self.assertEqual(self.pending_media(root), before)
        self.mock.app_modes.pop(app)
        self.assertEqual(self.cli(root, "pair-status")["bindings"][0]["binding_id"], binding)
        self.mock.chats[app][spec["chat_id"]]["bot_in_chat"] = False
        self.assertFalse(self.cli(root, "pair-status")["bindings"])
        self.assertFalse(self.pending_media(root))

    def test_credential_rotation_ends_lease_even_when_media_was_waiting(self):
        root, owner, app, spec, binding = self.device()
        self.add(root, "file")
        self.cli(root)
        self.call("POST", "/apps/"+spec["application_id"]+"/credentials", owner,
                  revision=1, app_secret="rotated-fixture-only")
        self.assertEqual(self.cli(root)["media_retired"], 1)
        self.assertFalse(self.pending_media(root))
        self.assertFalse(self.uploads(app))

    def test_partial_paused_failures_and_unknown_are_not_revocation(self):
        device = self.device()
        root, owner, app, spec, binding = device
        self.add(root, "image")
        self.cli(root)
        before = self.pending_media(root)
        self.attach(root, 1, PNG)
        self.advance(1)
        self.faults.offline = True
        self.cli(root, fail=True)
        self.faults.offline = False
        self.assertEqual(self.pending_media(root), before)
        # Omitted by a partial snapshot even though the binding is live.
        snapshot = tenant_pairing.relay_snapshot
        with patch.object(tenant_pairing, "relay_snapshot",
                          lambda *args: dict(snapshot(*args), bindings=[])):
            self.assertEqual(self.cli(root)["media_pending"], 1)
        # A disabled flag alone can be a pause. No new authorization.
        self.query("UPDATE access_bindings SET enabled=false WHERE id=%s", binding)
        self.assertEqual(self.cli(root)["media_pending"], 1)
        self.query("UPDATE access_bindings SET enabled=true WHERE id=%s", binding)
        self.assertEqual(self.pending_media(root), before)
        self.assertFalse(self.uploads(app))
        self.mock.fail_once_modes[app+":/open-apis/im/v1/images"] = "media_rate"
        self.assertEqual(self.cli(root)["media_retry"], 1)
        self.assertEqual(self.cli(root)["media_pending"], 1)
        self.advance(10)
        self.mock.chat_modes[spec["chat_id"]] = "server_error"
        self.assertEqual(self.cli(root)["media_unknown"], 1)
        self.mock.chat_modes.pop(spec["chat_id"])
        self.advance(20)
        self.assertEqual(self.cli(root)["media_unknown"], 1)
        self.assertEqual(len(self.uploads(app)), 2)
        self.call("DELETE", "/bindings/"+binding, owner)
        self.assertEqual(self.cli(root)["media_retired"], 1)
        self.assertFalse(self.pending_media(root))
        self.assertEqual(self.query("SELECT state FROM access_relay_media WHERE binding_id=%s", binding),
                         [dict(state="unknown")])

    def test_untrusted_rejections_and_account_switch(self):
        root, owner, app, spec, binding = self.device()
        self.add(root, "file")
        self.cli(root)
        before = self.pending_media(root)
        for code, body in [(401, b"{}"), (403, b"{}"), (429, b"{}")]:
            async def fault(scope, receive, send):
                await send(dict(type="http.response.start", status=code,
                                headers=[(HEADER.lower().encode(), PROTOCOL.encode())]))
                await send(dict(type="http.response.body", body=body))
            with patch.object(self.wire, "app", fault):
                self.cli(root, fail=True)
            self.assertEqual(self.pending_media(root), before)
        self.inputs[root]["account"] += "-changed"
        (root/"input").write_text(json.dumps(self.inputs[root]))
        self.wire.fail_revoke = True
        self.cli(root, fail=True)
        self.assertEqual(self.pending_media(root), before)
        self.wire.fail_revoke = False
        self.assertEqual(self.cli(root, fail=True)["error"]["code"], "account_changed")
        self.assertFalse(self.pending_media(root))

    def test_native_reply_at_9_11_29_and_absolute_expiry_at_30(self):
        device = self.device()
        root, owner, app, spec, binding = device
        for _ in range(4):
            self.add(root, "image")
        self.assertEqual(self.cli(root)["media_pending"], 4)
        anchors = self.messages(app)
        self.assertEqual(len(anchors), 4)
        self.assertEqual(self.lease(binding)["device"], self.base + 30*86400)
        self.assertTrue(all(r[1] == self.base + 1800 and r[2] and r[3] for r in self.pending_media(root)))
        for i, minute in enumerate((9, 11, 29)):
            self.advance(minute*60)
            aliases = self.query("SELECT alias FROM access_relay WHERE binding_id=%s", binding)
            self.assertEqual(sum(r["alias"] is not None for r in aliases), 4 if minute < 10 else 0)
            self.attach(root, i+1, PNG)
            result = self.cli(root)
            self.assertEqual((result["media_delivered"], result["media_pending"]), (1, 3-i), minute)
            last = self.messages(app)[-1]
            self.assertEqual((last["receive_id"], last["parent_message_id"]),
                             (spec["chat_id"], anchors[i]["message_id"]))
        self.assertEqual(self.lease(binding)["binding"], self.base + 86400)
        self.advance(1800)
        self.attach(root, 4, PNG)
        result = self.cli(root)
        self.assertEqual((result["media_expired"], result["media_pending"]), (1, 0))
        self.assertFalse(self.pending_media(root))
        auth, item = self.identity(device, 3, anchors[3]["message_id"])
        self.assertEqual(self.binary(auth, item)["state"], "expired")
        self.assertEqual(len(self.uploads(app)), 3)
        self.assertEqual(len(self.messages(app)), 7)

    def test_device_cap_without_renewal(self):
        device = self.device()
        root, owner, app, spec, binding = device
        self.advance(30*86400 - 120)
        # Login has expired too. Exercise the tenant bind operation through
        # the normal HTTPS API with a fresh session for this same tenant.
        owner = "Bearer " + self.call("POST", "/login", **self.login)["token"]
        replacement = self.call("POST", "/bindings", owner, **spec)["id"]
        self.assertEqual(self.lease(replacement), dict(device=self.base+30*86400, binding=self.base+30*86400))
        self.cli(root)
        self.add(root, "image")
        self.assertEqual(self.cli(root)["media_pending"], 1)
        self.advance(30*86400)
        self.assertEqual(self.cli(root, fail=True)["error"]["code"], "device_unauthorized")
        self.assertFalse(self.pending_media(root))
        self.assertFalse(self.uploads(app))

    def test_unbind_rebind_and_device_revoke_do_not_touch_other_tenant(self):
        a, b = self.device(), self.device()
        root, owner, app, spec, binding = a
        for d in (a, b):
            self.add(d[0], "image")
            self.assertEqual(self.cli(d[0])["media_pending"], 1)
        self.call("DELETE", "/bindings/"+binding, owner)
        state = load(b[0]/"state/pairing.json")
        result = self.call("POST", MEDIA+"/retired", "Device "+state["token"],
                           account_ref=state["account_ref"], bindings=[binding, b[4]])
        self.assertEqual(result["retired"], [])
        new = self.call("POST", "/bindings", owner, **spec)["id"]
        self.assertNotEqual(binding, new)
        self.attach(root, 1, PNG)
        self.advance(1)
        self.assertEqual(self.cli(root)["initialized"], 1)
        self.assertFalse(self.pending_media(root))
        self.add(root, "image")
        self.assertEqual(self.cli(root)["media_pending"], 1)
        self.call("DELETE", "/devices/"+spec["device_id"], owner)
        self.assertEqual(self.cli(root, fail=True)["error"]["code"], "device_unauthorized")
        self.assertFalse(self.pending_media(root))
        self.assertFalse(self.uploads(app))
        self.assertEqual(len(self.pending_media(b[0])), 1)
        self.attach(b[0], 1, PNG)
        self.assertEqual(self.cli(b[0])["media_delivered"], 1)
        self.assertEqual(len(self.uploads(b[2])), 1)

    def test_deselection_preserves_text_and_only_removes_confirmed_binding(self):
        root, owner, app, spec, binding = self.device()
        source = self.inputs[root]
        source.update(allowed=2)
        consent = root/"allow"
        consent.write_text(json.dumps(source["groups"]))
        consent.chmod(0o600)
        (root/"input").write_text(json.dumps(source))
        select = ("pair-sources", "--consent-file", consent)
        second = self.cli(root, *select)["sources"][1]
        sibling = self.call("POST", "/bindings", owner, **(spec | dict(source_ref=second)))["id"]
        self.cli(root)
        self.add(root, "image")
        self.assertEqual(self.cli(root)["media_pending"], 2)
        self.append(root, "pending")
        self.mock.chat_modes[spec["chat_id"]] = "rate"
        self.advance(1)
        self.cli(root)
        pending = self.local(root, "SELECT identity,ciphertext FROM pending")
        self.assertTrue(pending)
        consent.write_text(json.dumps(source["groups"][1:]))
        self.faults.offline = True
        self.cli(root, *select, fail=True)
        self.assertEqual(len(self.pending_media(root)), 2)
        self.faults.offline = False
        self.mock.chat_modes.pop(spec["chat_id"])
        self.cli(root, *select)
        self.assertEqual([r[0] for r in self.pending_media(root)], [sibling])
        self.assertTrue(pending == self.local(root, "SELECT identity,ciphertext FROM pending"))
        self.call("DELETE", "/bindings/"+sibling, owner)
        self.cli(root, "pair-status")
        self.assertFalse(self.pending_media(root))


class ShortLease(TimedMedia):
    @classmethod
    def configure(cls, settings):
        return replace(super().configure(settings), binding_minutes=15)

    def test_short_not_extended_and_retired_on_boundary_or_late_restart(self):
        a, b = self.device(), self.device()
        for d in (a, b):
            self.add(d[0], "file")
            self.assertEqual(self.cli(d[0])["media_pending"], 1)
            self.assertEqual(self.lease(d[4])["binding"], self.base+900)
        self.advance(899)
        self.assertEqual(self.cli(a[0])["media_pending"], 1)
        self.advance(900)
        self.assertEqual(self.cli(a[0])["media_pending"], 0)
        self.assertFalse(self.pending_media(a[0]))
        self.advance(1740)
        self.assertTrue(self.pending_media(b[0]))
        self.attach(b[0], 1, b"late")
        self.assertEqual(self.cli(b[0])["media_pending"], 0)
        self.assertFalse(self.uploads(b[2]))
        self.assertEqual(self.lease(b[4])["binding"], self.base+900)
