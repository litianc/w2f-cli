"""D. Real CLI, private PostgreSQL, verified HTTPS, synthetic reader and Feishu."""
from argparse import Namespace
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import json
import secrets
import select
import time
import uuid
from unittest.mock import patch

from client import pairing, relay
from cloud.tests.test_tenant_relay import RelayFixture

MESSAGES = "/open-apis/im/v1/messages"


class Isolation(RelayFixture):
    def setUp(self):
        super().setUp()
        self.mock.accepted.clear()
        self.mock.release.clear()
        self.addCleanup(self.mock.release.set)

    def siblings(self, same_chat=False):
        root, owner, app, spec, first = self.setup_device()
        source = self.inputs[root]
        source.update(allowed=2, groups=[self.group, "second@chatroom"])
        (root/"input").write_text(json.dumps(source))
        consent = root/"allow"
        consent.write_text(json.dumps(source["groups"]))
        consent.chmod(0o600)
        second = self.cli(root, "pair-sources", "--consent-file", consent)["sources"][1]
        consent.unlink()
        target = spec["chat_id"] if same_chat else "oc_" + uuid.uuid4().hex
        self.mock.chats[app][target] = dict(chat_id=target, name="second")
        other = self.call("POST", "/bindings", owner, **(spec | dict(source_ref=second, chat_id=target)))["id"]
        self.assertEqual(self.cli(root)["initialized"], 1)
        chats = {first: spec["chat_id"], other: target}
        return root, owner, app, [chats[k] for k in sorted(chats)]

    def test_round_robin_before_backlog(self):
        root, _, app, chats = self.siblings()
        for i in range(6):
            self.append(root, str(i))
        self.cli(root)
        rows = self.messages(app)
        self.assertEqual(len({r["receive_id"] for r in rows[:2]}), 2)
        for chat in chats:
            self.assertEqual([r["text"] for r in rows if r["receive_id"] == chat], list("012345"))

    def test_one_slow_send_does_not_stop_sibling(self):
        root, _, app, chats = self.siblings()
        self.mock.chat_modes[chats[0]] = "hold_receipt"
        self.append(root, self.mark)
        cli = self.cli(root, background=True)
        try:
            self.assertTrue(self.mock.accepted.wait(5))
            deadline = time.monotonic() + 2
            while len(self.messages(app)) < 2 and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(len(self.messages(app)), 2)
        finally:
            self.mock.release.set()
            self.logs.extend(cli.communicate(timeout=20))
        self.cli(root)
        self.assertEqual(self.mock.count_requests("POST", MESSAGES, app), 2)

    def test_transient_probe_and_app_throttle(self):
        root, owner, app, chats = self.siblings()
        self.mock.probe_modes[chats[0]] = "disconnect"
        self.append(root, self.mark)
        self.cli(root)
        self.assertEqual([m["receive_id"] for m in self.messages(app)], [chats[1]])
        self.assertTrue(all(b["enabled"] for b in self.call("GET", "/bindings", owner)))
        # The authorization probe failed *before* reading the bad source.
        self.assertEqual(self.pending(root), 0)
        self.assertEqual(sorted(self.local(root, "SELECT cursor FROM streams")), [(1,), (2,)])
        del self.mock.probe_modes[chats[0]]
        self.mock.app_modes[app] = "auth_rate"
        self.append(root, self.mark)
        self.cli(root)
        attempts = self.mock.count_requests(app_id=app)
        self.cli(root)
        self.assertEqual(self.mock.count_requests(app_id=app), attempts)
        self.assertTrue(all(b["enabled"] for b in self.call("GET", "/bindings", owner)))

    def test_shared_chat_has_one_in_flight_and_ordered_streams(self):
        root, _, app, chats = self.siblings(same_chat=True)
        for i in range(5):
            self.append(root, str(i))
        self.mock.fail_once_modes[chats[0]] = "slow"
        cli = self.cli(root, background=True)
        try:
            self.assertTrue(self.mock.accepted.wait(5))
            # A second API app with a separate event loop, gateway and DB
            # connection cannot run another probe on the busy target.
            from cloud.app import create_app
            from fastapi.testclient import TestClient
            state = pairing.load(root/"state/pairing.json")
            with TestClient(create_app(self.store.settings)) as peer:
                for stream in state["bindings"]:
                    reply = peer.post("/api/v05/device/relay/check",
                                      headers={"Authorization": "Device "+state["token"]},
                                      json=dict(binding_id=stream["binding_id"], source_ref=stream["source_ref"],
                                                account_ref=state["account_ref"]))
                    self.assertEqual(reply.json(), dict(state="retry", retry_after=1))
            time.sleep(.4)
            self.assertEqual(self.mock.count_requests("POST", MESSAGES, app), 1)
        finally:
            self.mock.release.set()
            self.logs.extend(cli.communicate(timeout=20))
        self.assertEqual(cli.returncode, 0)
        self.assertEqual(self.pending(root), 0)
        self.assertEqual(self.mock.count_requests("POST", MESSAGES, app), 10)
        receipts = self.query("""SELECT binding_id,message_id FROM access_relay WHERE binding_id=ANY(%s::uuid[])
            AND state='delivered'""", [b["binding_id"] for b in pairing.load(root/"state/pairing.json")["bindings"]])
        by_id = {r["message_id"]: r["binding_id"] for r in receipts}
        self.assertEqual(len(set(by_id.values())), 2)
        for binding in set(by_id.values()):
            self.assertEqual([m["text"] for m in self.messages(app) if by_id[m["message_id"]] == binding],
                             list("01234"))

    def test_group_retry_applies_to_siblings(self):
        root, _, app, _ = self.siblings(same_chat=True)
        self.append(root, self.mark)
        chat, = self.mock.chats[app]
        self.mock.chat_modes[chat] = "rate"
        self.cli(root)
        self.assertEqual(self.pending(root), 2)
        self.assertEqual(self.mock.count_requests("POST", MESSAGES, app), 1)


