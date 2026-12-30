"""v0.5 bounded relay. No raw source rows, targets or legacy collector database."""
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from copy import copy
from datetime import datetime
import json
import os
import re
import sqlite3
import threading
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from integrations.poll_guard import PollGuard
from integrations.queue_wake import QueueWake
from integrations import readerd_client as rpc
from client import device_state, pairing, relay_media
from w2f_protocol.relay_media import LABEL, TTL
from client.collector import CollectionError, Collector
from w2f_protocol.media import is_ordinary_text, parse_reply_metadata
from w2f_protocol.relay import encode, fingerprint, LIFETIME, MAX_PARTS, MESSAGE_ID, PART_BYTES
from w2f_protocol.text import split_text

CAPACITY = 8 * 1024 * 1024
MAX_PENDING = 4096
WORKERS = 4
QUANTUM = 32

SCHEMA = relay_media.SCHEMA + """
CREATE TABLE IF NOT EXISTS streams(
    binding TEXT PRIMARY KEY, cursor INTEGER NOT NULL, high INTEGER, anchor_time INTEGER, anchor_id INTEGER);
CREATE TABLE IF NOT EXISTS pending(
    seq INTEGER PRIMARY KEY, binding TEXT NOT NULL, identity TEXT NOT NULL, expires INTEGER NOT NULL,
    ciphertext BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS pending_binding ON pending(binding,seq);
CREATE TABLE IF NOT EXISTS pauses(binding TEXT PRIMARY KEY, resume REAL NOT NULL);
CREATE TABLE IF NOT EXISTS rotation(id INTEGER PRIMARY KEY, offset INTEGER NOT NULL);
INSERT OR IGNORE INTO rotation VALUES (1,0);
"""


def authorize(root, args, binding=None):
    groups = {}
    result = pairing.synchronize(root, args, identities=groups)
    if binding and binding not in result["bindings"]:
        raise CollectionError("authorization_changed", "授权已变化，暂停当前绑定")
    return pairing.load(root/"pairing.json"), groups


def fragments(state, binding, row, expires, media_expires=None):
    # IDs are domain-separated per device and immutable binding. Never serialize
    # the sender, source, preview, resource descriptors or the original XML.
    scope = binding["binding_id"]

    def ref(kind, value):
        return pairing.reference(state, scope + "/" + kind, str(value)) if value and value != "0" else None

    media_kind = relay_media.kind(row)
    if media_kind:
        text, parent = LABEL[media_kind], None
    elif is_ordinary_text(row):
        text, parent = row["text"], None
    elif row.get("kind_name") in {"text", "quote", "reply", "appmsg"}:
        reply = parse_reply_metadata(row) or {}
        text = reply.get("reply_body") or "[暂不支持的消息]"
        parent = ref("server", reply.get("reply_to_server_id")) or ref("local", reply.get("reply_to_local_id"))
    else:
        text, parent = "[暂不支持的消息]", None
    if not text:
        return
    parts = split_text(text, PART_BYTES)
    if len(parts) > MAX_PARTS:
        raise CollectionError("text_too_large", "文本超过中继容量，游标保留")
    for index, chunk in enumerate(parts):
        item = dict(binding_id=scope, account_ref=state["account_ref"], source_ref=binding["source_ref"],
                    event=ref("local", row["local_id"]), alias=ref("server", row.get("server_id")),
                    parent=parent, part=index, total=len(parts), expires=expires)
        if media_kind:
            item.update(media_kind=media_kind, media_expires=media_expires or int(time.time()) + TTL)
        item["digest"] = fingerprint(state["token"], item, chunk)
        yield item, chunk


