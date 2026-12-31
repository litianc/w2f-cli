"""Read-only rion reader extension: complete, chronological, bounded pages.

Installed next to rion_wechat_reader.py by scripts/install_reader_sync.py.
No keys, credentials or machine-specific configuration are shipped here.
"""
if __package__:
    from .shard_hints import Hints
else:
    from shard_hints import Hints

import sys
import json
import time
from pathlib import Path
from contextlib import closing, contextmanager


def register(sub):
    file = sub.add_parser('file-resource', help='Locate one exact ordinary file attachment')
    file.add_argument('--talker', required=True)
    file.add_argument('--local-id', type=int, required=True)
    file.add_argument('--server-id', type=int, required=True)
    file.add_argument('--create-time', type=int, required=True)
    file.add_argument('--pending-file-metadata', help='Prior type-74 filename, size, digest and sender for completion validation')
    forward = sub.add_parser('forward-resource', help='Locate one exact merged-forward image, video or file')
    forward.add_argument('--talker', required=True)
    forward.add_argument('--local-id', type=int, required=True)
    forward.add_argument('--server-id', type=int, required=True)
    forward.add_argument('--create-time', type=int, required=True)
    forward.add_argument('--indexed-only', action='store_true')
    forward.add_argument('--item-path', required=True)
    watch = sub.add_parser('watch-changes', help='Emit DB/WAL change hints without reading chat contents')
    watch.add_argument('--poll-interval', type=float, default=1)
    watch.add_argument('--profile-mode', choices=('balanced', 'eco', 'fast'), default='balanced')
    watch.add_argument('--interval', type=float)
    image = sub.add_parser('image-resource', help='Locate one exact local image attachment')
    image.add_argument('--talker', required=True)
    image.add_argument('--local-id', type=int, required=True)
    image.add_argument('--server-id', type=int, default=0)
    image.add_argument('--create-time', type=int, required=True)
    voice = sub.add_parser('voice-resource', help='Read one exact local voice resource')
    voice.add_argument('--talker', required=True)
    voice.add_argument('--local-id', type=int, required=True)
    voice.add_argument('--server-id', type=int, default=0)
    voice.add_argument('--create-time', type=int, required=True)
    p = sub.add_parser('sync-page', help='Read a complete ordered synchronization page')
    p.add_argument('--talker', required=True)
    p.add_argument('--after-local-id', type=int, default=0)
    p.add_argument('--through-local-id', type=int)
    p.add_argument('--page-after-time', type=int)
    p.add_argument('--page-after-local-id', type=int, default=0)
    p.add_argument('--limit', type=int, default=100)


@contextmanager
def connection(db, source):
    # Current reader supplies a context manager; older integrations return a
    # bare SQLite connection whose own context manager does not close it.
    handle = db.connect(source)
    with (closing(handle) if hasattr(handle, 'execute') else handle) as conn:
        yield conn


def read_page(reader, db, args):
    username = reader.resolve_username(db, args.talker)
    table = reader.message_table(username)
    hints = Hints(db, table)
    sources = [path for path in db.message_dbs if not hints.excluded(path)]
    related = []
    high = args.through_local_id
    latest, result, anchor_exists = _scan(reader, db, args, username, table, sources, hints, related, high)
    if not related:
        raise reader.ReaderError('源群消息表不存在，不能把不可读当作没有新消息', 'source_missing')
    if high is None:
        high = latest
    # Never publish rows from an interleaved first pass. Freeze T before
    # reopening *any* shard, and validate the anchor again on the final pass.
    if len(related) > 1 and sum(hints.changed(p) for p in related) >= 2:
        latest, result, anchor_exists = _scan(reader, db, args, username, table, related, hints, None, high)
    limit = max(1, min(500, args.limit))
    if latest < args.after_local_id or high > latest or not anchor_exists:
        raise reader.ReaderError('源游标锚点缺失或历史被重置；保留游标，需检查本机历史', 'source_gap')
    ordered = sorted(result.values(), key=lambda r: (int(r.get('create_time') or 0), int(r['local_id'])))
    rows = ordered[:limit]
    if rows:
        contacts = db.contact_index()
        for item in rows:
            item['chat'] = contacts.get(username, {}).get('display_name') or username
            item['sender'] = contacts.get(item['sender_wxid'], {}).get('display_name') or item['sender_wxid']
    if any(hints.changed(path) for path in db.message_dbs if path not in related):
        raise reader.ReaderError('分片结构发生变化，请重试', 'snapshot_unstable')
    hints.commit(db, table)
    return {'contract': 'ordered_sync_v1', 'messages': rows, 'through_local_id': high,
            'has_more': len(ordered) > limit,
            'next': {'time': int(rows[-1].get('create_time') or 0), 'local_id': int(rows[-1]['local_id'])} if rows else None}


