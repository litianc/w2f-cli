"""Serialized message scans. Never use persisted metadata to skip a read."""

import json
import os
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

if __package__:
    from .poll_guard import fingerprint
    from .reader_sync import merge_row
    from .shard_hints import token
else:
    from poll_guard import fingerprint
    from reader_sync import merge_row
    from shard_hints import token


class ReadError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Request:
    talker: str
    after_local_id: int = 0
    through_local_id: int | None = None
    page_after_time: int | None = None
    page_after_local_id: int = 0
    limit: int = 100

    def __post_init__(self):
        if not isinstance(self.talker, str) or not self.talker.strip():
            raise ValueError
        for name, value in vars(self).items():
            if name == 'talker' or (name in ('through_local_id', 'page_after_time') and value is None):
                continue
            if type(value) is not int or not 0 <= value < 2**63:
                raise ValueError
        if self.through_local_id is not None and self.through_local_id < self.after_local_id:
            raise ValueError


@dataclass(frozen=True)
class Route:
    present: bool
    low: int = 0
    high: int = 0


@dataclass
class Shard:
    stamp: tuple
    routes: dict
    audited: float
    kind: str = 'COLD'


@dataclass
class Scan:
    request: Request
    table: str
    latest: int = 0
    anchor: bool = False
    related: set = field(default_factory=set)
    rows: dict = field(default_factory=dict)
    ceiling: int | None = None

    def read(self, conn, route, path, reader, db, drain):
        if not route.present:
            return
        self.related.add(path)
        self.latest = max(self.latest, route.high)
        req = self.request
        if (
            req.after_local_id == 0
            or conn.execute(
                f'SELECT 1 FROM "{self.table}" WHERE local_id=?', (req.after_local_id,)
            ).fetchone()
        ):
            self.anchor = True
        high = self.ceiling if self.ceiling is not None else route.high
        if min(high, route.high) <= req.after_local_id:
            return
        sql = (
            f'SELECT {reader.message_projection(conn, self.table)} FROM "{self.table}" '
            'WHERE local_id > ? AND local_id <= ?'
        )
        values = [req.after_local_id, high]
        if req.page_after_time is not None:
            sql += ' AND (create_time > ? OR (create_time = ? AND local_id > ?))'
            values.extend([req.page_after_time, req.page_after_time, req.page_after_local_id])
        sql += ' ORDER BY create_time,local_id'
        if not drain:
            sql += ' LIMIT ?'
            values.append(max(1, min(req.limit, 500)) + 1)
        names = None
        for row in conn.execute(sql, values):
            if names is None:
                names = {
                    int(r[0]): str(r[1]) for r in conn.execute('SELECT rowid,user_name FROM Name2Id')
                }
            merge_row(reader, db, req.talker, names, row, self.rows)

    def pages(self, contacts, drain):
        req = self.request
        high = self.ceiling if self.ceiling is not None else self.latest
        if not self.related:
            raise ReadError('source_missing')
        if not self.anchor or self.latest < max(req.after_local_id, high):
            raise ReadError('source_gap')
        size = max(1, min(req.limit, 500))
        ordered = sorted(
            self.rows.values(), key=lambda r: (int(r.get('create_time') or 0), int(r['local_id']))
        )
        last = (
            (req.page_after_time, req.page_after_local_id)
            if req.page_after_time is not None else None
        )
        for offset in range(0, max(len(ordered), 1), size):
            rows = ordered[offset : offset + size]
            for item in rows:
                local_id = int(item['local_id'])
                cursor = (int(item.get('create_time') or 0), local_id)
                if not req.after_local_id < local_id <= high or (last is not None and cursor <= last):
                    raise ReadError('source_gap')
                last = cursor
                item['chat'] = contacts.get(req.talker, {}).get('display_name') or req.talker
                sender = item['sender_wxid']
                item['sender'] = contacts.get(sender, {}).get('display_name') or sender
            yield {
                'contract': 'ordered_sync_v1',
                'messages': rows,
                'through_local_id': high,
                'has_more': offset + size < len(ordered),
                'next': {'time': last[0], 'local_id': last[1]} if rows else None,
            }
            if not drain:
                break


