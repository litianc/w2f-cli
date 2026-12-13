"""Thread-safe SQLite-backed psycopg compatibility shim for isolated cloud unit/E2E tests."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
import threading
import time
import uuid

from psycopg.types.json import Jsonb

from cloud.store import Store

_BOOL_COLS = frozenset({
    'singleton', 'enabled', 'delivery_enabled', 'user_enabled', 'removed',
    'secret_configured', 'revoked', 'unexpired', 'active', 'owned', 'archived',
    'thumbnail_only',
})
_JSON_COLS = frozenset({
    'message', 'checks', 'payload', 'member_open_ids', 'member_contact_ids',
    'missing_scopes', 'members_result', 'target_check',
})
_LOCK_REGISTRY_GUARD = threading.Lock()
_LOCK_REGISTRY: dict[tuple[str, int], threading.RLock] = {}


def _get_advisory_lock(db_key: str, lock_id: int) -> threading.RLock:
    with _LOCK_REGISTRY_GUARD:
        lock = _LOCK_REGISTRY.get((db_key, lock_id))
        if lock is None:
            lock = threading.RLock()
            _LOCK_REGISTRY[(db_key, lock_id)] = lock
        return lock


def _split_statements(sql: str) -> list[str]:
    parts = []
    buf = []
    in_quote = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            if in_quote and i + 1 < len(sql) and sql[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            in_quote = not in_quote
            buf.append(ch)
        elif ch == ';' and not in_quote:
            stmt = ''.join(buf).strip()
            if stmt:
                parts.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = ''.join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _translate_ddl(stmt: str) -> str:
    stmt = re.sub(r'::jsonb\b', '', stmt)
    stmt = re.sub(r'\bGENERATED ALWAYS AS IDENTITY PRIMARY KEY\b', 'PRIMARY KEY AUTOINCREMENT', stmt)
    stmt = re.sub(r'\bbigint\b', 'INTEGER', stmt)
    stmt = re.sub(r'\buuid\b', 'TEXT', stmt)
    stmt = re.sub(r'\bboolean\b', 'INTEGER', stmt)
    stmt = re.sub(r'\btimestamptz\b', 'TEXT', stmt)
    stmt = re.sub(r'\bjsonb\b', 'TEXT', stmt)
    stmt = re.sub(r'\bdouble precision\b', 'REAL', stmt)
    stmt = re.sub(r'\bDEFAULT true\b', 'DEFAULT 1', stmt)
    stmt = re.sub(r'\bDEFAULT false\b', 'DEFAULT 0', stmt)
    stmt = re.sub(r'\bDEFAULT (?:now|clock_timestamp)\(\)', 'DEFAULT (w2f_now())', stmt)
    return stmt


def _translate_dml(sql: str) -> str:
    sql = sql.replace("now()+interval '24 hours'", 'w2f_future_hours(24)')
    sql = re.sub(r'extract\s*\(\s*epoch\s+FROM\s+clock_timestamp\(\)\s*\)', 'w2f_epoch()', sql, flags=re.IGNORECASE)
    sql = re.sub(r'\b(?:now|clock_timestamp)\(\)', 'w2f_now()', sql)
    sql = re.sub(r'\bto_regclass\(', 'w2f_regclass(', sql)
    sql = re.sub(r'\bUPDATE\s+([A-Za-z0-9_]+)\s+([A-Za-z_][A-Za-z0-9_]*)\s+SET\b', r'UPDATE \1 AS \2 SET', sql)
    sql = re.sub(r'::jsonb\b', '', sql)
    sql = sql.replace('%s', '?')
    return sql


def _adapt_param(val):
    if isinstance(val, Jsonb):
        return json.dumps(val.obj, ensure_ascii=False, separators=(',', ':'))
    if isinstance(val, uuid.UUID):
        return str(val)
    if isinstance(val, bool):
        return 1 if val else 0
    return val


def _convert_row(description, row):
    if row is None:
        return None
    out = {}
    for idx, col in enumerate(description):
        name = col[0]
        val = row[idx]
        if name in _BOOL_COLS and val is not None:
            val = bool(val)
        elif name in _JSON_COLS and isinstance(val, str):
            val = json.loads(val)
        out[name] = val
    return out


class _Cursor:
    def __init__(self, description, rows):
        self.description = description
        self._rows = rows
        self._idx = 0

    def fetchone(self):
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self):
        rest = self._rows[self._idx:]
        self._idx = len(self._rows)
        return rest

    def __iter__(self):
        return iter(self.fetchall())


class _CompatConnection:
    def __init__(self, db_path: str, db_lock: threading.RLock):
        self.db_path = db_path
        self._db_lock = db_lock
        self._conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None, check_same_thread=False)
        self._conn.execute('PRAGMA foreign_keys = ON')
        self._conn.execute('PRAGMA busy_timeout = 30000')
        self._conn.create_function('w2f_now', 0, lambda: datetime.now(timezone.utc).isoformat())
        self._conn.create_function(
            'w2f_future_hours', 1,
            lambda h: (datetime.now(timezone.utc) + timedelta(hours=h)).isoformat(),
        )
        self._conn.create_function('w2f_epoch', 0, lambda: time.time())
        self._conn.create_function('w2f_regclass', 1, self._regclass)
        self._autocommit = False
        self._in_tx = False
        self._advisory_locks: list[threading.RLock] = []
        self._sp_seq = 0

    def _regclass(self, name: str):
        table = name.split('.', 1)[-1]
        cur = self._conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
        row = cur.fetchone()
        return name if row else None

    @property
    def autocommit(self):
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: bool):
        self._autocommit = bool(value)

    @contextmanager
    def transaction(self):
        if self._in_tx:
            self._sp_seq += 1
            sp = f'sp_{self._sp_seq}'
            self._conn.execute(f'SAVEPOINT {sp}')
            try:
                yield self
                self._conn.execute(f'RELEASE SAVEPOINT {sp}')
            except BaseException:
                self._conn.execute(f'ROLLBACK TO SAVEPOINT {sp}')
                self._conn.execute(f'RELEASE SAVEPOINT {sp}')
                raise
        else:
            self._conn.execute('BEGIN IMMEDIATE')
            self._in_tx = True
            try:
                yield self
                self._conn.execute('COMMIT')
                self._in_tx = False
            except BaseException:
                if self._in_tx:
                    self._conn.execute('ROLLBACK')
                    self._in_tx = False
                raise

    def _acquire_advisory(self, lock_id: int, blocking: bool) -> bool:
        lock = _get_advisory_lock(self.db_path, int(lock_id))
        acquired = lock.acquire(blocking=blocking)
        if acquired:
            self._advisory_locks.append(lock)
        return acquired

    def execute(self, sql: str, params=()):
        stripped = sql.strip()
        if stripped.startswith('SELECT pg_advisory_xact_lock('):
            self._acquire_advisory(params[0], blocking=True)
            with self._db_lock:
                if not self._autocommit and not self._in_tx:
                    self._conn.execute('BEGIN IMMEDIATE')
                    self._in_tx = True
            return _Cursor([('pg_advisory_xact_lock',)], [{'pg_advisory_xact_lock': ''}])
        if stripped.startswith('SELECT pg_try_advisory_lock('):
            ok = self._acquire_advisory(params[0], blocking=False)
            return _Cursor([('locked',)], [{'locked': ok}])

        with self._db_lock:
            if not params and (stripped.startswith('CREATE ') or stripped.startswith('ALTER ') or ';' in stripped):
                if not self._autocommit and not self._in_tx:
                    self._conn.execute('BEGIN IMMEDIATE')
                    self._in_tx = True
                for stmt in _split_statements(sql):
                    self._conn.execute(_translate_ddl(stmt))
                return _Cursor(None, [])

            if not self._autocommit and not self._in_tx:
                # Start an implicit transaction matching psycopg's default autocommit=False.
                upper = stripped.lstrip().upper()
                is_write = not upper.startswith('SELECT ')
                self._conn.execute('BEGIN IMMEDIATE' if is_write else 'BEGIN')
                self._in_tx = True

            translated = _translate_dml(sql)
            adapted = tuple(_adapt_param(p) for p in (params or ()))
            cur = self._conn.execute(translated, adapted)
            desc = cur.description
            rows = [_convert_row(desc, r) for r in cur.fetchall()] if desc else []
            return _Cursor(desc, rows)

    def commit(self):
        with self._db_lock:
            if self._in_tx:
                self._conn.execute('COMMIT')
                self._in_tx = False

    def rollback(self):
        with self._db_lock:
            if self._in_tx:
                self._conn.execute('ROLLBACK')
                self._in_tx = False

    def close(self):
        try:
            self._conn.close()
        finally:
            while self._advisory_locks:
                lock = self._advisory_locks.pop()
                lock.release()


class SqliteBackedStore(Store):
    """Drop-in Store replacement backed by a local SQLite file for isolated tests."""

    def __init__(self, settings, db_path: str):
        super().__init__(settings)
        self.db_path = str(db_path)
        self._db_lock = threading.RLock()

    @contextmanager
    def connection(self, write=False):
        db = _CompatConnection(self.db_path, self._db_lock)
        try:
            if write:
                db.execute('SELECT pg_advisory_xact_lock(%s)', (4004001,))
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