def collect(db, root, args, binding, stats, sync=authorize):
    scope = binding["binding_id"]
    stream = db.execute("SELECT * FROM streams WHERE binding=?", (scope,)).fetchone()
    state, _ = sync(root, args, binding)
    check = pairing.request(root, state, "device/relay/check", account_ref=state["account_ref"],
                            binding_id=scope, source_ref=binding["source_ref"])
    if check.get("state") != "ready":
        if check.get("state") == "retry":
            pause(db, scope, check)
            stats["retry"] += 1
            return
        raise CollectionError("authorization_changed", "目标未获确认，暂停当前绑定")
    # Recheck after a potentially slow probe and before crossing the reader boundary.
    state, groups = sync(root, args, binding)
    anchor = None
    if stream and stream["high"] is not None:
        anchor = dict(time=stream["anchor_time"], local_id=stream["anchor_id"])
    # Reserve room for one worst-case page per live binding. A blocked
    # stream cannot fill the device with 16 maximum-size messages by itself.
    limit = max(1, min(16, MAX_PENDING // MAX_PARTS // len(state["bindings"])))
    page = Collector._page(dict(reader=state["reader"], page_size=str(limit) if stream else "1"),
                           groups[binding["source_ref"]], stream["cursor"] if stream else 0,
                           stream["high"] if stream else None, anchor)
    high = page["through_local_id"]
    state, _ = sync(root, args, binding)
    if not stream:
        # First authorized read establishes the high-water mark, including on rebind.
        with db:
            db.execute("INSERT INTO streams(binding,cursor) VALUES(?,?)", (scope, high))
        stats["initialized"] += 1
        return
    if not page['messages'] and stream['high'] is None and high == stream['cursor']:
        return
    now = int(time.time())
    expires = min(now + LIFETIME, int(datetime.fromisoformat(binding["expires_at"]).timestamp()))
    media_expires = now + getattr(args, "media_ttl", TTL)
    cipher = AESGCM(bytes.fromhex(pairing.reference(state, "relay", scope)))
    with db:
        db.execute("BEGIN IMMEDIATE")
        size, count = db.execute("SELECT coalesce(sum(length(ciphertext)),0),count(*) FROM pending").fetchone()
        for row in page["messages"]:
            for item, text in fragments(state, binding, row, expires, media_expires):
                if "media_kind" in item and not relay_media.stage(db, state, row, item):
                    stats["media_overflow"] += 1
                    del item["media_kind"], item["media_expires"], item["digest"]
                    item["digest"] = fingerprint(state["token"], item, text)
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
    rpc.captured(state['reader'], page['messages'])


def validate(item, response, *, lookup):
    try:
        outcome = response["state"]
        message = response["message_id"]
        retryable = response["retryable"]
        extra = {"retry_after"} if "retry_after" in response else set()
        if (set(response) != set(item) | {"state", "message_id", "retryable"} | extra
                or (extra and (outcome != "retry" or retryable or not valid_delay(response)))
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


def valid_delay(result):
    seconds = result.get("retry_after")
    return type(seconds) is int and 1 <= seconds <= LIFETIME


def pause(db, scope, result):
    if not valid_delay(result):
        raise CollectionError("relay_unconfirmed", "中继回执不匹配")
    with db:
        db.execute("INSERT OR REPLACE INTO pauses VALUES(?,?)", (scope, time.time()+result["retry_after"]))


def send_head(db, root, args, binding, stats, sync, row):
    scope = binding["binding_id"]
    state, _ = sync(root, args, binding)
    item = json.loads(row["identity"])
    if (item["binding_id"] != scope or item["source_ref"] != binding["source_ref"]
            or item["account_ref"] != state["account_ref"] or item["expires"] != row["expires"]):
        raise ValueError()
    result = pairing.request(root, state, "device/relay/status", **item)
    outcome, retryable = validate(item, result, lookup=True)
    if retryable:
        state, _ = sync(root, args, binding)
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
    if outcome == "retry" and "retry_after" in result:
        pause(db, scope, result)
    if outcome not in {"delivered", "expired"}:
        return False
    with db:
        if "media_kind" in item and outcome == "delivered":
            relay_media.acknowledge(db, state, item, result["message_id"])
        db.execute("DELETE FROM pending WHERE seq=? AND identity=?", (row["seq"], row["identity"]))
    return True


def sweep(db, stats):
    now = time.time()
    if not db.execute('SELECT 1 FROM pauses WHERE resume<=? UNION ALL SELECT 1 FROM relay_media WHERE expires<=? UNION ALL SELECT 1 FROM pending WHERE expires<=? LIMIT 1', (now, now, now)).fetchone():
        return 0
    with db:
        db.execute("DELETE FROM pauses WHERE resume<=?", (now,))
        stats["media_expired"] += db.execute("DELETE FROM relay_media WHERE expires<=?", (now,)).rowcount
        return db.execute("DELETE FROM pending WHERE expires<=?", (now,)).rowcount


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("PRAGMA synchronous=FULL; PRAGMA temp_store=MEMORY; PRAGMA secure_delete=ON;")
    return db


def reconcile_media(root, state, *, recheck_all=False):
    """Under the device lock, remove only jobs the authority has retired."""
    with closing(connect(device_state.database_path(root))) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_media'").fetchone():
            return 0
        if state is None:  # Confirmed whole-device revocation
            with db:
                return db.execute("DELETE FROM relay_media").rowcount
        active = set() if recheck_all else {row["binding_id"] for row in state["bindings"]}
        missing = [row[0] for row in db.execute("SELECT DISTINCT binding FROM relay_media") if row[0] not in active]
        removed = 0
        for start in range(0, len(missing), 128):
            batch = missing[start:start+128]
            try:
                result = pairing.request(root, state, "device/relay/media/retired",
                                         account_ref=state["account_ref"], bindings=batch)
            except pairing.DeviceRevoked:
                raise
            except CollectionError:
                # An unavailable cleanup check must not pause unrelated streams.
                break
            if (not isinstance(result, dict) or result.get("device_id") != state["device_id"]
                    or result.get("pairing_id") != state["pairing_id"]
                    or not isinstance(result.get("retired"), list)
                    or any(scope not in batch for scope in result["retired"])):
                break
            with db:
                removed += db.executemany("DELETE FROM relay_media WHERE binding=?",
                                          [(scope,) for scope in result["retired"]]).rowcount
        return removed


def rotate(db, path, root, args, bindings, stats):
    if not bindings:
        return
    # Synchronization owns the single pairing file. Reader pages and remote
    # delivery run independently, with one outstanding task per binding.
    identity = threading.Lock()
    started = time.time()
    media_turns = Counter()
    media_cache = {b['binding_id']: {} for b in bindings}

    def sync(*params):
        with identity:
            return authorize(*params)

    def step(binding, collected):
        counts = Counter()
        scope = binding["binding_id"]
        with closing(connect(path)) as worker:
            if worker.execute("SELECT 1 FROM pauses WHERE binding=? AND resume>?", (scope, time.time())).fetchone():
                counts["retry"] += 1
                return counts, False, collected
            row = worker.execute("SELECT * FROM pending WHERE binding=? ORDER BY seq LIMIT 1", (scope,)).fetchone()
            if row:
                more = send_head(worker, root, args, binding, counts, sync, row)
                return counts, more, collected
            if not collected:
                collect(worker, root, args, binding, counts, sync)
                return counts, not counts["retry"], True
            if media_turns[scope] < relay_media.QUANTUM:
                media_turns[scope] += 1
                return counts, relay_media.step(worker, root, args, binding, sync, started, counts, media_cache[scope]), True
            return counts, False, True

    start = db.execute("SELECT offset FROM rotation").fetchone()[0] % len(bindings)
    if len(bindings) > 1 and not _idle(db):
        with db:
            db.execute("UPDATE rotation SET offset=?", (start+1,))
    ready = deque((b, False, 0) for b in bindings[start:]+bindings[:start])
    active = {}
    errors = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while ready or active:
            while ready and len(active) < WORKERS:
                binding, collected, sent = ready.popleft()
                active[pool.submit(step, binding, collected)] = binding, sent
            done, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
            stats["expired"] += sweep(db, stats)
            for future in done:
                binding, sent = active.pop(future)
                try:
                    counts, more, collected = future.result()
                except (ValueError, KeyError, TypeError):
                    errors.append(CollectionError("relay_unconfirmed", "待投校验失败，暂停当前绑定"))
                    continue
                except CollectionError as error:
                    if error.code in {"account_changed", "device_unauthorized"}:
                        raise
                    errors.append(error)
                    continue
                for key, value in counts.items():
                    stats[key] += value
                sent += counts["delivered"] + counts["expired"]
                if more and sent < QUANTUM:
                    ready.append((binding, collected, sent))
    if errors:
        if any(error.code in {"authorization_changed", "pairing_rejected"} for error in errors):
            stats["media_retired"] += reconcile_media(root, pairing.load(root/"pairing.json"), recheck_all=True)
        stats["paused"] = len(errors)
        if not getattr(args, "interval", None):
            raise errors[0]


def _idle(db):
    return not db.execute("SELECT 1 FROM pending UNION ALL SELECT 1 FROM relay_media "
                          "UNION ALL SELECT 1 FROM pauses UNION ALL SELECT 1 FROM streams "
                          "WHERE high IS NOT NULL LIMIT 1").fetchone()


def _quiet_round(root, db, args):
    """Only skip wholly empty rounds. Never authorize reads or sends from hints."""
    guard = getattr(args, '_guard', None)
    if not guard or not _idle(db):
        if guard:
            guard.last = None
        return None, False
    state = pairing.load(root/'pairing.json')
    scope = (state['pairing_id'], state.get('device_id'), state['account_ref'],
             tuple(state['sources']), state['bindings'])
    sample = guard.probe(state['reader'], scope)
    if state.get('pending_sources') or state.get('revoking'):
        guard.last = None
        return None, False
    if not guard.quiet(sample):
        return sample, False
    guard.last = None
    # Honor remote revocations and new bindings on every online tick.
    remote = pairing.request(root, state, 'device/relay/snapshot', account_ref=state['account_ref'])
    if (remote.get('device_id') == state.get('device_id') and remote.get('pairing_id') == state['pairing_id']
            and remote.get('bindings') == state['bindings'] and remote.get('expires_at') == state.get('expires_at')):
        pairing.valid_until(remote['expires_at'])
        for row in remote['bindings']:
            pairing.valid_until(row['expires_at'])
        guard.last = sample
        return sample, True
    return None, False


def tick(root, args):
    if not (root/"pairing.json").is_file():
        raise ValueError()
    # The exclusive device lock has already verified all entries. Only
    # atomic_write's interrupted private replacements can be orphaned here.
    # Accept both the original mkstemp suffix and the private NTFS creator.
    for path in root.iterdir():
        if re.fullmatch(r"\.w2f-(?:[a-z0-9_]{8}|[0-9a-f]{32})\.tmp", path.name):
            path.unlink()
    path = device_state.database_path(root)
    stats = dict.fromkeys("initialized delivered retry expired failed unknown received absent".split(), 0)
    stats.update(dict.fromkeys(relay_media.COUNTERS, 0))
    stats["media_retired"] = 0
    with closing(connect(path)) as db:
        if not getattr(args, '_schema_ready', False) or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='rotation'").fetchone():
            db.executescript(SCHEMA)
            if 'tries' not in {r[1] for r in db.execute('PRAGMA table_info(relay_media)')}:
                db.execute('ALTER TABLE relay_media ADD COLUMN tries INTEGER NOT NULL DEFAULT 0')
            args._schema_ready = True
        if getattr(args, '_wake', None):
            args._wake.arm(path)
        stats["expired"] = sweep(db, stats)
        if not args.cleanup_only:
            sample, quiet = _quiet_round(root, db, args)
            if quiet:
                args._next_attempt = args._expiry = None
                args._more_pages = False
                return dict(stats, pending=0, media_pending=0)
            state, groups = authorize(root, args)
            if getattr(args, '_listener', None):
                talkers = [groups[b['source_ref']] for b in state['bindings']]
                args._listener.start(state['reader'], talkers, getattr(args, 'profile_mode', 'balanced'), args.interval)
            stats["media_retired"] = reconcile_media(root, state)
            rotate(db, path, root, args, state["bindings"], stats)
            if sample and not any(stats.values()) and _idle(db):
                args._guard.commit(sample)
        if getattr(args, '_wake', None):
            args._wake.arm(path)
        args._next_attempt = relay_media.next_attempt_at(db)
        args._expiry = db.execute('''SELECT MIN(expires) FROM (
            SELECT MIN(expires) AS expires FROM pending UNION ALL SELECT MIN(expires) FROM relay_media
            UNION ALL SELECT MIN(resume) FROM pauses)''').fetchone()[0]
        args._more_pages = bool(db.execute('SELECT 1 FROM streams WHERE high IS NOT NULL LIMIT 1').fetchone())
        return dict(stats, pending=db.execute("SELECT count(*) FROM pending").fetchone()[0],
                    media_pending=db.execute("SELECT count(*) FROM relay_media").fetchone()[0])


def run(args):
    if ((args.interval is not None and not 1 <= args.interval <= 3600)
            or (args.rounds is not None and (args.rounds < 1 or args.interval is None))):
        raise CollectionError("invalid_arguments", "请核对 --interval 和 --rounds")
    if not args.interval:
        print(json.dumps(pairing.run(args)), flush=True)
        return 0
    args._guard = PollGuard(args.interval)
    wake = args._wake = QueueWake()
    args._listener = rpc.Listener(wake)
    remaining = args.rounds
    try:
        while True:
            wake.clear()
            try:
                result = pairing.run(args)
                print(json.dumps(result), flush=True)
            except CollectionError as error:
                if error.code != 'pairing_unconfirmed':
                    raise
                print(json.dumps(dict(paused=True, error=error.code)), flush=True)
                cleanup = copy(args)
                cleanup.cleanup_only = True
                pairing.run(cleanup)
                args._expiry, args._next_attempt = cleanup._expiry, None
                args._more_pages = False
            if remaining is not None:
                remaining -= 1
                if not remaining:
                    return 0
            now = time.time()
            deadline = now + args.interval
            if not args.cleanup_only:
                if args._next_attempt is not None and (args._next_attempt > now or
                        any(result.get(key) for key in relay_media.COUNTERS)):
                    deadline = min(deadline, max(now + .01, args._next_attempt))
                if args._more_pages and not any(result.get(k) for k in ('paused', 'retry', 'unknown', 'failed')):
                    deadline = min(deadline, now + .01)
            while not wake.is_set():
                due = min(deadline, args._expiry) if args._expiry is not None else deadline
                changed = wake.wait_change(due - time.time())
                if changed or wake.is_set() or time.time() >= deadline:
                    break
                cleanup = copy(args)
                cleanup.cleanup_only = True
                pairing.run(cleanup)
                args._expiry = cleanup._expiry
            if wake.is_set():
                args._guard.last = None
    finally:
        args._listener.close()
        wake.close()
