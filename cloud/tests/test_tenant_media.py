"""Slice E. Only synthetic originals, a private cluster and loopback HTTPS/IM."""
import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import unittest
from unittest.mock import patch
import zlib

from client.pairing import load, reference
from cloud import tenant_media, tenant_relay
from cloud.store import StoreError
from cloud.tests.test_tenant_relay import READER, RelayFixture
from w2f_protocol.relay import HEADER, PROTOCOL, encode
from w2f_protocol.relay_media import META, LIMIT, mac

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
MEDIA = "/device/relay/media"
SYNTHETIC = READER.replace("else:\n    assert sys.argv", """
elif sys.argv[1] == 'media':
    assert arg('--talker') == source['groups'][0]
    row = source['rows'][int(arg('--local-id'))-1]
    assert row['server_id'] == arg('--server-id')
    data = dict(resources=row.get('available', []))
else:
    assert sys.argv""")


class MediaFixture(RelayFixture):
    def wait_media_due(self, root):
        # A new CLI process honours the persisted backoff, including after
        # a lost ACK. Exercise the actual deadlines without editing the queue.
        jobs = self.local(root, "SELECT attempted,resume,tries FROM relay_media WHERE ready=1")
        self.assertTrue(jobs)
        for attempted, resume, tries in jobs:
            self.assertGreaterEqual(tries, 1)
            self.assertGreaterEqual(resume, attempted + (1, 2, 5, 15, 60)[min(tries, 5)-1])
        delay = max(row[1] for row in jobs) - time.time()
        self.assertLessEqual(delay, 6)  # these scenarios need at most three retries
        if delay > 0:
            time.sleep(delay)

    def device(self):
        result = self.setup_device()
        reader = result[0]/"reader"
        reader.write_text(reader.read_text().replace(READER, SYNTHETIC))
        return result

    def attach(self, root, index, data, thumb=False):
        path = root/(self.mark + "-" + str(index) + ".private")
        path.write_bytes(data)
        self.inputs[root]["rows"][index]["available"] = [
            dict(local_paths=[str(path)], thumbnail_only=thumb)]
        (root/"input").write_text(json.dumps(self.inputs[root]))
        return path

    def add(self, root, kind):
        self.append(root, self.mark, kind_name=kind, filename=self.mark, local_type=3 if kind == "image" else 49)

    def uploads(self, app):
        return [r for r in self.mock.requests if r.get("app_id") == app and
                r["path"].endswith(("/images", "/files"))]

    def identity(self, device, n, parent, data=PNG):
        root, _, _, _, binding = device
        state = load(root/"state/pairing.json")
        event = reference(state, binding+"/local", str(n+2))
        row, = self.query("""SELECT event,expires,media_kind,media_slot FROM access_relay_media
            WHERE binding_id=%s AND event=%s""", binding, event)
        item = dict(row, account_ref=state["account_ref"], binding_id=binding,
                    source_ref=state["sources"][0], parent_message_id=parent)
        digest = mac(state["token"], item)
        digest.update(data)
        return "Device " + state["token"], dict(item, digest=digest.hexdigest())

    def binary(self, auth, item, data=PNG, status=200):
        response = self.http.post(MEDIA, headers={"Authorization":auth, META:encode(item).decode(),
                                  "Content-Type":"application/octet-stream"}, content=data)
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.headers[HEADER], PROTOCOL)
        self.assertNotIn(self.mark, response.text)
        self.assertNotIn("parent_message_id", response.text)
        return response.json()


