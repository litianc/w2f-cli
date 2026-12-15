"""v0.5 bounded text relay. No raw source rows, targets or legacy collector database."""
from contextlib import closing
from datetime import datetime
import json
import os
import sqlite3
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from client import pairing
from client.collector import CollectionError, Collector
from w2f_protocol.media import is_ordinary_text, parse_reply_metadata
from w2f_protocol.relay import encode, fingerprint, LIFETIME, MAX_PARTS, MESSAGE_ID, PART_BYTES
from w2f_protocol.text import split_text

CAPACITY = 8 * 1024 * 1024
MAX_PENDING = 4096

SCHEMA = """
CREATE TABLE IF NOT EXISTS streams(
    binding TEXT PRIMARY KEY, cursor INTEGER NOT NULL, high INTEGER, anchor_time INTEGER, anchor_id INTEGER);
CREATE TABLE IF NOT EXISTS pending(
    seq INTEGER PRIMARY KEY, binding TEXT NOT NULL, identity TEXT NOT NULL, expires INTEGER NOT NULL,
    ciphertext BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS pending_binding ON pending(binding,seq);
"""


def authorize(root, args, binding=None):
    groups = {}
    result = pairing.synchronize(root, args, identities=groups)
    if binding and binding not in result["bindings"]:
        raise CollectionError("authorization_changed", "授权已变化，暂停当前绑定")
    return pairing.load(root/"pairing.json"), groups


def fragments(state, binding, row, expires):
    # IDs are domain-separated per device and immutable binding. Never serialize
    # the sender, source, preview, resource descriptors or the original XML.
    scope = binding["binding_id"]

    def ref(kind, value):
        return pairing.reference(state, scope + "/" + kind, str(value)) if value and value != "0" else None

    if is_ordinary_text(row):
        text, parent = row["text"], None
    elif row.get("kind_name") in {"text", "quote", "reply", "appmsg"}:
        reply = parse_reply_metadata(row) or {}
        text = reply.get("reply_body")
        parent = ref("server", reply.get("reply_to_server_id")) or ref("local", reply.get("reply_to_local_id"))
    else:
        return
    if not text:
        return
    parts = split_text(text, PART_BYTES)
    if len(parts) > MAX_PARTS:
        raise CollectionError("text_too_large", "文本超过中继容量，游标保留")
    for index, chunk in enumerate(parts):
        item = dict(binding_id=scope, account_ref=state["account_ref"], source_ref=binding["source_ref"],
                    event=ref("local", row["local_id"]), alias=ref("server", row.get("server_id")),
                    parent=parent, part=index, total=len(parts), expires=expires)
        item["digest"] = fingerprint(state["token"], item, chunk)
        yield item, chunk


def collect(db, root, args, binding, stats):
    scope = binding["binding_id"]
    stream = db.execute("SELECT * FROM streams WHERE binding=?", (scope,)).fetchone()
    state, groups = authorize(root, args, binding)
    anchor = None
    if stream and stream["high"] is not None:
        anchor = dict(time=stream["anchor_time"], local_id=stream["anchor_id"])
    page = Collector._page(dict(reader=state["reader"], page_size="16" if stream else "1"),
                           groups[binding["source_ref"]], stream["cursor"] if stream else 0,
                           stream["high"] if stream else None, anchor)
    high = page["through_local_id"]
    state, _ = authorize(root, args, binding)
    if not stream:
        # First authorized read establishes the high-water mark, including on rebind.
        with db:
            db.execute("INSERT INTO streams(binding,cursor) VALUES(?,?)", (scope, high))
        stats["initialized"] += 1
        return
    expires = min(int(time.time()) + LIFETIME, int(datetime.fromisoformat(binding["expires_at"]).timestamp()))
    cipher = AESGCM(bytes.fromhex(pairing.reference(state, "relay", scope)))
    with db:
        size, count = db.execute("SELECT coalesce(sum(length(ciphertext)),0),count(*) FROM pending").fetchone()
        for row in page["messages"]:
            for item, text in fragments(state, binding, row, expires):
                header, nonce = encode(item), os.urandom(12)
                blob = nonce + cipher.encrypt(nonce, text.encode(), header)
                size += len(blob)
                count += 1
                if size > CAPACITY or count > MAX_PENDING:
                    raise CollectionError("queue_full", "待投容量已满，游标保留")
                db.execute("INSERT INTO pending(binding,identity,expires,ciphertext) VALUES(?,?,?,?)",
                           (scope, header.decode(), expires, blob))
        after = page["next"] if page["has_more"] else None
        db.execute("UPDATE streams SET cursor=?, high=?, anchor_time=?, anchor_id=? WHERE binding=?",
                   (stream["cursor"] if after else high, high if after else None,
                    after["time"] if after else None, after["local_id"] if after else None, scope))