class TwoTenants(RelayFixture):
    def exercise(self, mode):
        a, b = self.setup_device(), self.setup_device()
        root, _, app, spec, binding = a
        target = spec["chat_id"]
        markers = [secrets.token_hex(18), secrets.token_hex(18)]
        expected = [[f"{marker}-{i}" for i in range(n)] for marker, n in zip(markers, (200, 5))]
        for device, texts in zip((a, b), expected):
            for text in texts:
                self.append(device[0], text)

        # Prime 13 pages via production collector (no SQL inserts). No sender
        # runs until the backlog is present and the fault has been installed.
        args = Namespace(command="relay", state_dir=root/"state", cleanup_only=False)
        state = pairing.load(args.state_dir/"pairing.json")
        with closing(relay.connect(args.state_dir/"relay.sqlite3")) as db:
            for _ in range(13):
                relay.collect(db, args.state_dir, args, state["bindings"][0], Counter())
        self.assertEqual(self.pending(root), 200)
        deadlines = self.local(root, "SELECT seq,expires FROM pending ORDER BY seq")
        modes = self.mock.chat_modes if mode in ("rate", "slow") else self.mock.probe_modes
        modes[target] = mode
        self.mock.accepted.clear()
        self.mock.release.clear()
        cli = self.cli(root, background=True)
        try:
            if mode == "rate":
                deadline = time.monotonic()+5
                while not self.mock.count_requests("POST", MESSAGES, app) and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(self.mock.count_requests("POST", MESSAGES, app), 1)
            else:
                self.assertTrue(self.mock.accepted.wait(5))
            start = time.monotonic()
            result = self.cli(b[0])
            duration = time.monotonic() - start
            self.assertEqual(result["delivered"], 5)
            self.assertEqual(result["pending"], 0)
            self.assertTrue([m["text"] for m in self.messages(b[2])] == expected[1])
            if mode == "slow":
                time.sleep(max(0, 5.5-duration))
                self.assertIsNone(cli.poll())
                self.assertEqual(self.pending(root), 200)
                self.assertEqual(self.mock.count_requests("POST", MESSAGES, app), 1)
        finally:
            self.mock.release.set()
            self.logs.extend(cli.communicate(timeout=20))
        self.assertEqual(cli.returncode, 0)
        sent = relay.QUANTUM if mode == "slow" else 0
        self.assertEqual(len(self.messages(app)), sent)
        self.assertEqual(self.local(root, "SELECT seq,expires FROM pending ORDER BY seq"), deadlines[sent:])
        self.scan(markers, [a, b])

        def wait_for_resume():
            until, = self.local(root, "SELECT resume FROM pauses")[0]
            time.sleep(max(0, until-time.time()+.05))

        if mode == "rate":
            wait_for_resume()
            self.assertEqual(self.cli(root)["retry"], 1)
            self.assertEqual(self.mock.count_requests("POST", MESSAGES, app), 2)
        del modes[target]
        if mode != "slow":
            wait_for_resume()
        for _ in range(8):
            if not self.cli(root)["pending"]:
                break
        self.cli(root)
        self.assertEqual(self.pending(root), 0)
        for device, texts in zip((a, b), expected):
            rows = self.messages(device[2])
            self.assertTrue([r["text"] for r in rows] == texts)
            self.assertTrue(all(r["receive_id"] == device[3]["chat_id"] for r in rows))
            attempts = len(texts) + (2 if mode == "rate" and device is a else 0)
            self.assertEqual(self.mock.count_requests("POST", MESSAGES, device[2]), attempts)
        self.assertEqual(self.query("SELECT count(*) AS n FROM access_relay WHERE binding_id=%s AND state='delivered'",
                                    binding), [{"n": 200}])
        self.scan(markers, [a, b])
        print(f"scenario={mode} B5_seconds={duration:.3f} A_recovered=200", flush=True)
        self.assertLessEqual(duration, 5)

    def test_rate(self):
        self.exercise("rate")

    def test_slow(self):
        self.exercise("slow")

    def test_disconnect(self):
        self.exercise("disconnect")

    def test_unavailable(self):
        self.exercise("unavailable")


