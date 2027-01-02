"""Opt-in r266-tech/wx-cli reader. Only the media command may populate its decode cache."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import stat
import subprocess
import sys
import threading
import time

if __package__:
    from .article_shares import article_share
    from .forward_records import parse_record, stable_sender_id
    from .video_media import is_video
else:
    from article_shares import article_share
    from forward_records import parse_record, stable_sender_id
    from video_media import is_video


PAGE = 500
TIMEOUT = 40
ERRORS = {
    "invalid_argument": "读取器参数无效",
    "unavailable": "无法启动 wechat-cli，请检查 WX_CLI_BIN",
    "timeout": "读取超时，保留游标",
    "upstream_error": "wechat-cli 读取失败，请检查授权和本地数据可用性",
    "invalid_response": "wechat-cli 返回格式异常",
    "incomplete": "上游结果不完整，无法证明覆盖范围",
    "source_gap": "源消息锚点缺失或已重置，保留游标",
    "source_collision": "源消息身份重复或冲突，保留游标",
    "snapshot_unstable": "两次读取的消息范围不一致，保留游标",
    "name_unavailable": "缺少唯一可信的群名称",
    "members_incomplete": "缺少群身份、总数或完整成员快照，请人工核验",
    "pairing_unverified": "无法核验唯一登录账号及完整通讯录快照，已暂停配对",
    "unsupported": "上游不提供可验证的专用资源契约，请使用 media",
    "not_ready": "读取器或钥匙串未就绪",
    "disconnected": "变更流中断，请从持久游标重读",
}


class ReaderError(Exception):
    pass


def require(condition, code="invalid_response"):
    if not condition:
        raise ReaderError(code)


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def string(value):
    return isinstance(value, str) and bool(value.strip())


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False, allow_nan=False), flush=True)


def parse(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs))
        return result

    def invalid(_):
        raise ReaderError("invalid_response")

    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
    require(isinstance(obj, dict))
    return obj


def check_complete(obj):
    require(isinstance(obj, dict))
    require(obj.get("ok", True) is True, "upstream_error")
    require(not (obj.get("warnings") or obj.get("warning") or obj.get("error")
                 or obj.get("partial") or obj.get("truncated") or obj.get("has_more_unknown"))
            and obj.get("complete", True) is True, "incomplete")


class CLI:
    def __init__(self):
        binary = os.environ.get("WX_CLI_BIN", "wechat-cli")
        self.argv = [sys.executable, "--", binary] if binary.endswith(".py") else [binary]
        # 2.0.11 honors an existing explicit helper path. Disable automatic
        # bootstrap even for on-demand media, without changing the user's CLI.
        self.env = dict(os.environ, WX_KEY_BIN=os.devnull, WECHAT_CLI_NO_KEYCHAIN_MIGRATE="1",
                        WECHAT_CLI_DISABLE_AUTO_REFRESH="1")
        self.deadline = time.monotonic() + TIMEOUT

    def start(self, command, *args):
        argv = [*self.argv, command, *args]
        if command != "media":
            argv.append("--strict-read-only")
        try:
            return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=self.env)
        except OSError:
            raise ReaderError("unavailable") from None

    def call(self, command, *args):
        remaining = self.deadline - time.monotonic()
        require(remaining > 0, "timeout")
        with self.start(command, *args) as proc:
            try:
                raw, _ = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise ReaderError("timeout") from None
        require(proc.returncode == 0, "upstream_error")
        obj = parse(raw)
        require(obj.get("ok") is True, "upstream_error")
        name = "keychain status" if command == "keychain" else command
        require(obj.get("command") == name)
        check_complete(obj)
        data = obj.get("data")
        check_complete(data)
        check_complete(data.get("freshness", {}))
        return data


def page(data, key, limit, offset=0):
    query = data.get("query")
    check_complete(query)
    rows = data.get(key)
    require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows))
    more = query.get("has_more")
    require(type(more) is bool and len(rows) <= limit, "incomplete")
    for field, expected in (("returned", len(rows)), ("offset", offset), ("limit", limit)):
        require(integer(query.get(field)) and query[field] == expected, "incomplete")
    if more:
        require(len(rows) == limit and integer(query.get("next_offset"))
                and query["next_offset"] == offset + limit, "incomplete")
    else:
        require(query.get("next_offset") is None, "incomplete")
    for source in (query, data):
        require(source.get("has_more", more) is more, "incomplete")
        if "total" in source:
            total = source["total"]
            require(integer(total) and total >= offset + len(rows) + int(more), "incomplete")
            if not more and key != "messages":
                require(total == offset + len(rows), "incomplete")
    return rows, more


def history(cli, talker, *, verify):
    # The raw view retains XML but drops shard warnings. Use the independent
    # timeline view in the opposite direction to verify coverage and identity.
    command, order, direction = ("timeline", "asc", "after") if verify else ("history", "desc", "before")
    args = ["--talker", talker, "--order", order, "--display-order", "query",
            "--include-media-paths", "false", "--limit", str(PAGE)]
    if not verify:
        args += ["--fields", "full"]
    seen, tokens = set(), set()
    boundary = []
    total = None
    while True:
        data = cli.call(command, *args, *boundary)
        rows, more = page(data, "messages", PAGE)
        query = data["query"]
        require(query.get("talker" if verify else "chat") == talker)
        if verify:
            require(data.get("freshness", {}).get("message_source") == "live_message_db"
                    and query.get("order") == order and query.get("display_order") == "query")
        require(rows or not boundary, "incomplete")
        for source in (query, data):
            if "total" in source:
                require(total in (None, source["total"]), "incomplete")
                total = source["total"]
        for row in rows:
            require(not row.get("error") and not row.get("truncated") and not row.get("partial"),
                    "incomplete")
            identity = row.get("id") if verify else row
            require(isinstance(identity, dict) and identity.get("talker") == talker)
            local, token = identity.get("local_id"), identity.get("message_token")
            require(integer(local, 1) and integer(row.get("create_time"), 1))
            require(string(token) and not token.startswith("-") and token == token.strip())
            require(local not in seen and token not in tokens, "source_collision")
            seen.add(local)
            tokens.add(token)
            server = identity.get("server_id_str", str(identity.get("server_id", 0)))
            require(isinstance(server, str) and re.fullmatch(r"-?[0-9]+", server))
            require("server_id" not in identity or str(identity["server_id"]) == server)
            yield (local, token, row["create_time"], server), row
        if not more:
            require(total is None or len(seen) == total, "incomplete")
            return
        if verify:
            require(query.get("cursor", {}).get("next_after_message_token") == token, "incomplete")
        boundary = [f"--{direction}-message-token", token]


def map_message(identity, raw, view):
    local, _, created, server = identity
    base, sub = raw.get("base_kind"), raw.get("subtype")
    require(integer(base, 1) and integer(sub))
    sender_id = raw.get("sender_wxid", "")
    require(isinstance(sender_id, str) and sender_id == view.get("sender_wxid", ""))
    me = raw.get("is_from_me")
    require(me is view.get("is_from_me") and (type(me) is bool or (me is None and not sender_id)))
    sender = raw.get("sender_group_nickname") or raw.get("sender_display_name") or view.get("sender") or sender_id
    require(isinstance(sender, str))
    kind = raw.get("kind_name")
    require(string(kind) and kind == view.get("kind"))
    content = raw.get("message_content")
    require(isinstance(content, str))
    prefix = sender_id + ":\n"
    if sender_id and raw["talker"].endswith("@chatroom") and content.startswith(prefix):
        content = content[len(prefix):]
    if base == 49:
        kind = {6: "file", 74: "file", 19: "forward_chat", 51: "channel_video",
                8: "sticker"}.get(sub, "text")
        if sub in (6, 74, 19, 57):
            require("<appmsg" in content or (sub == 19 and "<recorditem" in content), "incomplete")
        if sub in (2000, 2001):
            content = "[转账]" if sub == 2000 else "[红包]"
    else:
        kind = {3: "image", 34: "voice", 43: "video", 62: "video", 47: "sticker"}.get(base, "text")
        if base == 10002:
            content = "[消息已撤回]"
        elif kind == "text" and base not in (1, 10000):
            content = view.get("text") or "[其他消息]"
    row = dict(talker=raw["talker"], local_id=local, create_time=created, server_id=server,
               local_type=base, sender_wxid=sender_id, sender=sender, from_me=me is True,
               kind_name=kind, text=content, content=content)
    if kind == "forward_chat":
        row["forward_items"] = parse_record(content)
    if base == 49 and sub == 5:
        article = article_share(row)
        if article:
            row["article"] = article
    if kind == "voice":
        transcript = view.get("voice", {}).get("transcript", {})
        text = raw.get("voice_transcript") or (transcript.get("text") if transcript.get("status") == "ok" else "")
        if string(text):
            row["voice_transcript"] = text
    return row


def sync_page(cli, args):
    after, high = args.after_local_id, args.through_local_id
    time_after, local_after = args.page_after_time, args.page_after_local_id
    require(integer(after) and (high is None or integer(high, after))
            and ((time_after is None and local_after is None)
                 or (integer(time_after, 1) and integer(local_after, after + 1)
                     and high is not None and local_after <= high)), "invalid_argument")
    # Never retain unrelated raw XML for the lifetime of a large scan.
    raw = []
    for identity, source in history(cli, args.talker, verify=False):
        keep = after < identity[0] and (high is None or identity[0] <= high)
        raw.append((identity, source if keep else None))
    ids = {identity[0] for identity, _ in raw}
    if high is None:
        high = max(ids, default=0)
    require((not after or after in ids) and (not high or high in ids), "source_gap")
    anchor = (time_after, local_after) if local_after is not None else None
    found = anchor is None
    rows = []
    for identity, view in history(cli, args.talker, verify=True):
        require(raw and raw[-1][0] == identity, "snapshot_unstable")
        _, source = raw.pop()
        local, _, created, _ = identity
        if (created, local) == anchor:
            found = True
        if after < local <= high and (not anchor or (created, local) > anchor):
            rows.append(map_message(identity, source, view))
    require(not raw, "snapshot_unstable")
    require(found, "source_gap")
    rows.sort(key=lambda r: (r["create_time"], r["local_id"]))
    more = len(rows) > args.limit
    rows = rows[:args.limit]
    nxt = dict(time=rows[-1]["create_time"], local_id=rows[-1]["local_id"]) if more else None
    return dict(contract="ordered_sync_v1", through_local_id=high, messages=rows, has_more=more, next=nxt)


def directory(cli, group=None, keyword=None):
    args = ["--limit", str(PAGE)]
    command, key = "contacts", "contacts"
    if group:
        command, key = "members", "members"
        args += ["--chatroom-id", group]
    if keyword:
        args += ["--keyword", keyword]
    rows = {}
    total = None
    while True:
        data = cli.call(command, *args, "--offset", str(len(rows)))
        batch, more = page(data, key, PAGE, len(rows))
        if group:
            # query.chat only echoes an argument. It is not a snapshot identity.
            require(data.get("chatroom_id") == group and integer(data.get("total"), 1)
                    and total in (None, data["total"]) and data["query"].get("chat") == group,
                    "members_incomplete")
        if "total" in data:
            require(total in (None, data["total"]), "incomplete")
            total = data["total"]
        for item in batch:
            username = item.get("username")
            require(string(username) and username == username.strip() and username not in rows,
                    "incomplete")
            if group:
                require(stable_sender_id(username) == username, "members_incomplete")
            contact = {"username": username}
            for field in ("display_name", "nick_name", "remark", "alias", "type", "chat_type"):
                value = item.get(field)
                require(value is None or isinstance(value, str))
                contact[field] = (value or "").strip()
            require(group or contact["type"])
            if contact["type"] == "group":
                # The wizard lists display_name directly. Don't present a private
                # remark as the group title even before the user runs a search.
                contact["display_name"] = contact["nick_name"] or username
            else:
                contact["display_name"] = (contact["display_name"] or contact["remark"]
                                           or contact["nick_name"] or username)
            rows[username] = contact
        require(total is None or (len(rows) < total if more else len(rows) == total), "incomplete")
        if not more:
            return rows


def contacts(cli, args):
    want = "group" if args.groups_only else "friend"
    rows = [item for item in directory(cli).values() if item["type"] == want
            and item["username"].endswith("@chatroom") == args.groups_only
            and item["chat_type"] not in ("official_account", "bot", "folded")]
    return {"contacts": rows[:args.limit]}


def pairing_proof(data):
    # Explicit extension, not a claim about stock 2.0.11. Readiness and a
    # configured database (even one with a wxid) cannot attest a live login.
    proof = data.get("w2f_pairing_v1")
    require(isinstance(proof, dict) and set(proof) == {
        "logged_in_accounts", "snapshot_id", "total", "complete"
    } and proof["complete"] is True, "pairing_unverified")
    accounts = proof["logged_in_accounts"]
    require(isinstance(accounts, list) and len(accounts) == 1 and string(accounts[0])
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", accounts[0])
            and string(proof["snapshot_id"]) and integer(proof["total"]), "pairing_unverified")
    return accounts[0], proof["snapshot_id"], proof["total"]


def require_ready(status):
    check_complete(status)
    require(status.get("readiness") == "ready" and status.get("live_read_ok") is True
            and not status.get("blocked_by") and not status.get("degraded_by"), "not_ready")


def pairing_status(cli):
    data = cli.call("status")
    require_ready(data.get("status"))
    require(data.get("has_more", False) is False, "incomplete")
    return pairing_proof(data)


def pairing_context(cli, args):
    # Finish before client.pairing.context's 10 s process timeout so the
    # upstream child can be killed and reaped on a slow scan.
    cli.deadline = min(cli.deadline, time.monotonic() + 8)
    proof = pairing_status(cli)
    account, _, total = proof
    records, groups = set(), set()
    while True:
        offset = len(records)
        data = cli.call("contacts", "--limit", str(PAGE), "--offset", str(offset))
        require(pairing_proof(data) == proof, "pairing_unverified")
        rows, more = page(data, "contacts", PAGE, offset)
        query = data["query"]
        require(data.get("total") == total and query.get("total", total) == total, "incomplete")
        for source in (data, query):
            require(not any(source.get(k) for k in ("keyword", "label", "label_id", "type_filter",
                                                     "cursor", "next_cursor")), "incomplete")
        if "next_offset" in data:
            require(data["next_offset"] == query.get("next_offset")
                    and (not more or integer(data["next_offset"])), "incomplete")
        for row in rows:
            check_complete(row)
            # Distinct source rows may identify the same group. A repeated
            # source row must never count towards the unfiltered total.
            record = row.get("row_id")
            require(string(record) and record == record.strip() and record not in records, "incomplete")
            records.add(record)
            username, kind = row.get("username"), row.get("type")
            require(string(username) and kind in ("friend", "group", "official_account", "corp_im",
                                                  "clawbot", "stranger", "other")
                    and string(row.get("chat_type")))
            if kind == "group":
                require(row["chat_type"] in ("group", "official_account", "bot", "folded", "private"))
            if kind == "group" and row["chat_type"] == "group":
                require(re.fullmatch(r"[A-Za-z0-9_-]{1,128}@chatroom", username))
                groups.add(username)
        if not more:
            break
    require(len(records) == total, "incomplete")
    require(pairing_status(cli) == proof, "pairing_unverified")
    return dict(account=account, groups=sorted(groups))


def members(cli, args):
    group = args.chatroom_id or args.talker
    require(group and group.endswith("@chatroom") and args.offset == 0
            and (not args.talker or args.talker == group), "invalid_argument")
    rows = list(directory(cli, group=group).values())
    require(len(rows) <= args.limit, "members_incomplete")
    return dict(chatroom_id=group, members=rows, total=len(rows))


def resolve(cli, args):
    require(string(args.query) and not args.query.startswith("-"), "invalid_argument")
    require(args.limit <= 50, "invalid_argument")
    data = cli.call("resolve-chat", args.query, "--type-filter", "group", "--limit", str(args.limit))
    candidates = data.get("candidates")
    require(data.get("query") == args.query and isinstance(candidates, list)
            and len(candidates) <= args.limit and not data.get("has_more"))
    if not candidates:
        return dict(candidates=[])
    # Both display_name and a match against a remark can be private aliases.
    index = directory(cli, keyword=args.query)
    result = {}
    for candidate in candidates:
        username = candidate.get("username")
        contact = index.get(username, {})
        name = contact.get("nick_name")
        require(string(username) and username.endswith("@chatroom") and username not in result
                and contact.get("type") == "group" and name and name != username, "name_unavailable")
        result[username] = dict(username=username, name=name, nick_name=name, display_name=name)
    return dict(candidates=list(result.values()))


def file_size(raw):
    if not string(raw) or "\0" in raw:
        return 0
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or raw.endswith(("/", "/.")):
        return 0
    try:
        # Check each original component before any resolve/realpath operation.
        for parent in reversed(path.parents):
            if not stat.S_ISDIR(parent.lstat().st_mode):
                return 0
        info = path.lstat()
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    except OSError:
        return 0


def media(cli, args):
    params = ["--talker", args.talker, "--local-id", str(args.local_id),
              "--include-local-paths", "true", "--limit", "2"]
    if args.server_id:
        params.extend(["--server-id-str", str(args.server_id)])
    data = cli.call("media", *params)
    items, more = page(data, "media", 2)
    require(data["query"].get("chat") == args.talker and not more and len(items) <= 1,
            "source_collision")
    if not items:
        return {"resources": []}
    item = items[0]
    require(not item.get("error") and not item.get("truncated"), "upstream_error")
    identity = item.get("id")
    require(isinstance(identity, dict) and identity.get("talker") == args.talker
            and integer(identity.get("local_id"), 1) and identity["local_id"] == args.local_id
            and (not args.server_id or identity.get("server_id_str") == str(args.server_id))
            and (args.command != "image-resource" or (item.get("kind") == "image"
                 and item.get("create_time") == args.create_time)), "source_collision")
    family = item.get("kind")
    key = {"image": "images", "file": "files", "video": "videos"}.get(family)
    require(key, "unsupported")
    refs = item.get(key, [])
    resources = item.get("resources", [])
    require(isinstance(refs, list) and isinstance(resources, list))
    missing = {"image_available_only_as_wechat_cdn", "image_original_not_downloaded",
               "video_not_downloaded", "file_not_downloaded", "image_thumbnail_only"}
    warnings = item.get("warnings", [])
    require(isinstance(warnings, list) and set(warnings) <= missing, "upstream_error")
    preview = "image_thumbnail_only" in warnings or "image_original_not_downloaded" in warnings
    paths = {}
    # Display refs carry thumbnail quality. The flattened resources may repeat
    # their path without the flag, or contain an unrelated cover.
    for ref in refs + resources:
        require(isinstance(ref, dict))
        if ref.get("type", family) != family:
            continue
        require(not ref.get("error") and set(ref.get("warnings", [])) <= missing, "upstream_error")
        thumb = ref.get("thumbnail", ref.get("thumbnail_only", False))
        require(type(thumb) is bool)
        candidates = ref.get("local_paths", [])
        require(isinstance(candidates, list))
        if "path" in ref:
            candidates = [*candidates, ref["path"]]
        require("path" in ref or "local_paths" in ref or ref.get("warnings"), "invalid_response")
        for path in candidates:
            size = file_size(path)
            if size and (family != "video" or is_video(path)):
                stem = re.sub(r"-[a-f0-9]{16}$", "", Path(path).stem.lower())
                is_thumb = family == "image" and (preview or thumb or "thumbnail" in stem
                                                  or stem.endswith(("_t", "_thumb", "-thumb")))
                paths[path] = (is_thumb or paths.get(path, (False,))[0], -size)
    result = [dict(local_paths=[p], thumbnail_only=paths[p][0]) for p in sorted(paths, key=paths.get)]
    return {"resources": result}


def image_resource(cli, args):
    return dict(contract="image_resource_v1", talker=args.talker, local_id=args.local_id,
                server_id=args.server_id, create_time=args.create_time, **media(cli, args))


def readiness(cli, args):
    keys = cli.call("keychain", "status")
    require(keys.get("store") == "keychain" and keys.get("available") is True
            and keys.get("loaded") is True and not keys.get("migration_needed")
            and not keys.get("code"), "not_ready")
    data = cli.call(args.command)
    status = (data["doctor"] if args.command == "doctor" else data)["status"]
    require_ready(status)
    return dict(ready=True, keychain_ready=True, live_read_ok=True)


def watch(cli, args):
    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    interval = args.interval if args.interval is not None else args.poll_interval
    require(math.isfinite(interval) and 0.5 <= interval <= 3600, "invalid_argument")
    proc = cli.start("tail", "--mode", "sessions", "--cursor-storage", "inline",
                     "--jsonl", "--follow", "--poll-interval", f"{interval:g}s")
    lines = queue.Queue(maxsize=16)

    def read():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    try:
        threading.Thread(target=read, daemon=True).start()
        changed = False
        while True:
            try:
                line = lines.get(timeout=30 + interval)
            except queue.Empty:
                raise ReaderError("timeout") from None
            require(line is not None, "disconnected")
            event = parse(line)
            check_complete(event)
            if event.get("type") == "session":
                changed = True
            else:
                require(event.get("type") == "checkpoint" and string(event.get("cursor")))
                check_complete(event.get("query"))
                check_complete(event.get("freshness", {}))
                if changed:
                    emit({"ok": True, "data": {"changed": True}})
                    changed = False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ReaderError("invalid_argument")


def arguments():
    root = Parser(prog="wx_cli_reader")
    commands = root.add_subparsers(dest="command", required=True)

    def command(name, handler, limit=None):
        parser = commands.add_parser(name)
        parser.set_defaults(handler=handler)
        if limit:
            parser.add_argument("--limit", type=int, default=limit)
        return parser

    sync = command("sync-page", sync_page, 100)
    sync.add_argument("--talker", required=True)
    sync.add_argument("--after-local-id", type=int, default=0)
    for option in ("through-local-id", "page-after-time", "page-after-local-id"):
        sync.add_argument("--" + option, type=int)
    chat = command("resolve-chat", resolve, 30)
    chat.add_argument("query")
    chat.add_argument("--type-filter", choices=["group"], default="group")
    mode = command("contacts", contacts, 30).add_mutually_exclusive_group(required=True)
    mode.add_argument("--groups-only", action="store_true")
    mode.add_argument("--friends-only", action="store_true")
    command("pairing-context", pairing_context)
    group = command("members", members, 10000)
    group.add_argument("talker", nargs="?")
    group.add_argument("--chatroom-id")
    group.add_argument("--offset", type=int, default=0)
    for name in ("media", "image-resource", "file-resource", "voice-resource", "forward-resource"):
        resource = command(name, {"media": media, "image-resource": image_resource}.get(name))
        resource.add_argument("--talker", required=True)
        resource.add_argument("--local-id", type=int, required=True)
        resource.add_argument("--server-id", type=int, default=0)
        if name == "media":
            resource.add_argument("--include-local-paths", nargs="?", const="true", choices=["true"])
        else:
            resource.add_argument("--create-time", type=int, required=True)
        if name == "file-resource":
            resource.add_argument("--pending-file-metadata")
        if name == "forward-resource":
            resource.add_argument("--item-path", required=True)
    changes = command("watch-changes", watch)
    changes.add_argument("--poll-interval", type=float, default=1)
    changes.add_argument("--interval", type=float)
    changes.add_argument("--profile-mode", choices=("balanced", "eco", "fast"))
    for name in ("status", "doctor"):
        command(name, readiness)
    args = root.parse_args()
    require(getattr(args, "limit", 1) > 0 and getattr(args, "local_id", 1) > 0
            and getattr(args, "create_time", 1) > 0 and getattr(args, "poll_interval", 1) > 0,
            "invalid_argument")
    for key in ("talker", "chatroom_id"):
        value = getattr(args, key, None)
        if value is not None:
            require(string(value) and value == value.strip() and not value.startswith("-"), "invalid_argument")
    return args


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        args = arguments()
        require(args.handler, "unsupported")
        emit({"ok": True, "data": args.handler(CLI(), args)})
        return 0
    except ReaderError as exc:
        code = str(exc)
    except Exception:
        # Never let parser diagnostics, argv, upstream paths or tracebacks cross stdout/stderr.
        code = "invalid_response"
    emit({"ok": False, "error": {"code": code, "message": ERRORS[code]}})
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
