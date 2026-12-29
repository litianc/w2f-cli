"""Encrypted, expiring references to reader resources. No local media spool."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
import urllib.request

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from integrations import readerd_client as rpc
from client import pairing
from client.collector import reader_error
from client.image_codec import decode_image_bytes
from w2f_protocol.media import parse_file_metadata
from w2f_protocol.relay import encode, MESSAGE_ID
from w2f_protocol.relay_media import CHUNK, LIMIT, META, PATH, TTL, image_type, mac

SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_media(
    binding TEXT NOT NULL, event TEXT NOT NULL, expires INTEGER NOT NULL,
    ciphertext BLOB NOT NULL, ready INTEGER NOT NULL DEFAULT 0,
    attempted REAL NOT NULL DEFAULT 0, resume REAL NOT NULL DEFAULT 0,
    tries INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(binding,event));
CREATE INDEX IF NOT EXISTS media_next ON relay_media(binding,ready,attempted);
"""
COUNTERS = ("media_delivered media_retry media_unknown media_corrupt media_oversize "
            "media_missing thumbnail_only media_rejected media_expired media_overflow").split()
MAX_JOBS = 4096
MAX_DESCRIPTOR = 2048
QUANTUM = 16


def kind(row):
    name = row.get("kind_name")
    if isinstance(name, str) and name in LIMIT:
        return name
    if name in ("appmsg", "text") and parse_file_metadata(row):
        return "file"


def seal(state, binding, event, expires, value):
    nonce = os.urandom(12)
    key = bytes.fromhex(pairing.reference(state, "relay/media", binding))
    return nonce + AESGCM(key).encrypt(nonce, encode(value), encode([binding, event, expires]))


def open_job(state, row):
    blob = row["ciphertext"]
    key = bytes.fromhex(pairing.reference(state, "relay/media", row["binding"]))
    try:
        return json.loads(AESGCM(key).decrypt(blob[:12], blob[12:],
                          encode([row["binding"], row["event"], row["expires"]])))
    except InvalidTag:
        raise ValueError() from None


def stage(db, state, row, item):
    binding, event, expires = item["binding_id"], item["event"], item["media_expires"]
    meta = (parse_file_metadata(row) or {}) if item["media_kind"] == "file" else {}
    server = str(row.get("server_id") or "")
    job = dict(local_id=row["local_id"], create_time=row.get('create_time'), server_id=server if re.fullmatch("[0-9]{1,32}", server) else "",
               kind=item["media_kind"], size=meta.get("expected_size", 0), md5=meta.get("md5", ""),
               parent=None, digest=None)
    if len(encode(job)) > MAX_DESCRIPTOR or db.execute("SELECT count(*) FROM relay_media").fetchone()[0] >= MAX_JOBS:
        return False
    db.execute("INSERT INTO relay_media(binding,event,expires,ciphertext) VALUES(?,?,?,?)",
               (binding, event, expires, seal(state, binding, event, expires, job)))
    return True


def acknowledge(db, state, item, message):
    # Attach the checked parent receipt in the same commit as deleting text.
    row = db.execute("SELECT * FROM relay_media WHERE binding=? AND event=?",
                     (item["binding_id"], item["event"])).fetchone()
    if row and message:
        job = open_job(state, row)
        job["parent"] = message
        db.execute("UPDATE relay_media SET ciphertext=?,ready=1 WHERE binding=? AND event=?",
                   (seal(state, row["binding"], row["event"], row["expires"], job), row["binding"], row["event"]))


def resources(reader, group, job):
    try:
        value = rpc.lookup(reader, dict(job, talker=group), job['kind'], timeout=5)
        if value is not None:
            return value['resources'][:16]
    except rpc.RPCError as exc:
        raise reader_error(exc) from None
    command = [reader, "media", "--talker", group, "--local-id", str(job["local_id"])]
    if job["server_id"] and job["server_id"] != "0":
        command.extend(["--server-id", job["server_id"]])
    command.extend(["--include-local-paths", "true"])
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL) as proc:
            timer = threading.Timer(5, proc.kill)
            timer.start()
            try:
                raw = proc.stdout.read(65537)
                if len(raw) > 65536:
                    proc.kill()
                    return []
                if proc.wait():
                    return []
            finally:
                timer.cancel()
        response = json.loads(raw)
        items = response["data"]["resources"]
        if response["ok"] is True and isinstance(items, list):
            return items[:16]
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        pass
    return []


