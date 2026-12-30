"""Concurrent Darwin SQLCipher stress test, private sources and durable queue only."""

import argparse
from collections import Counter
from contextlib import closing
import json
import multiprocessing
from pathlib import Path
import random
import secrets
import sqlite3
import sys
import tempfile
import threading
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check_queue(owner, queue):
    # No UNIQUE, upsert or filtering on the sink. Preserve every delivery attempt.
    n, distinct = queue.execute('SELECT COUNT(*), COUNT(DISTINCT id) FROM pending').fetchone()
    committed = owner.execute('SELECT COUNT(*) FROM events').fetchone()[0]
    ordered = queue.execute('SELECT * FROM pending ORDER BY rowid')
    mismatches = sum(row != next(ordered, None) for row in owner.execute('SELECT * FROM events ORDER BY id'))
    return dict(committed=committed, enqueued=n, duplicates=n - distinct,
                missing=max(0, committed - distinct), mismatches=mismatches)


def run(root, rounds, progress):
    import sqlcipher3
    from integrations.snapshot_io import configure, snapshot, SnapshotUnstable

    pragma = 'PRAGMA key="x\'' + secrets.token_hex(32) + '\'"'
    counts = Counter(snapshots=0, fence_retries=0, unstable=0, wal_empty=0, torn=0)
    stopped = threading.Event()
    errors = []
    source = root / 'generated.db'
    scratch = root / 'snap'

    def opening(path):
        db = sqlcipher3.connect(str(path), isolation_level=None, timeout=0)
        db.execute(pragma)
        return db

    def writer():
        rng = random.Random(42)
        modes = ['PASSIVE', 'RESTART', 'TRUNCATE']
        first = modes.copy()
        rng.shuffle(first)
        try:
            with closing(opening(source)) as db:
                db.execute('PRAGMA wal_autocheckpoint=0')
                start = time.monotonic()
                while not stopped.is_set():
                    n = counts['written'] + 1
                    db.execute('BEGIN')
                    db.execute('INSERT INTO events VALUES(?,?)', (n, -n))
                    db.execute('UPDATE seal SET n=?', (n,))
                    db.execute('COMMIT')
                    counts['written'] = n
                    if first or rng.randrange(32) == 0:
                        mode = first.pop() if first else rng.choice(modes)
                        if db.execute('PRAGMA wal_checkpoint(' + mode + ')').fetchone()[0]:
                            raise RuntimeError('busy')
                        counts[mode] += 1
                    stopped.wait(max(0, start + n / 200 - time.monotonic()))
                counts['write_seconds'] = time.monotonic() - start
        except BaseException as exc:
            errors.append(exc)

    with closing(opening(source)) as owner, closing(sqlite3.connect(root / 'queue')) as queue:
        owner.execute('PRAGMA journal_mode=WAL')
        owner.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, expected INTEGER)')
        owner.execute('CREATE TABLE seal(n)')
        owner.execute('INSERT INTO seal VALUES(0)')
        owner.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        queue.execute('PRAGMA journal_mode=WAL')
        queue.execute('PRAGMA synchronous=FULL')
        queue.execute('CREATE TABLE pending(id, expected)')
        queue.execute('CREATE TABLE cursor(n)')
        queue.execute('INSERT INTO cursor VALUES(0)')
        queue.commit()

        def scan():
            cursor = queue.execute('SELECT n FROM cursor').fetchone()[0]
            with snapshot(source, scratch, allow_copy=False, stats=counts) as path:
                opened = time.monotonic()
                if Path(str(path) + '-wal').stat().st_size == 0:
                    counts['wal_empty'] += 1
                with closing(opening(path)) as db:
                    configure(db)
                    seal = db.execute('SELECT n FROM seal').fetchone()[0]
                    high = db.execute('SELECT COALESCE(MAX(id),0) FROM events').fetchone()[0]
                    rows = db.execute('SELECT * FROM events WHERE id>? ORDER BY id', (cursor,)).fetchall()
                    if (seal != high or cursor + len(rows) != high or
                            any(row != (n, -n) for n, row in enumerate(rows, cursor + 1))):
                        counts['torn'] += 1
                        raise AssertionError('torn')
                    if Path(str(path) + '-shm').exists():
                        raise AssertionError('shm')
                if time.monotonic() - opened >= 1:
                    raise TimeoutError
            if rows:
                with queue:
                    queue.executemany('INSERT INTO pending VALUES(?,?)', rows)
                    queue.execute('UPDATE cursor SET n=?', (high,))

        scan()  # deterministic EMPTY coverage, excluded from the concurrent count
        start = time.monotonic()
        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        try:
            while counts['snapshots'] < rounds:
                if errors:
                    raise errors[0]
                try:
                    scan()
                except SnapshotUnstable:
                    counts['unstable'] += 1
                    if counts['unstable'] > 100:
                        raise
                    continue
                counts['snapshots'] += 1
                progress.value = counts['snapshots']
            if rounds < 100:
                stopped.wait(.1)
        finally:
            stopped.set()
            thread.join(5)
        if thread.is_alive() or errors:
            raise RuntimeError('writer_failed')
        scan()  # separate drain, never counted towards the requested load
        counts.update(check_queue(owner, queue))
        rate = counts['written'] / counts['write_seconds']
        ok = (counts['committed'] == counts['written'] == counts['enqueued'] > 0
              and not any(counts[k] for k in ('torn', 'duplicates', 'missing', 'mismatches'))
              and all(counts[k] for k in ('PASSIVE', 'RESTART', 'TRUNCATE', 'wal_empty'))
              and not list(scratch.iterdir()) and rate >= 190)
        return dict(counts, ok=ok, deadlocks=0, target_per_s=200, actual_per_s=round(rate, 3),
                    seconds=round(time.monotonic() - start, 3))


def child(root, rounds, progress, result):
    try:
        result.send(run(root, rounds, progress))
    except Exception as exc:
        result.send(dict(ok=False, error=type(exc).__name__, snapshots=progress.value))


def exercise(rounds):
    # Parent owns cleanup even if a native SQLite call wedges the entire child.
    ctx = multiprocessing.get_context('spawn')
    with tempfile.TemporaryDirectory(prefix='stress-') as tmp:
        read, write = ctx.Pipe(False)
        progress = ctx.RawValue('Q', 0)
        worker = ctx.Process(target=child, args=(Path(tmp), rounds, progress, write))
        worker.start()
        write.close()
        try:
            while worker.is_alive():
                previous = progress.value
                worker.join(15)
                if worker.is_alive() and progress.value == previous:
                    return dict(ok=False, error='stalled', snapshots=previous, deadlocks=1)
            if worker.exitcode:
                return dict(ok=False, error='worker_failed', snapshots=progress.value)
            return read.recv()
        finally:
            if worker.is_alive():
                worker.kill()
            worker.join()
            read.close()


def options(default):
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=('quick', 'full'), default=default)
    parser.add_argument('--rounds', type=int)
    args = parser.parse_args()
    if args.rounds is None:
        args.rounds = 300 if args.mode == 'quick' else 100000
    if args.rounds < 1:
        parser.error('positive --rounds required')
    return args


if __name__ == '__main__':
    args = options('full')
    result = exercise(args.rounds) if sys.platform == 'darwin' else dict(ok=False, skipped='requires Darwin')
    print(json.dumps(dict(result, mode=args.mode, requested=args.rounds)))
    sys.exit(0 if result['ok'] else 1)
