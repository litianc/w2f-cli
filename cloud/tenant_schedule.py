"""Admission for v0.5 only. Queue keys and futures, never messages or DB connections."""
import asyncio
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib

import anyio
import psycopg

from cloud.store import StoreError

# One process can serve 100 active bindings without a thread per waiter.
# PostgreSQL session permits enforce the same ceilings across API processes.
LIMITS = (12, 4, 2, 1)  # service, tenant, application, target chat
RATES = (60, 30, 15)  # checks + submissions per second, one second of burst
WAIT_SECONDS = 2
MIGRATION = """
CREATE TABLE access_cooldowns(
    tenant_id uuid NOT NULL REFERENCES access_tenants(id),
    scope text NOT NULL, resume_at timestamptz NOT NULL,
    PRIMARY KEY(tenant_id,scope));
CREATE TABLE access_budgets(
    tenant_id uuid NOT NULL REFERENCES access_tenants(id),
    scope text NOT NULL, refilled_at timestamptz NOT NULL,
    PRIMARY KEY(tenant_id,scope));
CREATE INDEX cooldown_retention ON access_cooldowns(resume_at);
UPDATE access_schema SET version=4;
"""


@dataclass(frozen=True)
class Scope:
    tenant: str
    application: str
    chat: str
    binding: str

    @property
    def keys(self):
        return ("service", "tenant/" + self.tenant, "app/" + self.application, "chat/" + self.chat)

    @classmethod
    def of(cls, app, item):
        chat = hashlib.sha256(app["chat_id"].encode()).hexdigest()
        return cls(str(app["tenant_id"]), str(app["id"]), chat, item["binding_id"])


class Admission:
    """Single ASGI event loop. Rotate by least recently served at each level."""

    def __init__(self):
        self.waiting = {}
        self.active = Counter()
        self.last = OrderedDict()
        self.turn = 0
        self.readers = anyio.CapacityLimiter(8)
        self.read_count = 0

    async def read(self, fn, *args):
        # Separate short DB work from external calls. Queued reads hold no thread.
        if self.read_count >= 256:
            raise StoreError("relay_busy", 503)
        self.read_count += 1
        try:
            return await anyio.to_thread.run_sync(fn, *args, limiter=self.readers)
        finally:
            self.read_count -= 1

    def dispatch(self):
        def priority(scope):
            return tuple(self.last.get(k, 0) for k in (*scope.keys[1:], scope.binding))

        while self.waiting and self.active["service"] < LIMITS[0]:
            eligible = ((f, s) for f, s in self.waiting.items() if not f.done() and
                        all(self.active[k] < cap for k, cap in zip(s.keys, LIMITS)))
            choice = min(eligible, key=lambda pair: priority(pair[1]), default=None)
            if choice is None:
                break
            future, scope = choice
            del self.waiting[future]
            self.active.update(scope.keys)
            self.turn += 1
            for key in (*scope.keys[1:], scope.binding):
                self.last[key] = self.turn
                self.last.move_to_end(key)
            while len(self.last) > 2048:
                self.last.popitem(last=False)
            future.set_result(True)

    @asynccontextmanager
    async def slot(self, scope):
        if (len(self.waiting) >= 256
                or sum(s.tenant == scope.tenant for s in self.waiting.values()) >= 16
                or sum(s.chat == scope.chat for s in self.waiting.values()) >= 4):
            yield False
            return
        future = asyncio.get_running_loop().create_future()
        self.waiting[future] = scope
        self.dispatch()
        try:
            try:
                await asyncio.wait_for(future, WAIT_SECONDS)
            except TimeoutError:
                yield False
            else:
                yield True
        finally:
            self.waiting.pop(future, None)
            if future.done() and not future.cancelled():
                for key in scope.keys:
                    self.active[key] -= 1
                    if not self.active[key]:
                        del self.active[key]
            self.dispatch()


def permits(db, scope):
    # Session locks survive the intent commit but automatically disappear on
    # connection close/crash. Never block for a permit or reuse this connection.
    for key, cap in reversed(list(zip(scope.keys, LIMITS))):
        if not any(db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, %s)) AS ok",
                              ("relay/" + key, n)).fetchone()["ok"] for n in range(cap)):
            return False
    return True


def remaining(db, scope):
    return db.execute("""SELECT ceil(extract(epoch FROM max(resume_at)-clock_timestamp()))::bigint AS seconds
        FROM access_cooldowns WHERE tenant_id=%s AND scope=ANY(%s) AND resume_at>clock_timestamp()""",
        (scope.tenant, ["admin", *scope.keys[1:]])).fetchone()["seconds"] or 0


def pause(db, scope, level, seconds):
    key = scope.keys[{"tenant": 1, "application": 2, "chat": 3}[level]]
    db.execute("""INSERT INTO access_cooldowns VALUES(%s,%s,clock_timestamp()+%s*interval '1 second')
        ON CONFLICT(tenant_id,scope) DO UPDATE SET resume_at=greatest(access_cooldowns.resume_at,excluded.resume_at)""",
        (scope.tenant, key, seconds))


def charge(db, scope):
    # Time at which the bucket will again be full. Charge one interval per
    # request. Roll back every level if any one bucket has no capacity.
    with db.transaction() as tx:
        for key, rate in zip(scope.keys[1:], RATES):
            step = 1 / rate
            if not db.execute("""INSERT INTO access_budgets VALUES(%s,%s,clock_timestamp()+%s*interval '1 second')
                ON CONFLICT(tenant_id,scope) DO UPDATE SET
                refilled_at=greatest(access_budgets.refilled_at,clock_timestamp())+%s*interval '1 second'
                WHERE access_budgets.refilled_at<=clock_timestamp()+(1-%s)*interval '1 second'
                RETURNING 1""", (scope.tenant, key, step, step, step)).fetchone():
                raise psycopg.Rollback(tx)
        return True
    return False