def source(path, root):
    # Never follow a reader-supplied link (including junctions) or read
    # anything from the private state directory.
    if (not path.is_absolute() or ".." in path.parts or str(path).startswith(("//", "\\\\"))
            or any(ord(ch) < 32 for ch in str(path)) or path.resolve().is_relative_to(root.resolve())):
        raise ValueError()
    for parent in path.parents:
        info = parent.lstat()
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            if not (os.name == "posix" and info.st_uid == 0 and str(parent) in ("/tmp", "/var")):
                raise ValueError()
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError()
    return info


def read_original(root, path, job):
    before = source(path, root)
    limit = LIMIT[job["kind"]]
    if before.st_size > limit:
        raise OverflowError()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    data = bytearray()
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise ValueError()
        while chunk := stream.read(min(CHUNK, limit + 1 - len(data))):
            if len(data) + len(chunk) > limit:
                raise OverflowError()
            data.extend(chunk)
        if len(data) != before.st_size or before.st_mtime_ns != os.fstat(stream.fileno()).st_mtime_ns:
            raise OSError()
    if not data:
        raise ValueError()
    if job["kind"] == "image":
        # Existing decoder only, no local key lookup, derivation or extraction.
        plain, _, _ = decode_image_bytes(bytes(data), allow_macos_derivation=False)
        if len(plain) > limit:
            raise OverflowError()
        if not image_type(plain):
            raise ValueError()
        return plain
    if (job["size"] and job["size"] != len(data)
            or job["md5"] and hashlib.md5(data, usedforsecurity=False).hexdigest() != job["md5"]):
        raise ValueError()
    return bytes(data)


def resolve(root, reader, group, job, staged=None):
    reason = "media_missing"
    candidates = []
    for entry in (resources(reader, group, job) if staged is None else staged):
        if not isinstance(entry, dict) or not isinstance(entry.get("local_paths"), list):
            continue
        if entry.get("thumbnail_only", False) is not False:
            reason = "thumbnail_only"
            continue
        for raw in entry["local_paths"][:8]:
            if not isinstance(raw, str):
                continue
            try:
                path = Path(raw)
                candidates.append((source(path, root).st_size, path))
            except (ValueError, RuntimeError):
                reason = "media_corrupt"
            except OSError:
                continue
    for _, path in sorted(candidates, reverse=True)[:4]:
        try:
            return read_original(root, path, job), None
        except OverflowError:
            reason = "media_oversize"
        except (ValueError, RuntimeError):
            reason = "media_corrupt"
        except OSError:
            continue
    return None, reason


def submit(root, state, item, data):
    headers = {"Content-Type": "application/octet-stream", META: encode(item).decode(),
               "Authorization": "Device " + state["token"]}
    req = urllib.request.Request(state["url"] + PATH, data=data, headers=headers, method="POST")
    return pairing.exchange(pairing.trusted_ca(root, state), req)


def validate(item, result):
    if (not isinstance(result, dict) or set(result) != set(item) | {"state", "retry_after", "error_code", "message_id"}
            or any(type(result[k]) is not type(v) or result[k] != v for k, v in item.items())
            or type(result["retry_after"]) is not int or not 0 <= result["retry_after"] <= TTL):
        raise ValueError()
    state = result["state"]
    if state in ("delivered", "already_delivered"):
        if not MESSAGE_ID.fullmatch(result["message_id"]):
            raise ValueError()
        return "media_delivered"
    if result["message_id"] is not None:
        raise ValueError()
    if state == "terminal_rejected":
        code = result["error_code"]
        return code if code in ("media_oversize", "media_corrupt") else "media_rejected"
    if state == "expired" and time.time() >= item["expires"]:
        return "media_expired"
    if state == "unknown":
        return "media_unknown"
    if state == "retryable":
        return "media_retry"
    raise ValueError()


def batch_resources(db, state, row, group, cache):
    # After authorization, prefetch only ready jobs in this same binding.
    # Jobs with a pending receipt must go through status lookup first.
    reader = state['reader']
    client = rpc.native(reader)
    if not client or cache is None:
        return None
    key = reader, group, row['event']
    if key not in cache:
        candidates = db.execute('''SELECT * FROM relay_media WHERE binding=? AND event<>? AND ready=1
                                   AND resume<=? AND expires>? ORDER BY attempted,rowid LIMIT ?''',
                                (row['binding'], row['event'], time.time(), time.time(), QUANTUM-1))
        requests, keys = [], []
        for entry in [row, *candidates]:
            job = open_job(state, entry)
            if job.get('create_time') is None or job.get('digest'):
                continue
            keys.append((reader, group, entry['event']))
            requests.append(rpc.descriptor(dict(job, talker=group), job['kind']))
        if len(requests) > 1:
            try:
                values = client.media_batch(requests)
                cache.update((k, v['resources'][:16]) for k, v in zip(keys, values))
            except rpc.Unavailable:
                pass
            except rpc.RPCError as exc:
                raise reader_error(exc) from None
    return cache.pop(key, None)