def validate(item, response, *, lookup):
    try:
        outcome = response["state"]
        message = response["message_id"]
        retryable = response["retryable"]
        if (set(response) != set(item) | {"state", "message_id", "retryable"}
                or any(type(response[k]) is not type(v) or response[k] != v for k, v in item.items())
                or type(retryable) is not bool
                or outcome not in {"absent", "received", "delivered", "unknown", "failed", "expired", "retry"}
                or (outcome in {"absent", "received"} and not lookup)
                or (retryable and (not lookup or outcome not in {"absent", "received", "retry"}))
                or (outcome == "expired" and item["expires"] > time.time())
                or (outcome == "delivered" and not MESSAGE_ID.fullmatch(message))
                or (outcome != "delivered" and message is not None)):
            raise ValueError()
        return outcome, retryable
    except (KeyError, TypeError, ValueError):
        raise CollectionError("relay_unconfirmed", "中继回执不匹配，保留待投并先查状态") from None


def drain(db, root, args, binding, stats):
    scope = binding["binding_id"]
    while row := db.execute("SELECT * FROM pending WHERE binding=? ORDER BY seq LIMIT 1", (scope,)).fetchone():
        state, _ = authorize(root, args, binding)
        item = json.loads(row["identity"])
        if (item["binding_id"] != scope or item["source_ref"] != binding["source_ref"]
                or item["account_ref"] != state["account_ref"] or item["expires"] != row["expires"]):
            raise ValueError()
        result = pairing.request(root, state, "device/relay/status", **item)
        outcome, retryable = validate(item, result, lookup=True)
        if retryable:
            state, _ = authorize(root, args, binding)
            if item["expires"] <= time.time():
                return False
            cipher = AESGCM(bytes.fromhex(pairing.reference(state, "relay", scope)))
            blob = row["ciphertext"]
            try:
                text = cipher.decrypt(blob[:12], blob[12:], encode(item)).decode()
            except InvalidTag:
                raise ValueError() from None
            result = pairing.request(root, state, "device/relay", **item, text=text)
            del text
            outcome, _ = validate(item, result, lookup=False)
        stats[outcome] += 1
        if outcome not in {"delivered", "expired"}:
            return False
        with db:
            db.execute("DELETE FROM pending WHERE seq=?", (row["seq"],))
    return True


def tick(root, args):
    if not (root/"pairing.json").is_file():
        raise ValueError()
    path = root/"relay.sqlite3"
    os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    if path.stat().st_mode & 0o077:
        raise ValueError()
    stats = dict.fromkeys("initialized delivered retry expired failed unknown received absent".split(), 0)
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("PRAGMA synchronous=FULL; PRAGMA temp_store=MEMORY; PRAGMA secure_delete=ON;" + SCHEMA)
        with db:
            stats["expired"] = db.execute("DELETE FROM pending WHERE expires<=?", (time.time(),)).rowcount
        if not args.cleanup_only:
            state, _ = authorize(root, args)
            for binding in state["bindings"]:
                if drain(db, root, args, binding, stats):
                    collect(db, root, args, binding, stats)
                    drain(db, root, args, binding, stats)
        return dict(stats, pending=db.execute("SELECT count(*) FROM pending").fetchone()[0])


def run(args):
    if ((args.interval is not None and not 1 <= args.interval <= 3600)
            or (args.rounds is not None and (args.rounds < 1 or args.interval is None))):
        raise ValueError()
    remaining = args.rounds if args.interval else 1
    while True:
        try:
            print(json.dumps(pairing.run(args)), flush=True)
        except CollectionError as error:
            if not args.interval or error.code != "pairing_unconfirmed":
                raise
            print(json.dumps(dict(paused=True, error=error.code)), flush=True)
        if remaining is not None:
            remaining -= 1
            if not remaining:
                return 0
        time.sleep(args.interval)
