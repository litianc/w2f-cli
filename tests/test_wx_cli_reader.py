"""Only isolated, synthetic subprocesses. No installed reader or account required."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
import psutil

from integrations import wx_cli_reader as reader
from tests.video_fixture import JPEG, MP4


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "integrations" / "wx_cli_reader.py"
GROUP = "example@chatroom"
SECRET = "SYNTHETIC_PRIVATE_VALUE"
FAKE = r'''
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
cmd = args[0]
root = Path(__file__).resolve().parent
fixture = json.loads((root / "fixture").read_text(encoding="utf-8"))
with (root / "calls").open("a", encoding="utf-8") as stream:
    print(json.dumps(args), file=stream)
assert os.environ["WX_KEY_BIN"] == os.devnull
assert os.environ["WECHAT_CLI_NO_KEYCHAIN_MIGRATE"] == "1"
assert os.environ["WECHAT_CLI_DISABLE_AUTO_REFRESH"] == "1"
assert args.count("--strict-read-only") == (0 if cmd == "media" else 1)
secret = "SYNTHETIC_PRIVATE_VALUE"
print(secret, file=sys.stderr)
if fixture.get("pairing"):
    assert cmd in ("status", "contacts")
    assert all(Path(os.environ[k]).resolve() == root for k in
               ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TMPDIR", "TEMP", "TMP"))
    print(root, "private-contact", "chat-body", file=sys.stderr)
    def guard(event, args):
        if event == "open":
            assert not args[2] & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC)
        assert event not in ("os.mkdir", "os.remove", "os.rename", "subprocess.Popen", "socket.connect")
    sys.addaudithook(guard)
    if cmd == "status" and "after" in fixture:
        calls = (root / "calls").read_text().splitlines()
        if len(calls) > 1 and json.loads(calls[-2])[0] == "contacts":
            fixture["status"] = fixture["after"]
if "sleep" in fixture:
    time.sleep(fixture["sleep"])
if "raw" in fixture:
    print(fixture["raw"])
    sys.exit(fixture.get("exit", 0))
if cmd == "tail":
    (root / "pid").write_text(str(os.getpid()))
    for line in fixture["tail"]:
        print(json.dumps(line), flush=True)
    if fixture.get("hang"):
        time.sleep(60)
    sys.exit(0)

def arg(name, default=None):
    return args[args.index("--" + name) + 1] if "--" + name in args else default

limit = int(arg("limit", 0))
offset = int(arg("offset", 0))
def page(key, rows, start=0):
    batch = rows[start:start+limit]
    more = start + limit < len(rows)
    query = dict(limit=limit, offset=offset, has_more=more, returned=len(batch))
    if more:
        query["next_offset"] = offset + len(batch)
    return {key:batch, "query":query}

if cmd in ("history", "timeline"):
    assert arg("include-media-paths") == "false" and arg("display-order") == "query"
    assert "--offset" not in args
    rows = fixture.get(cmd + "_rows", fixture["rows"])
    if cmd == "history":
        assert arg("order") == "desc" and arg("fields") == "full"
        rows = list(reversed(rows))
        token = arg("before-message-token")
    else:
        assert arg("order") == "asc"
        token = arg("after-message-token")
    start = 0 if not token or fixture.get("stuck") else [r["message_token"] for r in rows].index(token) + 1
    data = page("messages", rows, start)
    query = data["query"]
    if cmd == "history":
        query["chat"] = arg("talker")
    else:
        query.update(talker=arg("talker"), order="asc", display_order="query")
        data["freshness"] = {"message_source":"live_message_db"}
        views = []
        for row in data["messages"]:
            identity = {k:row[k] for k in ("talker","message_token","local_id","server_id_str")}
            views.append(dict(id=identity, kind=row["kind_name"], sender_wxid=row["sender_wxid"],
                              is_from_me=row["is_from_me"], create_time=row["create_time"],
                              voice=row.get("voice", {})))
        data["messages"] = views
        if views:
            query["cursor"] = {"next_after_message_token":views[-1]["id"]["message_token"]}
elif cmd in ("contacts", "members", "media"):
    data = page(cmd, fixture[cmd], offset)
    if cmd == "contacts" and "proof" in fixture:
        data.update(w2f_pairing_v1=fixture["proof"], total=len(fixture[cmd]))
    if cmd == "members":
        data.update(chatroom_id=arg("chatroom-id"), total=len(fixture[cmd]))
        data["query"]["chat"] = arg("chatroom-id")
    if cmd == "media":
        data["query"]["chat"] = arg("talker")
elif cmd == "resolve-chat":
    data = {"candidates":fixture[cmd], "query":args[1]}
else:
    data = fixture[cmd]
if cmd == fixture.get("mutate") and offset == fixture.get("offset", 0):
    data.update(fixture.get("patch", {}))
    if "query_patch" in fixture:
        data["query"].update(fixture["query_patch"])
    for key in fixture.get("remove", []):
        del data[key]
print(json.dumps(dict(ok=True, command="keychain status" if cmd=="keychain" else cmd, data=data)))
'''


def message(local, created=None, base=1, subtype=0, kind="text", text="合成消息", **extra):
    return dict(local_id=local, create_time=created or local, message_token=f"token-{local}",
                server_id_str=str(2**60 + local), server_id=2**60 + local, talker=GROUP,
                base_kind=base, subtype=subtype, kind_name=kind, message_content=text,
                sender_wxid="synthetic", sender_display_name="昵称", is_from_me=False, **extra)


def pairing_fixture(extra=0):
    # Synthetic extension. Stock 2.0.11's readiness alone is a negative case.
    rows = [dict(username=name, type=kind, chat_type=chat_type, remark=SECRET + "@chatroom",
                 display_name="chat-body", alias=SECRET)
            for name, kind, chat_type in [
                (GROUP, "group", "group"), ("private-contact", "friend", "private"),
                ("service@chatroom", "official_account", "official_account"),
                ("system@chatroom", "other", "bot"), ("fold@chatroom", "group", "folded"),
                ("private@chatroom", "friend", "private")]]
    rows.extend(dict(username=f"user-{n}", type="friend", chat_type="private") for n in range(extra))
    rows.extend([dict(rows[0]), dict(rows[0], username="alpha@chatroom")])
    for index, row in enumerate(rows):
        row["row_id"] = str(index)
    proof = dict(logged_in_accounts=["synthetic-account"], snapshot_id="fixture", complete=True, total=len(rows))
    status = dict(status=dict(readiness="ready", live_read_ok=True, account=SECRET), w2f_pairing_v1=proof)
    return dict(pairing=True, contacts=rows, status=status, proof=proof)


def isolated_env(root, fake):
    # Preserve the CI bootstrap guard and the Windows command interpreter.
    env = {k: v for k, v in os.environ.items() if k.upper() in
           {"SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "SYSTEMDRIVE"}
           or k.startswith("W2F_QA_") or (k == "PYTHONPATH" and "W2F_QA_ROOT" in os.environ)}
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
                "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "PATH"):
        env[key] = str(root)
    return dict(env, WX_CLI_BIN=str(fake), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")


class ExternalReader(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wx reader ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.fake = self.root / "fake wechat-cli.py"
        self.fake.write_text(FAKE, encoding="utf-8")
        self.env = isolated_env(self.root, self.fake)
        self.cmd = [sys.executable, str(SCRIPT)]

    def invoke(self, fixture, *args, error=None, stream=False):
        (self.root / "fixture").write_text(json.dumps(fixture), encoding="utf-8")
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.root.rglob("*")
                    if p != self.root / "calls"}
        if fixture.get("pairing"):
            before = snapshot()
        proc = subprocess.run([*self.cmd, *map(str, args)], env=self.env, cwd=self.root,
                              capture_output=True, timeout=20)
        if fixture.get("pairing"):
            self.assertEqual(before, snapshot())
            for private in (b"private-contact", b"chat-body", str(self.root).encode()):
                self.assertNotIn(private, proc.stdout)
        self.assertEqual(proc.stderr, b"")
        self.assertNotIn(SECRET.encode(), proc.stdout)
        self.assertNotIn(str(self.root).encode(), proc.stdout if error else b"")
        self.assertEqual(proc.returncode, 1 if error else 0, proc.stdout[:300])
        values = [json.loads(line) for line in proc.stdout.decode().splitlines()]
        if not stream:
            self.assertEqual(len(values), 1)
        result = values[-1]
        if error:
            self.assertIs(result["ok"], False)
            self.assertEqual(set(result), {"ok", "error"})
            self.assertEqual(set(result["error"]), {"code", "message"})
            self.assertEqual(result["error"]["code"], error)
            self.assertTrue(result["error"]["message"])
            return values[:-1]
        self.assertIs(result["ok"], True)
        return result["data"]

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls").read_text().splitlines()]

    def sync(self, rows, *args, error=None, **fixture):
        return self.invoke(dict(rows=rows, **fixture), "sync-page", "--talker", GROUP,
                           *args, error=error)

    def test_ordered_pages_keep_base_and_upper_even_with_late_append(self):
        rows = [message(10, 20), message(12, 20), message(1, 1), message(11, 10)]
        args = ["--after-local-id", 1, "--limit", 1]
        for index, local in enumerate([11, 10, 12]):
            page = self.sync(rows, *args)
            self.assertEqual(page["contract"], "ordered_sync_v1")
            self.assertEqual(page["through_local_id"], 12)
            self.assertEqual([row["local_id"] for row in page["messages"]], [local])
            self.assertIs(page["has_more"], index < 2)
            if index == 2:
                self.assertIsNone(page["next"])
                break
            end = page["messages"][0]
            self.assertEqual(page["next"], dict(time=end["create_time"], local_id=local))
            args[4:] = ["--through-local-id", 12, "--page-after-time", end["create_time"],
                        "--page-after-local-id", local]
            rows.append(message(13 + index, 15))
        self.assertEqual(self.sync(rows, "--after-local-id", 14)["messages"], [])
        self.assertEqual(self.sync([])["through_local_id"], 0)

    def test_gap_reset_or_invalid_continuation(self):
        for rows in ([], [message(2)], [message(4)]):
            self.sync(rows, "--after-local-id", 3, error="source_gap")
        self.sync([message(1)], "--through-local-id", 2, error="source_gap")
        self.sync([message(1)], "--through-local-id", 1, "--page-after-time", 2,
                  "--page-after-local-id", 1, error="source_gap")
        self.sync([], "--page-after-local-id", 1, error="invalid_argument")
        self.sync([], "--limit", 0, error="invalid_argument")

    def test_independent_token_paging_detects_stalls_partial_and_changes(self):
        rows = [message(i) for i in range(1, reader.PAGE + 3)]
        page = self.sync(rows, "--after-local-id", reader.PAGE)
        self.assertEqual(len(page["messages"]), 2)
        self.assertIn("--before-message-token", self.calls()[1])
        self.assertIn("--after-message-token", self.calls()[3])
        self.sync(rows, stuck=True, error="source_collision")
        self.sync(rows, mutate="timeline", query_patch={"cursor": {}}, error="incomplete")
        self.sync(rows, mutate="history", query_patch={"next_offset": 0}, error="incomplete")
        self.sync(rows, mutate="history", query_patch={"has_more": False, "next_offset": None},
                  error="snapshot_unstable")
        self.sync(rows[:1], timeline_rows=rows[:2], error="snapshot_unstable")
        self.sync(rows[:2], timeline_rows=rows[:1], error="snapshot_unstable")

    def test_no_false_empty_or_conflicting_sources(self):
        for patch in ({"returned": 1}, {"has_more": True}, {"total": 2},
                      {"has_more_unknown": True}, {"has_more": 0}):
            self.sync([], mutate="history", query_patch=patch, error="incomplete")
        for patch in ({"warnings": ["message_shard_coverage_partial"]}, {"truncated": True},
                      {"freshness": {"complete": False}}):
            self.sync([], mutate="timeline", patch=patch, error="incomplete")
        for change in ({"talker": "other"}, {"local_id": True}, {"create_time": 0},
                       {"message_token": ""}, {"server_id_str": "1"}):
            self.sync([{**message(1), **change}], error="invalid_response")
        for other in (message(1), {**message(1), "message_token": "other"}):
            self.sync([message(1), other], error="source_collision")

    def test_xml_preservation_and_message_contract(self):
        quote = "<appmsg><type>57</type><refermsg>原文</refermsg></appmsg>"
        file = "<appmsg><type>6</type><title>文件</title></appmsg>"
        forward = ("<appmsg><recorditem><datalist><dataitem datatype='1'><datadesc>转发"
                   "</datadesc></dataitem></datalist></recorditem></appmsg>")
        article = "<appmsg><type>5</type><url>https://example.org/?a=1&amp;b=2</url></appmsg>"
        rows = [
            message(1, 1, 49, 57, "quote", quote),
            message(2, 2, 49, 6, "file", file),
            message(3, 3, 49, 19, "forward_chat", forward),
            message(4, 4, 49, 5, "link", article),
            message(5, 5, 34, 0, "voice", "", voice={"transcript": {"status": "ok", "text": "转写"}}),
            message(6, text="synthetic:\n<sysmsg/>", sender_group_nickname="群昵称"),
            message(7, 7, 3, 0, "image"), message(8, 8, 10000, 0, "system", "<sysmsg/>"),
            message(9, 9, 49, 74, "app", file),
        ]
        rows[5]["is_from_me"] = True
        result = self.sync(rows)["messages"]
        self.assertEqual([r["kind_name"] for r in result],
                         ["text", "file", "forward_chat", "text", "voice", "text", "image", "text", "file"])
        self.assertEqual([r["text"] for r in result[:4]], [quote, file, forward, article])
        self.assertEqual(result[2]["forward_items"][0]["body"], "转发")
        self.assertEqual(result[3]["article"]["url"], "https://example.org/?a=1&b=2")
        self.assertEqual(result[4]["voice_transcript"], "转写")
        self.assertEqual(result[5]["sender_wxid"], "synthetic")
        self.assertEqual(result[5]["sender"], "群昵称")
        self.assertEqual(result[5]["server_id"], str(2**60 + 6))
        self.assertIs(result[5]["from_me"], True)
        self.assertEqual(result[5]["text"], "<sysmsg/>")
        self.assertEqual((result[5]["local_type"], result[7]["local_type"]), (1, 10000))
        self.sync([message(1, 1, 49, 57, "quote", "摘要")], error="incomplete")

    def test_contacts_and_group_name_require_live_nickname(self):
        group = dict(username=GROUP, display_name="个人备注", remark="个人备注", type="group", nick_name="群名")
        friend = dict(username="example", nick_name="好友", type="friend", alias="别名")
        fixture = {"contacts": [friend, dict(username="official", type="official_account"), group],
                   "resolve-chat": [dict(username=GROUP, display_name="个人备注")]}
        args = ["resolve-chat", "测试 ; echo abc", "--type-filter", "group", "--limit", 10]
        candidate, = self.invoke(fixture, *args)["candidates"]
        self.assertEqual((candidate["name"], candidate["username"]), ("群名", GROUP))
        self.assertEqual(self.calls()[0][1], args[1])
        self.assertEqual(self.calls()[1][self.calls()[1].index("--keyword") + 1], args[1])
        person, = self.invoke(fixture, "contacts", "--friends-only")["contacts"]
        self.assertEqual((person["alias"], person["display_name"]), ("别名", "好友"))
        chat, = self.invoke(fixture, "contacts", "--groups-only")["contacts"]
        self.assertEqual((chat["username"], chat["display_name"]), (GROUP, "群名"))
        del group["nick_name"]
        self.invoke(fixture, *args, error="name_unavailable")
        self.invoke(fixture, "resolve-chat", "--", "--help", error="invalid_argument")

    def test_pairing_projects_only_stable_sorted_identities_across_processes(self):
        expected = dict(account="synthetic-account", groups=["alpha@chatroom", GROUP])
        calls = []
        for extra in (0, reader.PAGE, reader.PAGE):
            self.assertEqual(self.invoke(pairing_fixture(extra), "pairing-context"), expected)
            calls.append(["status", "--strict-read-only"])
            for offset in range(0, extra + 1, reader.PAGE):
                calls.append(["contacts", "--limit", str(reader.PAGE), "--offset", str(offset),
                              "--strict-read-only"])
            calls.append(["status", "--strict-read-only"])
        self.assertEqual(self.calls(), calls)

    def test_pairing_rejects_readiness_without_current_unique_account(self):
        fixture = pairing_fixture()
        del fixture["status"]["w2f_pairing_v1"]
        self.invoke(fixture, "pairing-context", error="pairing_unverified")
        for accounts in (None, [], [None], [""], [" "], [" a"], ["a "], ["a", "b"], ["a", "a"],
                         ["a@chatroom"], ["display name"], [str(self.root)], ["a\\b"], [True]):
            fixture = pairing_fixture()
            fixture["proof"]["logged_in_accounts"] = accounts
            self.invoke(fixture, "pairing-context", error="pairing_unverified")
        for field in ("logged_in_accounts", "snapshot_id", "complete", "total"):
            fixture = pairing_fixture()
            del fixture["proof"][field]
            self.invoke(fixture, "pairing-context", error="pairing_unverified")
        for patch in ({"live_read_ok": False}, {"blocked_by": [SECRET]}, {"readiness": "unavailable"}):
            fixture = pairing_fixture()
            fixture["status"]["status"].update(patch)
            self.invoke(fixture, "pairing-context", error="not_ready")
        self.assertTrue(all(c == ["status", "--strict-read-only"] for c in self.calls()))

    def test_pairing_rechecks_identity_and_snapshot_on_every_page_and_at_end(self):
        fixture = pairing_fixture(reader.PAGE)
        for patch in (dict(logged_in_accounts=[]), dict(logged_in_accounts=["different"]),
                      dict(snapshot_id="changed"), dict(total=0), dict(complete=False)):
            proof = dict(fixture["proof"], **patch)
            self.invoke(dict(fixture, after=dict(fixture["status"], w2f_pairing_v1=proof)),
                        "pairing-context", error="pairing_unverified")
            for offset in (0, reader.PAGE):
                self.invoke(dict(fixture, mutate="contacts", offset=offset, patch=dict(w2f_pairing_v1=proof)),
                            "pairing-context", error="pairing_unverified")

    def test_pairing_only_accepts_proven_empty_snapshot(self):
        fixture = pairing_fixture()
        fixture["contacts"] = []
        self.invoke(fixture, "pairing-context", error="incomplete")
        fixture["proof"]["total"] = 0
        self.assertEqual(self.invoke(fixture, "pairing-context"), dict(account="synthetic-account", groups=[]))
        self.invoke(dict(fixture, mutate="contacts", remove=["total"]), "pairing-context", error="incomplete")
        fixture["proof"]["total"] = False
        self.invoke(fixture, "pairing-context", error="pairing_unverified")

    def test_pairing_rejects_truncation_replay_and_inconsistent_raw_counts(self):
        fixture = dict(pairing_fixture(reader.PAGE), mutate="contacts")
        for offset in (0, reader.PAGE):
            for mutation in (dict(remove=["total"]), dict(patch=dict(total=True)), dict(patch=dict(total=2)),
                             dict(patch=dict(truncated=True)), dict(patch=dict(freshness={"complete": False})),
                             dict(patch=dict(next_offset=123)), dict(query_patch=dict(next_cursor="stale")),
                             dict(query_patch=dict(total=999)), dict(query_patch=dict(has_more=1)),
                             dict(query_patch=dict(offset=1)), dict(query_patch=dict(returned=1)),
                             dict(query_patch=dict(limit=1)), dict(query_patch=dict(next_offset=0)),
                             dict(query_patch=dict(keyword=SECRET)), dict(query_patch=dict(warnings=[SECRET]))):
                with self.subTest(offset=offset, mutation=mutation):
                    self.invoke(dict(fixture, offset=offset, **mutation), "pairing-context", error="incomplete")
        for patch in (dict(has_more=False, next_offset=None), dict(next_offset=reader.PAGE+1)):
            self.invoke(dict(fixture, query_patch=patch), "pairing-context", error="incomplete")
        for cut in (1, 8):
            rows = fixture["contacts"][:reader.PAGE] + fixture["contacts"][:cut] + fixture["contacts"][reader.PAGE+cut:]
            self.invoke(dict(fixture, contacts=rows), "pairing-context", error="incomplete")
        full = pairing_fixture(2*reader.PAGE - 8)
        full["contacts"][reader.PAGE:] = full["contacts"][:reader.PAGE]
        self.invoke(full, "pairing-context", error="incomplete")
        for query in ({"offset": 0, "limit": reader.PAGE, "returned": 8},
                      {"offset": 0, "limit": reader.PAGE, "returned": 8, "has_more": True, "next_offset": 8}):
            self.invoke(dict(pairing_fixture(), mutate="contacts", patch=dict(query=query)),
                        "pairing-context", error="incomplete")

    def test_pairing_rejects_malformed_groups_and_partial_rows(self):
        fixture = pairing_fixture()
        for value in ("@chatroom", " a@chatroom", "a@chatroom ", "x@y@chatroom", "a\n@chatroom",
                      "bad/id@chatroom", "a"*129+"@chatroom", None, 1, "a@chatroom\n", "friend"):
            fixture["contacts"][0]["username"] = value
            self.invoke(fixture, "pairing-context", error="invalid_response")
        for patch in ({"partial": True}, {"row_id": ""}, {"row_id": "1"}, {"error": SECRET}):
            fixture = pairing_fixture()
            fixture["contacts"][0].update(patch)
            self.invoke(fixture, "pairing-context", error="incomplete")
        for field in ("chat_type", "username", "type", "row_id"):
            fixture = pairing_fixture()
            del fixture["contacts"][0][field]
            self.invoke(fixture, "pairing-context", error="incomplete" if field == "row_id" else "invalid_response")

    def test_pairing_sanitizes_bad_json_and_upstream_failure_without_retry(self):
        for raw, rc, code in [(SECRET, 1, "upstream_error"), ('{"ok":true,"ok":true}', 0, "invalid_response"),
                              ('{"ok":false}', 0, "upstream_error"), ("{", 0, "invalid_response")]:
            self.invoke(dict(pairing_fixture(), raw=raw, exit=rc), "pairing-context", error=code)
        self.assertEqual(self.calls(), [["status", "--strict-read-only"]] * 4)
        self.invoke(dict(pairing_fixture(reader.PAGE), mutate="contacts", offset=reader.PAGE,
                         patch={"ok": False, "error": SECRET}), "pairing-context", error="upstream_error")
        self.assertEqual([c[0] for c in self.calls()[4:]], ["status", "contacts", "contacts"])
        self.assertTrue(all(c[-1] == "--strict-read-only" for c in self.calls()))
        self.cmd = [sys.executable, "-c",
                    f"import sys;sys.path.insert(0,{str(ROOT)!r});from integrations import wx_cli_reader as w;"
                    "w.TIMEOUT=0.3;sys.exit(w.main())"]
        self.invoke(dict(pairing_fixture(), sleep=10), "pairing-context", error="timeout")
        self.env["WX_CLI_BIN"] = str(self.root / "missing")
        self.invoke(pairing_fixture(), "pairing-context", error="unavailable")

    def test_members_complete_unique_same_chat_only(self):
        people = [dict(username=f"person-{i}") for i in range(reader.PAGE + 1)]
        fixture = {"members": people}
        data = self.invoke(fixture, "members", GROUP, "--limit", 10000, "--offset", 0)
        self.assertEqual((data["chatroom_id"], data["total"]), (GROUP, len(people)))
        self.assertEqual([m["username"] for m in data["members"]], [m["username"] for m in people])
        self.assertIn(str(reader.PAGE), self.calls()[1])
        args = ["members", "--chatroom-id", GROUP]
        for patch in ({"chatroom_id": "other@chatroom"}, {"total": True}, {"total": len(people)+1}):
            self.invoke(dict(fixture, mutate="members", patch=patch, offset=reader.PAGE),
                        *args, error="members_incomplete" if "chatroom_id" in patch else "incomplete")
        for remove in (["chatroom_id"], ["total"], ["chatroom_id", "total"]):
            self.invoke(dict(fixture, mutate="members", remove=remove), *args, error="members_incomplete")
        for bad in ("", "  ", "person-0", GROUP, "a b"):
            self.invoke({"members": [people[0], dict(username=bad)]}, *args,
                        error="incomplete" if bad in ("", "  ", "person-0") else "members_incomplete")
        self.invoke({"members": []}, *args, error="members_incomplete")
        self.invoke(fixture, *args, "--offset", 1, error="invalid_argument")

    def test_resources_check_identity_quality_and_original_path_components(self):
        original, thumb = self.root / "small.jpg", self.root / "big.jpg"
        original.write_bytes(b"original")
        thumb.write_bytes(b"preview" * 100)
        link = self.root / "linked.jpg"
        link.symlink_to(original)
        folder = self.root / "folder"
        folder.mkdir()
        parent = self.root / "parent"
        parent.symlink_to(folder, target_is_directory=True)
        (folder / "child.jpg").write_bytes(b"abc")
        invalid = [str(link), str(parent / "child.jpg"), str(parent / ".." / original.name),
                   str(folder), str(self.root / "absent.jpg"), "small.jpg"]
        identity = dict(talker=GROUP, local_id=1, server_id_str="123")
        item = dict(id=identity, kind="image", create_time=55,
                    images=[dict(path=str(thumb), thumbnail=True), dict(path=str(original))],
                    resources=[dict(type="image", path=str(thumb)), dict(local_paths=invalid)])
        fixture = {"media": [item]}
        args = ["--talker", GROUP, "--local-id", 1, "--server-id", 123]
        data = self.invoke(fixture, "media", *args, "--include-local-paths")
        self.assertEqual(data["resources"], [dict(local_paths=[str(original)], thumbnail_only=False),
                                             dict(local_paths=[str(thumb)], thumbnail_only=True)])
        self.assertIn("--server-id-str", self.calls()[0])
        original.unlink()
        preview = self.invoke(fixture, "image-resource", *args, "--create-time", 55)
        self.assertEqual(preview["contract"], "image_resource_v1")
        self.assertEqual(preview["resources"], [dict(local_paths=[str(thumb)], thumbnail_only=True)])
        thumb.unlink()
        self.assertEqual(self.invoke(fixture, "media", *args, "--include-local-paths", "true")["resources"], [])
        self.assertEqual(self.invoke({"media": []}, "media", *args)["resources"], [])
        self.invoke(fixture, "image-resource", *args, "--create-time", 54, error="source_collision")
        identity["talker"] = "other"
        self.invoke(fixture, "media", *args, error="source_collision")
        for name in ("file-resource", "voice-resource"):
            self.invoke({}, name, *args, "--create-time", 55, error="unsupported")

    def test_image_resource_only_checks_explicit_nonzero_server_id(self):
        path = self.root / "local.jpg"
        path.write_bytes(b"synthetic")
        item = dict(id=dict(talker=GROUP, local_id=1, server_id_str="123"),
                    kind="image", create_time=55, images=[dict(path=str(path))])
        fixture = {"media": [item]}
        args = ["image-resource", "--talker", GROUP, "--local-id", 1, "--create-time", 55]
        for server in (None, 0, 123):
            with self.subTest(server=server):
                extra = [] if server is None else ["--server-id", server]
                data = self.invoke(fixture, *args, *extra)
                self.assertEqual(data["server_id"], server or 0)
                self.assertEqual(data["resources"], [dict(local_paths=[str(path)], thumbnail_only=False)])
                self.assertEqual("--server-id-str" in self.calls()[-1], bool(server))
        self.invoke(fixture, *args, "--server-id", 124, error="source_collision")

    def test_errors_are_sanitized_and_never_silent(self):
        args = ["media", "--talker", GROUP, "--local-id", 1]
        for raw, code, rc in (("bad-json", "invalid_response", 0),
                              ('{"ok":true,"ok":false}', "invalid_response", 0),
                              (json.dumps(dict(ok=False, error=dict(message=SECRET))), "upstream_error", 0),
                              (SECRET, "upstream_error", 1), ("[]", "invalid_response", 0)):
            self.invoke({"raw": raw, "exit": rc}, *args, error=code)
        self.invoke({}, "sync-page", "--unknown", SECRET, error="invalid_argument")
        self.env["WX_CLI_BIN"] = str(self.root / "missing")
        self.invoke({}, *args, error="unavailable")
        self.env["WX_CLI_BIN"] = str(self.fake)
        self.cmd = [sys.executable, "-c",
                    f"import sys;sys.path.insert(0,{str(ROOT)!r});from integrations import wx_cli_reader as w;"
                    "w.TIMEOUT=0.2;sys.exit(w.main())"]
        self.invoke({"sleep": 10}, *args, error="timeout")

    def test_video_filters_each_path_without_masking_errors(self):
        args = ["media", "--talker", GROUP, "--local-id", 2, "--server-id", 7]
        item = dict(id=dict(talker=GROUP, local_id=2, server_id_str="7"), kind="video")
        fixture = {"media": [item]}
        jpg, fake, clip = (self.root / name for name in ("cover.jpg", "fake.mp4", "clip.MP4"))
        jpg.write_bytes(JPEG)
        fake.write_bytes(JPEG)
        clip.write_bytes(MP4)
        for path in (jpg, fake):
            with self.subTest(path=path.name):
                item["videos"] = [dict(path=str(path))]
                self.assertEqual(self.invoke(fixture, *args)["resources"], [])
        item["videos"] = [dict(local_paths=[str(jpg), str(clip), str(fake)])]
        item["resources"] = [dict(path=str(jpg)), dict(path=str(clip))]
        self.assertEqual(self.invoke(fixture, *args)["resources"],
                         [dict(local_paths=[str(clip)], thumbnail_only=False)])
        clip.unlink()
        item["warnings"] = ["video_not_downloaded"]
        self.assertEqual(self.invoke(fixture, *args)["resources"], [])
        item["resources"].append(dict(error="decode_failure"))
        self.invoke(fixture, *args, error="upstream_error")
        item["id"]["server_id_str"] = "8"
        self.invoke(fixture, *args, error="source_collision")

    def test_file_video_and_decode_errors(self):
        args = ["media", "--talker", GROUP, "--local-id", 2]
        path = self.root / "local attachment"
        path.write_bytes(b"content")
        identity = dict(talker=GROUP, local_id=2)
        clip = self.root / "local video.mp4"
        clip.write_bytes(MP4)
        for kind, resource in (("file", path), ("video", clip)):
            item = {"id": identity, "kind": kind, kind + "s": [{"path": str(resource)}]}
            result = self.invoke({"media": [item]}, *args)
            self.assertEqual(result["resources"], [dict(local_paths=[str(resource)], thumbnail_only=False)])
        error = dict(id=identity, kind="image", resources=[{"warnings": ["image_decode_needs_image_key"]}])
        self.invoke({"media": [error]}, *args, error="upstream_error")
        preview = dict(id=identity, kind="image", warnings=["image_thumbnail_only"],
                       images=[dict(path=str(path))])
        self.assertTrue(self.invoke({"media": [preview]}, *args)["resources"][0]["thumbnail_only"])
        self.invoke({"media": [preview, preview]}, *args, error="source_collision")

    def test_sync_failure_does_not_downgrade_to_a_writable_retry(self):
        for code in ("db_keys_missing", "keychain_access_required", "message_cursor_source_incomplete"):
            failure = json.dumps(dict(ok=False, error=dict(code=code, message=SECRET)))
            self.sync([], raw=failure, exit=1, error="upstream_error")
        self.assertEqual(len(self.calls()), 3)
        for args in self.calls():
            self.assertEqual(args[0], "history")
            self.assertIn("--strict-read-only", args)

    def test_status_and_doctor_check_keychain_and_redact(self):
        ready = dict(readiness="ready", live_read_ok=True, account=SECRET)
        keys = dict(store="keychain", available=True, loaded=True, config_path=SECRET)
        fixture = {"keychain": keys, "status": {"status": ready}, "doctor": {"doctor": {"status": ready}}}
        for name in ("status", "doctor"):
            self.assertEqual(self.invoke(fixture, name), dict(ready=True, keychain_ready=True, live_read_ok=True))
            self.assertEqual(self.calls()[-2], ["keychain", "status", "--strict-read-only"])
        ready["live_read_ok"] = False
        self.invoke(fixture, "doctor", error="not_ready")
        ready["live_read_ok"] = True
        keys["loaded"] = False
        self.invoke(fixture, "status", error="not_ready")

    def test_watch_only_wakes_and_reaps_child(self):
        args = ["watch-changes", "--poll-interval", 1]
        checkpoint = dict(type="checkpoint", query={}, cursor=SECRET)
        event = dict(type="session", session_id=SECRET)
        signals = self.invoke({"tail": [checkpoint, event, event, checkpoint]}, *args,
                              stream=True, error="disconnected")
        self.assertEqual(signals, [{"ok": True, "data": {"changed": True}}])
        self.assertEqual(self.calls()[0], ["tail", "--mode", "sessions", "--cursor-storage", "inline",
                                          "--jsonl", "--follow", "--poll-interval", "1s", "--strict-read-only"])
        self.invoke({"tail": [event, dict(checkpoint, warnings=[SECRET])], "hang": True}, *args,
                    stream=True, error="incomplete")
        self.assertFalse(psutil.pid_exists(int((self.root / "pid").read_text())))
        self.invoke({"tail": [checkpoint]}, "watch-changes", "--profile-mode", "eco",
                    "--interval", 3.5, stream=True, error="disconnected")
        self.assertIn("3.5s", self.calls()[-1])

    def test_installed_shim_and_paths_with_spaces(self):
        path = self.root / "read 'wx' here"
        installer = ROOT / "scripts" / "install_wx_cli_reader.py"
        subprocess.run([sys.executable, str(installer), "--output", str(path)], env=self.env,
                       cwd=self.root, capture_output=True, check=True)
        tokens = shlex.split(path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(tokens, ["exec", sys.executable, "-B", str(SCRIPT), "$@"])
        if os.name == "nt":
            # Exercise the exact argv from the macOS shim on a host without /bin/sh.
            self.cmd = tokens[1:-1]
        else:
            self.assertTrue(os.access(path, os.X_OK))
            self.cmd = [str(path)]
            binary = self.root / "wechat-cli"
            binary.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(self.fake)]) +
                              ' "$@"\n', encoding="utf-8")
            binary.chmod(0o700)
            del self.env["WX_CLI_BIN"]
        self.assertEqual(self.sync([message(1)])["messages"][0]["text"], "合成消息")
        self.assertEqual([args[0] for args in self.calls()], ["history", "timeline"])
        self.assertEqual(self.invoke(pairing_fixture(), "pairing-context")["groups"], ["alpha@chatroom", GROUP])
        self.invoke(pairing_fixture(), "pairing-context", "--bad", SECRET, error="invalid_argument")
        self.invoke(dict(pairing_fixture(), raw=SECRET, exit=7), "pairing-context", error="upstream_error")