def attempt(db, root, args, binding, sync, row, cache=None):
    state, groups = sync(root, args, binding)
    job = open_job(state, row)
    event, expires = row["event"], row["expires"]
    item = dict(binding_id=binding["binding_id"], source_ref=binding["source_ref"], account_ref=state["account_ref"],
                media_kind=job["kind"], media_slot="original", event=event, expires=expires)
    if expires <= time.time():
        return "media_expired", 0

    def lookup():
        header = dict(item, digest=job["digest"])
        result = pairing.request(root, state, "device/relay/media/status", **header)
        return validate(header, result), result["retry_after"]

    if job["digest"]:
        outcome, delay = lookup()
        if outcome != "media_retry" or delay:
            return outcome, delay
        state, groups = sync(root, args, binding)
    group = groups[item["source_ref"]]
    staged = batch_resources(db, state, row, group, cache) if not job['digest'] else None
    data, reason = resolve(root, state["reader"], group, job, staged)
    if reason in ("media_missing", "thumbnail_only"):
        return reason, 0
    state, _ = sync(root, args, binding)
    if expires <= time.time():
        return "media_expired", 0
    if reason:
        report = dict(item, digest=job["digest"] or "0"*64)
        result = pairing.request(root, state, "device/relay/media/reject", **report, reason=reason)
        return validate(report, result), result["retry_after"]
    header = dict(item, parent_message_id=job["parent"])
    digest = mac(state["token"], header)
    digest.update(data)
    if job["digest"] and job["digest"] != digest.hexdigest():
        # A changed resource can never replace a previously submitted payload.
        return "media_missing", 0
    if not job["digest"]:
        job["digest"] = digest.hexdigest()
        with db:
            db.execute("UPDATE relay_media SET ciphertext=? WHERE binding=? AND event=?",
                       (seal(state, row["binding"], event, expires, job), row["binding"], event))
        outcome, delay = lookup()
        if outcome != "media_retry" or delay:
            return outcome, delay
    state, _ = sync(root, args, binding)
    if expires <= time.time():
        return "media_expired", 0
    result = submit(root, state, dict(header, digest=job["digest"]), data)
    return validate(dict(item, digest=job["digest"]), result), result["retry_after"]


BACKOFF = (1, 2, 5, 15, 60)


def next_attempt_at(db):
    # A binding pause or an unfinished text receipt takes precedence.
    return db.execute('''SELECT MIN(MAX(m.resume, COALESCE(p.resume, 0)))
                         FROM relay_media m LEFT JOIN pauses p USING(binding)
                         WHERE m.ready=1 AND NOT EXISTS (
                           SELECT 1 FROM pending t WHERE t.binding=m.binding)''').fetchone()[0]


def step(db, root, args, binding, sync, started, counts, cache=None):
    row = db.execute("""SELECT * FROM relay_media WHERE binding=? AND ready=1 AND attempted<?
        AND resume<=? ORDER BY attempted,rowid LIMIT 1""", (binding["binding_id"], started, time.time())).fetchone()
    if not row:
        return False
    key = row["binding"], row["event"]
    delay = BACKOFF[min(row['tries'], len(BACKOFF) - 1)]
    now = time.time()
    with db:
        db.execute('UPDATE relay_media SET attempted=?,resume=?,tries=tries+1 WHERE binding=? AND event=?',
                   (now, now + delay, *key))
    outcome, remote = attempt(db, root, args, binding, sync, row, cache)
    counts[outcome] += 1
    with db:
        if outcome in ("media_delivered", "media_expired", "media_rejected", "media_corrupt", "media_oversize"):
            db.execute("DELETE FROM relay_media WHERE binding=? AND event=?", key)
        else:
            db.execute("UPDATE relay_media SET resume=? WHERE binding=? AND event=?", (time.time()+max(delay, remote), *key))
    return True