class Boundaries(RelayFixture):
    @classmethod
    def setUpClass(cls):
        interval = patch("cloud.tenant_api.SWEEP_SECONDS", .25)
        interval.start()
        cls.addClassCleanup(interval.stop)
        super().setUpClass()

    def test_independent_database_sessions_hold_caps_across_commit(self):
        from cloud.tenant_schedule import Scope, permits

        sessions = []
        with ExitStack() as held:
            def acquire(t, a, c):
                db = held.enter_context(self.store.connection())
                sessions.append(db.info.backend_pid)
                ok = permits(db, Scope(t, a, c, str(uuid.uuid4())))
                db.commit()
                if not ok:
                    db.close()
                return ok

            self.assertTrue(acquire("t", "a", "1"))
            self.assertFalse(acquire("t", "other", "1"))
            self.assertTrue(acquire("t", "a", "2"))
            self.assertFalse(acquire("t", "a", "3"))
            self.assertTrue(acquire("t", "b", "3"))
            self.assertTrue(acquire("t", "b", "4"))
            self.assertFalse(acquire("t", "c", "5"))
            for i in range(8):
                self.assertTrue(acquire(f"t{i}", f"a{i}", f"c{i}"))
            self.assertFalse(acquire("new", "new", "new"))
        with self.store.connection() as db:
            # Closing a client socket does not wait for PostgreSQL backend teardown.
            # Observe release of these sessions' locks before the single new attempt.
            deadline = time.monotonic() + 2
            while db.execute("SELECT 1 FROM pg_locks WHERE locktype='advisory' AND pid=ANY(%s)",
                             (sessions,)).fetchone():
                if time.monotonic() >= deadline:
                    self.fail("Closed test sessions retained advisory locks")
                time.sleep(.01)
            self.assertTrue(permits(db, Scope("t", "a", "1", "again")))

    def test_idle_cleanup_during_long_retry_and_cli_interval(self):
        root, _, app, spec, binding = self.setup_device()
        self.mock.chat_modes[spec["chat_id"]] = "rate"
        self.mock.retry_after = "7200"
        self.addCleanup(setattr, self.mock, "retry_after", "1")
        self.query("UPDATE access_bindings SET expires_at=clock_timestamp()+interval '5 seconds' WHERE id=%s", binding)
        self.append(root, self.mark)
        cli = self.cli(root, "relay", "--interval", "60", background=True)
        try:
            self.assertTrue(select.select([cli.stdout], [], [], 8)[0])
            self.assertEqual(json.loads(cli.stdout.readline())["retry"], 1)
            before = len(self.wire.paths)
            deadline, = self.local(root, "SELECT expires FROM pending")[0]
            row, = self.query("""SELECT expires, retry_at>clock_timestamp()+interval '7100 seconds' AS held
                                  FROM access_relay WHERE binding_id=%s""", binding)
            self.assertEqual(row, dict(expires=deadline, held=True))
            self.assertLessEqual(deadline-time.time(), 5)
            time.sleep(max(0, deadline-time.time()+1.5))
            self.assertIsNone(cli.poll())
            self.assertEqual(self.pending(root), 0)
            self.assertEqual(self.query("SELECT state,expires FROM access_relay WHERE binding_id=%s", binding),
                             [dict(state="expired", expires=deadline)])
            self.assertEqual(len(self.wire.paths), before)
            self.assertEqual(self.mock.count_requests("POST", MESSAGES, app), 1)
        finally:
            cli.terminate()
            self.logs.extend(cli.communicate(timeout=10))

    def test_scope_budget_and_cooldown_across_connections(self):
        from cloud.tenant_schedule import Scope, charge, pause, remaining
        owner = self.call("GET", "/session", self.tenant())["tenant_id"]
        second = self.call("GET", "/session", self.tenant())["tenant_id"]
        scopes = [Scope(owner, "a", "1", "x"), Scope(owner, "a", "2", "y"),
                  Scope(owner, "b", "3", "z"), Scope(second, "c", "4", "w")]
        for level, blocked in [("chat", 1), ("application", 2), ("tenant", 3)]:
            with self.store.connection() as db:
                pause(db, scopes[0], level, 120)
                pause(db, scopes[0], level, 1)
            with self.store.connection() as db:
                self.assertEqual([remaining(db, s) > 110 for s in scopes], [True]*blocked+[False]*(4-blocked))
        self.query("DELETE FROM access_cooldowns WHERE tenant_id=%s", owner)
        with patch("cloud.tenant_schedule.RATES", (1, 1, 1)):
            with self.store.connection() as db:
                self.assertTrue(charge(db, scopes[0]))
            with self.store.connection() as db:
                self.assertFalse(charge(db, scopes[2]))
                self.assertTrue(charge(db, scopes[3]))

    def test_concurrent_heads_and_revoke_during_probe(self):
        root, owner, app, spec, binding = self.setup_device()
        state = pairing.load(root/"state/pairing.json")
        auth = "Device " + state["token"]
        requests = []
        for _ in range(2):
            self.append(root, self.mark)
            (item, text), = relay.fragments(state, state["bindings"][0], self.inputs[root]["rows"][-1],
                                            int(time.time())+60)
            requests.append(dict(item, text=text))
        self.mock.accepted.clear()
        self.mock.release.clear()
        self.mock.probe_modes[spec["chat_id"]] = "slow"
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.call, "POST", "/device/relay", auth, 403, **requests[0])
            try:
                self.assertTrue(self.mock.accepted.wait(4))
                self.call("POST", "/device/relay", auth, 409, **requests[1])
                self.call("DELETE", "/bindings/"+binding, owner)
                self.assertFalse(first.done())
            finally:
                self.mock.release.set()
            first.result()
        self.call("POST", "/device/relay", auth, 403, **requests[0])
        self.assertFalse(self.messages(app))