def _scan(reader, db, args, username, table, sources, hints, related, ceiling):
    latest, anchor_exists = 0, args.after_local_id == 0
    limit = max(1, min(500, args.limit))
    result = {}
    for source in sources:
        with connection(db, source) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                if related is None:
                    raise reader.ReaderError('源分片发生变化', 'source_gap')
                hints.record(source, False)
                continue
            if related is not None:
                hints.record(source, True)
                related.append(source)
            shard_high = int(conn.execute(f'SELECT MAX(local_id) FROM "{table}"').fetchone()[0] or 0)
            latest = max(latest,shard_high)
            anchor_exists |= bool(conn.execute(f'SELECT 1 FROM "{table}" WHERE local_id=?', (args.after_local_id,)).fetchone())
            high = shard_high if ceiling is None else ceiling
            clauses, params = ['local_id > ?', 'local_id <= ?'], [args.after_local_id, high]
            if args.page_after_time is not None:
                clauses.append('(create_time > ? OR (create_time = ? AND local_id > ?))')
                params.extend([args.page_after_time, args.page_after_time, args.page_after_local_id])
            sql = f'SELECT {reader.message_projection(conn, table)} FROM "{table}" WHERE ' + ' AND '.join(clauses) + ' ORDER BY create_time ASC,local_id ASC LIMIT ?'
            rows = conn.execute(sql, (*params, limit + 1)).fetchall()
            if not rows:
                continue
            names = {int(r['rowid']): str(r['user_name']) for r in conn.execute('SELECT rowid,user_name FROM Name2Id')}
            for r in rows:
                merge_row(reader, db, username, names, r, result)
    return latest, result, anchor_exists


def merge_row(reader, db, username, names, r, result):
    """Common P0/daemon decoding and cross-shard identity check."""
    item = dict(r)
    sender = names.get(int(item.get('real_sender_id') or 0), '')
    content = reader.visible_message_content(reader.decode_message_content(item), username, sender)
    local_id = int(item['local_id'])
    if local_id in result and str(result[local_id].get('server_id')) != str(item.get('server_id')):
        raise reader.ReaderError('不同分片出现重复本地 ID；需要重新核对源身份', 'source_collision')
    item.update(talker=username, sender_wxid=sender,
                from_me=bool(db.self_username and sender == db.self_username), text=str(content), content=str(content),
                time=reader.time_iso(item.get('create_time')), kind_name=reader.message_kind(int(item.get('local_type') or 0), str(content)))
    if item["kind_name"] == "forward_chat":
        try:
            from .forward_records import parse_record
        except ImportError:
            from forward_records import parse_record
        item["forward_items"] = parse_record(str(content))
    result[local_id] = item


def source_signature(db):
    """Only file metadata, never decrypted chat content or a delivery cursor."""
    signature=[]
    for source in db.message_dbs:
        for path in (Path(source),Path(str(source)+'-wal')):
            try:
                stat=path.stat();signature.append((str(path),stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns))
            except FileNotFoundError:
                signature.append((str(path),None))
    return tuple(signature)


def vnode_changes(db, args):
    if __package__:
        from .kqueue_watch import Epochs, VNodes
    else:
        from kqueue_watch import Epochs, VNodes
    state = Epochs(time.monotonic(), getattr(args, 'profile_mode', 'balanced'),
                   getattr(args, 'interval', None))
    paths = [Path(p) for p in db.message_dbs]
    with closing(VNodes()) as nodes:
        nodes.bind(paths)
        previous = source_signature(db)
        print(json.dumps({'change': True}), flush=True)
        while True:
            now = time.monotonic()
            due = state.reconcile
            if state.first is not None:
                quiet, maximum = state.window
                due = min(due, state.last + quiet, state.first + maximum)
            events, rebind = nodes.poll(max(0, due - now))
            now = time.monotonic()
            full, _, woke = state.check(now, time.time())
            if rebind or full:
                nodes.bind(paths)
            if events or rebind or full:
                sample = source_signature(db)
                state.large = any(len(v) == 5 and v[3] > 64 * 1024**2 for v in sample[1::2])
                if events or woke or rebind or previous != sample:
                    state.dirty(now)
                previous = sample
            if woke or state.due(now):
                state.start()
                print(json.dumps({'change': True}), flush=True)


def watch_changes(db,args):
    if sys.platform == 'darwin':
        try:
            return vnode_changes(db, args)
        except (AttributeError, OSError):
            pass
    previous=None
    while True:
        current=source_signature(db)
        if current!=previous:
            print(json.dumps({'change':True}),flush=True)
            previous=current
        time.sleep(max(.25,float(args.poll_interval)))