class ShardRouter:
    def __init__(self, reader, directory, stats):
        self.reader = reader
        self.file = directory / 'routes.json'
        self.stats = stats
        self.shards = {}
        # A watch probe must never acknowledge changes on behalf of sync.
        self.synced = {}
        try:
            self.persisted = json.loads(self.file.read_text())
        except (FileNotFoundError, ValueError):
            self.persisted = None

    def invalidate(self):
        self.synced.clear()
        self.shards.clear()

    def _publish(self, shards):
        for shard in shards.values():
            if shard.kind != 'UNCOVERED':
                shard.kind = 'COLD' if any(r.present for r in shard.routes.values()) else 'EXCLUDED'
        for talker in {t for s in shards.values() for t in s.routes}:
            eligible = [s for s in shards.values() if t_present(s, talker)]
            if eligible:
                max(eligible, key=lambda s: s.routes[talker].high).kind = 'HOT'
        self.shards = shards
        self.stats['classes'] = dict(Counter(s.kind for s in shards.values()))
        data = {
            token(path): [s.kind, {token(t): r.present for t, r in s.routes.items()}]
            for path, s in shards.items()
        }
        if data != self.persisted:
            out = tempfile.NamedTemporaryFile('w', dir=self.file.parent, delete=False)
            try:
                with out:
                    json.dump(data, out)
                os.replace(out.name, self.file)
            finally:
                Path(out.name).unlink(missing_ok=True)
            self.persisted = data

    def _probe(self, conn, table, previous):
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            return Route(False)
        high = int(conn.execute(f'SELECT MAX(local_id) FROM "{table}"').fetchone()[0] or 0)
        self.stats['max_probes'] += 1
        low = (
            previous.low
            if previous
            else int(conn.execute(f'SELECT MIN(local_id) FROM "{table}"').fetchone()[0] or 0)
        )
        return Route(True, low, high)

    def run(self, db, requests, *, probe=False, drain=False):
        scans = {
            r.talker: Scan(r, self.reader.message_table(r.talker), ceiling=r.through_local_id)
            for r in requests
        }
        paths = db.paths()
        before = {p: fingerprint(p) for p in paths}
        shards = {p: self.shards[p] for p in paths if p in self.shards}

        def visit(path, selected, repeat=False):
            old = shards.get(path)
            stable = old and old.stamp == before[path] and old.kind != 'UNCOVERED'
            known = stable and selected.keys() <= old.routes.keys()
            audit = known and old.kind == 'EXCLUDED' and time.monotonic() - old.audited >= 86400
            if not repeat and known and not audit:
                if old.kind == 'EXCLUDED' or (probe and old.kind == 'COLD'):
                    return
                if old.kind == 'COLD' and all(
                    not t_present(old, t) or old.routes[t].high < scan.request.after_local_id
                    for t, scan in selected.items()
                ):
                    self.stats['pruned'] += 1
                    return
            routes = old.routes.copy() if stable and not repeat else {}
            try:
                with db.snapshot_shard(path, drain=drain) as conn:
                    if old and not stable and not repeat:
                        # A changed shard invalidates every cached range. Retain the
                        # topology of other groups even on a single-group request.
                        for t in old.routes.keys() - selected.keys():
                            routes[t] = self._probe(conn, self.reader.message_table(t), None)
                    for t, scan in selected.items():
                        route = self._probe(conn, scan.table, routes.get(t))
                        if repeat and path in scan.related and not route.present:
                            raise ReadError('source_gap')
                        routes[t] = route
                        if not probe:
                            scan.read(conn, route, path, self.reader, db, drain)
            except ReadError as exc:
                if exc.code == 'shard_uncovered':
                    shards[path] = Shard(before[path], {}, time.monotonic(), 'UNCOVERED')
                    self._publish(shards)
                    self.stats['shard_uncovered'] += 1
                raise
            if not repeat:
                shards[path] = Shard(before[path], routes, time.monotonic())

        for p in paths:
            visit(p, scans)
        if paths != db.paths():
            raise ReadError('snapshot_unstable')
        moved = {p for p in paths if before[p] != fingerprint(p)}
        self._publish(shards)
        if probe:
            return {
                t: max((s.routes[t].high for s in shards.values() if t_present(s, t)), default=0)
                for t in scans
            }

        # Freeze every T *before* taking the first second-pass snapshot.
        repeats = {}
        for t, scan in scans.items():
            related = {p for p in paths if t_present(shards[p], t)}
            # An excluded table may have appeared behind the first read.
            if moved - related:
                raise ReadError('snapshot_unstable')
            changed = {p for p in related if p in moved or self.synced.get((p, t)) != before[p]}
            if len(changed) >= 2:
                scan.ceiling = scan.latest if scan.ceiling is None else scan.ceiling
                scan.rows.clear()
                scan.latest, scan.anchor = 0, False
                for p in related:
                    repeats.setdefault(p, {})[t] = scan
        if repeats:
            self.stats['clamps'] += 1
            for p, selected in repeats.items():
                visit(p, selected, True)
        contacts = db.contact_index() if any(s.rows for s in scans.values()) else {}
        pages = [list(s.pages(contacts, drain)) for s in scans.values()]
        if paths != db.paths():
            raise ReadError('snapshot_unstable')
        for p in paths:
            for t in scans:
                self.synced[p, t] = before[p]
        return pages


def t_present(shard, talker):
    return talker in shard.routes and shard.routes[talker].present