class Media(MediaFixture):
    def test_identical_originals_private_by_tenant_and_event(self):
        devices = self.device(), self.device()
        payload = b"%PDF-" + self.mark.encode()
        chunk = b"tEXtComment\0" + self.mark.encode()
        image = (PNG[:-12] + (len(chunk)-4).to_bytes(4, "big") + chunk
                 + zlib.crc32(chunk).to_bytes(4, "big") + PNG[-12:])
        for root, owner, app, spec, binding in devices:
            files = []
            for i, kind in enumerate(("image", "file", "image"), 1):
                self.add(root, kind)
                original = bytes(v ^ 0x56 for v in image) if i == 1 else image
                files.append(self.attach(root, i, original if kind == "image" else payload))
            stats = self.cli(root)
            self.assertEqual(len(self.uploads(app)), 3)
            self.assertEqual(stats["media_delivered"], 3)
            self.assertEqual(self.local(root, "SELECT * FROM relay_media"), [])
            rows = self.messages(app)
            self.assertEqual([r["msg_type"] for r in rows], ["text"]*3 + ["image", "file", "image"])
            for i, row in enumerate(rows[3:]):
                self.assertEqual(row["parent_message_id"], rows[i]["message_id"])
                self.assertEqual(row["receive_id"], spec["chat_id"])
                upload = (self.mock.uploaded_images[row["image_key"]] if row["image_key"]
                          else self.mock.uploaded_files[row["file_key"]])
                self.assertEqual(upload["app_id"], app)
                self.assertTrue(upload["data"] == (payload if i == 1 else image))
                self.assertNotIn(self.mark, upload["filename"])
            self.assertNotEqual(rows[3]["image_key"], rows[5]["image_key"])
            for path in files:
                path.unlink()
            self.assertEqual(self.cli(root)["media_pending"], 0)
            self.assertEqual(len(self.uploads(app)), 3)
        self.scan([], devices)

    def test_missing_thumb_file_late_original_and_text_progress(self):
        root, _, app, _, binding = self.device()
        self.add(root, "image")
        for i in range(4):
            self.append(root, str(i))
        self.add(root, "file")
        self.add(root, "image")
        self.attach(root, 7, PNG, True)
        stats = self.cli(root)
        self.assertEqual([r["text"] for r in self.messages(app)], ["[图片]", "0", "1", "2", "3", "[文件]", "[图片]"])
        self.assertEqual(stats["media_pending"], 3)
        self.assertEqual(stats["thumbnail_only"], 1)
        self.assertFalse(self.uploads(app))
        due = self.local(root, "SELECT expires FROM relay_media")
        self.assertTrue(all(1780 < expires-time.time() <= 1800 for expires, in due))
        self.attach(root, 6, b"later file")
        self.attach(root, 1, PNG)
        self.wait_media_due(root)
        self.assertEqual(self.cli(root)["media_pending"], 1)
        rows = self.messages(app)
        self.assertEqual([r["parent_message_id"] for r in rows[7:]], [rows[i]["message_id"] for i in (0, 5)])
        self.attach(root, 7, PNG)
        self.wait_media_due(root)
        self.assertEqual(self.cli(root)["media_pending"], 0)
        self.assertEqual(self.messages(app)[-1]["parent_message_id"], rows[6]["message_id"])

    def test_corruption_oversize_unsupported_expiry(self):
        root, owner, app, _, binding = self.device()
        for i, kind in enumerate(("file", "image", "file", "video", "image"), 1):
            self.add(root, kind)
            if i < 4:
                path = self.attach(root, i, b"bad" if i == 2 else b"")
                if i == 3:
                    with path.open("wb") as f:
                        f.truncate(30*1024**2 + 1)
        self.append(root, "after")
        stats = self.cli(root)
        self.assertEqual(len(self.messages(app)), 6)
        self.assertEqual(self.messages(app)[-1]["text"], "after")
        self.assertEqual((stats["media_corrupt"], stats["media_oversize"], stats["media_pending"]), (2, 1, 1))
        self.assertEqual([m["text"] for m in self.messages(app)[:3]], ["[文件]", "[图片]", "[文件]"])
        with self.store.authenticated(owner.split()[1]) as tenant:
            summary, = tenant_media.summary(tenant)
            self.assertEqual(summary["error_codes"], ["media_corrupt", "media_oversize"])
            self.assertEqual(summary["failed"], 3)
        self.assertFalse(self.uploads(app))
        self.local(root, "UPDATE relay_media SET expires=0")
        self.assertEqual(self.cli(root, "relay", "--cleanup-only")["media_pending"], 0)
        self.assertEqual(self.local(root, "SELECT * FROM relay_media"), [])

    def test_parent_ownership_and_fallback(self):
        a, b = self.device(), self.device()
        root, owner, app, spec, binding = a
        self.append(b[0], "other")
        self.cli(b[0])
        for _ in range(4):
            self.add(root, "image")
        self.cli(root)
        rows = self.messages(app)
        first = rows[0]["message_id"]
        for i, parent in enumerate([first, None, first, self.messages(b[2])[0]["message_id"]]):
            auth, item = self.identity(a, i, parent)
            self.assertEqual(self.binary(auth, item)["state"], "delivered")
        self.assertEqual(len(self.uploads(app)), 4)
        self.assertEqual([r["parent_message_id"] for r in self.messages(app)[4:]], [first, "", "", ""])
        self.assertTrue(all(r["receive_id"] == spec["chat_id"] for r in self.messages(app)))
        self.assertEqual(len(self.messages(b[2])), 1)

    def test_old_binding_receipt_cannot_redirect_new_original(self):
        device = self.device()
        root, owner, app, spec, binding = device
        self.add(root, "image")
        self.cli(root)
        parent = self.messages(app)[0]["message_id"]
        auth, stale = self.identity(device, 0, parent)
        self.call("DELETE", "/bindings/"+binding, owner)
        spec["chat_id"] = "oc_second"
        self.mock.chats[app]["oc_second"] = dict(chat_id="oc_second", name="second")
        new = self.call("POST", "/bindings", owner, **spec)["id"]
        self.assertEqual(self.cli(root)["initialized"], 1)
        self.assertFalse(self.local(root, "SELECT 1 FROM relay_media"))
        self.add(root, "image")
        self.cli(root)
        self.binary(auth, stale, status=403)
        new_device = (*device[:4], new)
        auth, item = self.identity(new_device, 1, parent)
        self.assertEqual(self.binary(auth, item)["state"], "delivered")
        last = self.messages(app)[-1]
        self.assertEqual((last["receive_id"], last["parent_message_id"]), ("oc_second", ""))

    def test_bad_digest_metadata_cross_owner_concurrent_replay_and_revoke(self):
        a, b = self.device(), self.device()
        root, owner, app, spec, binding = a
        self.add(root, "image")
        self.cli(root)
        auth, item = self.identity(a, 0, self.messages(app)[0]["message_id"])
        self.query("""UPDATE access_relay SET state='unknown',message_id=NULL
            WHERE binding_id=%s""", binding)
        self.binary(auth, item, status=409)
        self.query("""UPDATE access_relay SET state='delivered',message_id=%s
            WHERE binding_id=%s""", item["parent_message_id"], binding)
        other = load(b[0]/"state/pairing.json")
        wrong = dict(item, account_ref=other["account_ref"], source_ref=other["sources"][0])
        outsider = "Device " + other["token"]
        self.binary(outsider, wrong, status=403)
        wrong.pop("parent_message_id")
        self.call("POST", MEDIA+"/status", outsider, 403, **wrong)
        self.binary(auth, dict(item, event="9"*64), status=403)
        self.binary(auth, dict(item, digest="9"*64), status=422)
        for extra in [dict(filename="../bad\r\n\x00"), dict(path="../path"), dict(sha256="0"*64),
                      dict(receive_id="oc_other"), dict(parent_message_id="other")]:
            self.binary(auth, item | extra, status=422)
        self.assertFalse(self.uploads(app))
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.binary(auth, item)["state"], range(4)))
        self.assertEqual(results.count("delivered"), 1)
        self.assertEqual(self.binary(auth, item)["state"], "already_delivered")
        self.assertEqual(len(self.uploads(app)), 1)
        self.assertEqual(len(self.messages(app)), 2)
        self.call("DELETE", "/devices/"+spec["device_id"], owner)
        self.binary(auth, item, status=403)
        self.assertFalse(self.uploads(b[2]))

    def test_streaming_rejects_oversize_without_length_and_empty(self):
        device = self.device()
        root, _, app, _, _ = device
        for kind in ("image", "file"):
            self.add(root, kind)
        self.cli(root)
        for i, kind in enumerate(("image", "file")):
            auth, item = self.identity(device, i, None)
            self.assertEqual(self.binary(auth, item, b"", 422)["error_code"], "media_corrupt")
            def chunks():
                for _ in range(LIMIT[kind] // 65536):
                    yield b"a"*65536
                yield b"x"
            self.assertEqual(self.binary(auth, item, chunks(), 413),
                             dict(state="terminal_rejected", error_code="media_oversize"))
        self.assertFalse(self.uploads(app))

    def test_upload_slow_purge_race_other_tenant_unaffected(self):
        a, b = self.device(), self.device()
        root, owner, app, _, binding = a
        self.add(root, "file")
        self.cli(root)
        self.append(b[0], "ready")
        self.add(b[0], "image")
        self.attach(b[0], 2, PNG)
        data = b"x"*1024**2 + self.mark.encode()
        auth, item = self.identity(a, 0, self.messages(app)[0]["message_id"], data)
        self.mock.fail_once_modes[app+":/open-apis/im/v1/files"] = "hold_upload"
        self.mock.accepted.clear()
        self.mock.release.clear()
        def purge():
            with self.store.authenticated(owner.split()[1]) as tenant:
                count = tenant_media.purge(tenant)
                tenant.db.execute("DELETE FROM access_relay WHERE tenant_id=%s", (tenant.id,))
                tenant.db.execute("DELETE FROM access_bindings WHERE tenant_id=%s", (tenant.id,))
                tenant.db.execute("DELETE FROM access_devices WHERE tenant_id=%s", (tenant.id,))
                return count
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(self.http.post, MEDIA, headers={"Authorization":auth, META:encode(item).decode(),
                                "Content-Type":"application/octet-stream"}, content=data)
            try:
                self.assertTrue(self.mock.accepted.wait(5))
                clear = pool.submit(purge)
                self.assertEqual(self.cli(b[0])["media_delivered"], 1)
                self.assertFalse(clear.done())
                self.assertEqual(len(self.messages(b[2])), 3)
            finally:
                self.mock.release.set()
            self.assertEqual(clear.result(), 1)
            self.assertIn(pending.result().status_code, (401,403,503))
        self.binary(auth, item, data, 401)
        self.assertEqual(len(self.messages(app)), 1)
        self.assertFalse(self.query("SELECT 1 FROM access_relay_media WHERE binding_id=%s", binding))
        with self.store.authenticated(b[1].split()[1]) as tenant:
            row, = tenant_media.summary(tenant)
            self.assertEqual((str(row["binding_id"]), row["delivered"]), (b[4], 1))
        self.append(b[0], "still enabled")
        self.cli(b[0])
        self.assertEqual(self.messages(b[2])[-1]["text"], "still enabled")

    def test_upload_rate_retry_restart_and_send_rate_reuses_resource(self):
        a, b = self.device(), self.device()
        root, _, app, spec, binding = a
        self.add(root, "image")
        original = self.attach(root, 1, PNG)
        self.mock.fail_once_modes[app+":/open-apis/im/v1/images"] = "media_rate"
        self.mock.retry_after = "3"
        self.addCleanup(setattr, self.mock, "retry_after", "1")
        self.assertEqual(self.cli(root)["media_retry"], 1)
        original.unlink()
        self.scan([], [a, b])
        self.attach(root, 1, PNG)
        self.cli(root)
        self.assertEqual(len(self.uploads(app)), 1)
        self.append(b[0], "ok")
        self.add(b[0], "image")
        self.attach(b[0], 2, PNG)
        self.assertEqual(self.cli(b[0])["media_delivered"], 1)
        self.mock.fail_once_modes[spec["chat_id"]] = "rate"
        time.sleep(3.1)
        self.assertEqual(self.cli(root)["media_retry"], 1)
        self.assertEqual(len(self.uploads(app)), 2)
        time.sleep(3.1)
        self.assertEqual(self.cli(root)["media_delivered"], 1)
        self.assertEqual(len(self.uploads(app)), 2)
        self.assertEqual(len(self.messages(app)), 2)
        self.assertEqual(self.query("SELECT resource_cipher FROM access_relay_media WHERE binding_id=%s", binding),
                         [dict(resource_cipher=None)])

    def test_cloud_killed_after_media_receipt_restart_never_replays(self):
        launch = self.cloud_launcher(self.mark)
        first = launch()
        device = self.device()
        root, _, app, spec, binding = device
        self.add(root, "file")
        self.cli(root)
        path = self.attach(root, 1, self.mark.encode())
        self.wait_media_due(root)
        self.mock.accepted.clear()
        self.mock.release.clear()
        self.mock.chat_modes[spec["chat_id"]] = "hold_reply"
        client = self.cli(root, background=True)
        try:
            self.assertTrue(self.mock.accepted.wait(10))
            first.kill()
            first.wait(10)
        finally:
            self.mock.release.set()
            self.logs.extend(client.communicate(timeout=20))
        path.unlink()
        launch()
        self.wait_media_due(root)
        self.assertEqual(self.cli(root)["media_unknown"], 1)
        self.append(root, "after")
        self.wait_media_due(root)
        self.assertEqual(self.cli(root)["media_unknown"], 1)
        self.assertEqual(len(self.uploads(app)), 1)
        self.assertEqual(len(self.messages(app)), 3)
        self.assertEqual(self.mock.count_requests("POST", "/open-apis/im/v1/messages/", app), 1)
        self.assertFalse(list(root.rglob("*.tmp")))
        self.scan([], [device])

    def test_unsupported_missing_then_ready_and_unknown_send_result(self):
        root, owner, app, spec, binding = self.device()
        self.add(root, "image")
        for kind in ("video", "voice", "merged_forward", "miniapp", "appmsg"):
            self.add(root, kind)
        self.append(root, "ok")
        self.add(root, "image")
        self.attach(root, 8, PNG)
        self.assertEqual(self.cli(root)["media_pending"], 1)
        rows = self.messages(app)
        self.assertEqual([r["text"] for r in rows[:-1]], ["[图片]"]+["[暂不支持的消息]"]*5+["ok","[图片]"])
        self.assertEqual(rows[-1]["parent_message_id"], rows[-2]["message_id"])
        self.assertNotIn(self.mark, str(rows))
        self.attach(root, 1, PNG)
        self.mock.chat_modes[spec["chat_id"]] = "server_error"
        self.wait_media_due(root)
        self.assertEqual(self.cli(root)["media_unknown"], 1)
        self.mock.chat_modes.pop(spec["chat_id"])
        self.wait_media_due(root)
        self.assertEqual(self.cli(root)["media_unknown"], 1)
        self.assertEqual(len(self.uploads(app)), 2)
        self.assertEqual(self.mock.count_requests("POST", "/open-apis/im/v1/messages/", app), 2)

    def test_retry_expires_and_cleanup_scans(self):
        device = self.device()
        root, owner, app, spec, binding = device
        self.add(root, "file")
        path = self.attach(root, 1, self.mark.encode())
        self.mock.fail_once_modes[app+":/open-apis/im/v1/files"] = "media_503"
        self.assertEqual(self.cli(root, "relay", "--media-ttl", "3")["media_retry"], 1)
        path.unlink()
        self.scan([], [device])
        time.sleep(3)
        self.assertEqual(self.cli(root)["media_pending"], 0)
        tenant_relay.cleanup(self.store)
        self.assertEqual(self.query("SELECT state FROM access_relay_media WHERE binding_id=%s", binding),
                         [dict(state="expired")])
        self.assertEqual(len(self.uploads(app)), 1)
        self.assertEqual(len(self.messages(app)), 1)
        self.query("UPDATE access_relay_media SET created_at=now()-interval '25 hours' WHERE binding_id=%s", binding)
        tenant_relay.cleanup(self.store)
        self.assertFalse(self.query("SELECT 1 FROM access_relay_media WHERE binding_id=%s", binding))


    def test_external_reply_timeout_and_restart_status_only(self):
        root, owner, app, spec, binding = self.device()
        self.add(root, "image")
        self.attach(root, 1, PNG)
        self.mock.accepted.clear()
        self.mock.release.clear()
        self.mock.chat_modes[spec["chat_id"]] = "hold_reply"
        try:
            self.assertEqual(self.cli(root)["media_unknown"], 1)
            self.assertTrue(self.mock.accepted.is_set())
        finally:
            self.mock.release.set()
        self.wait_media_due(root)
        self.assertEqual(self.cli(root)["media_unknown"], 1)
        self.assertEqual(len(self.uploads(app)), 1)
        self.assertEqual(len(self.messages(app)), 2)
        self.assertEqual(self.mock.count_requests("POST", "/open-apis/im/v1/messages/", app), 1)

    def test_client_loses_committed_ack_and_source_later_deleted(self):
        device = self.device()
        root, owner, app, spec, binding = device
        self.add(root, "file")
        path = self.attach(root, 1, self.mark.encode())
        done, release = threading.Event(), threading.Event()
        original = self.wire.app
        async def fault(scope, receive, send):
            async def intercept(message):
                if scope.get("path", "").endswith(MEDIA) and message["type"] == "http.response.start":
                    done.set()
                    await asyncio.to_thread(release.wait, 10)
                await send(message)
            await original(scope, receive, intercept)
        self.wire.app = fault
        client = self.cli(root, background=True)
        try:
            self.assertTrue(done.wait(8))
            client.kill()
        finally:
            release.set()
            self.wire.app = original
            self.logs.extend(client.communicate(timeout=10))
        path.unlink()
        self.wait_media_due(root)
        self.assertEqual(self.cli(root)["media_delivered"], 1)
        self.assertEqual(len(self.uploads(app)), 1)
        self.assertEqual(self.mock.count_requests("POST", "/open-apis/im/v1/messages/", app), 1)
        self.assertFalse(self.local(root, "SELECT * FROM relay_media"))
        self.scan([], [device])


class Stream(unittest.IsolatedAsyncioTestCase):
    async def test_exact_limit_declaration_mismatch_and_first_excess_chunk(self):
        for kind, size in LIMIT.items():
            token = "fixture"
            item = dict(media_kind=kind)
            digest = mac(token, item)
            if kind == "image":
                data = b"BM" + size.to_bytes(4, "little") + bytes(size-6)
            else:
                data = bytes(size)
            digest.update(data)
            item["digest"] = digest.hexdigest()

            class Request:
                headers = {}
                overflow = False
                async def stream(self):
                    for pos in range(0, size, 65536):
                        yield data[pos:pos+65536]
                    if self.overflow:
                        yield b"x"
                        raise AssertionError("read past the first excess byte")

            request = Request()
            self.assertIsNone(await tenant_media.consume(request, bytearray(), token, item))
            request.headers["content-length"] = str(size)
            self.assertIsNone(await tenant_media.consume(request, bytearray(), token, item))
            request.headers["content-length"] = str(size-1)
            with self.assertRaises(StoreError) as error:
                await tenant_media.consume(request, bytearray(), token, item)
            self.assertEqual(error.exception.status, 422)
            request.overflow = True
            result = await tenant_media.consume(request, bytearray(), token, item)
            self.assertEqual(result.status_code, 413)

    async def test_cancellation_releases_partial_buffer_and_admission(self):
        from cloud.tenant_api import Original
        from cloud.tenant_schedule import Scope, Admission
        admission = Admission()
        scope = Scope("tenant", "app", "chat", "binding")
        partial = []
        class Request:
            headers = {META: json.dumps(dict(account_ref="a"*64, source_ref="b"*64,
                binding_id="00000000-0000-4000-8000-000000000001", event="e"*64, expires=1,
                media_kind="file", media_slot="original", digest="0"*64, parent_message_id=None))}
        async def cancel(request, data, token, item):
            data.extend(b"fixture")
            partial.append(data)
            raise asyncio.CancelledError()
        with patch.object(tenant_media, "status", return_value=scope), patch.object(tenant_media, "consume", cancel):
            with self.assertRaises(asyncio.CancelledError):
                await tenant_media.process(None, admission, "fixture", Request(), Original)
        self.assertEqual(partial, [bytearray()])
        self.assertEqual(admission.active["service"], 0)
