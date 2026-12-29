"""Opt-in macOS stress check. Only generated SQLCipher files in a private directory."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import random
import secrets
import sys
import tempfile
import threading
import time


def exercise(rounds):
    import sqlcipher3
    from integrations.snapshot_io import configure, snapshot, SnapshotUnstable

    pragma = 'PRAGMA key="x\'' + secrets.token_hex(32) + '\'"'
    counts = Counter()
    stopped = threading.Event()
    errors = []

    def opening(path):
        db = sqlcipher3.connect(str(path), isolation_level=None)
        db.execute(pragma)
        return db

    with tempfile.TemporaryDirectory(prefix='w2f-synthetic-') as tmp:
        source = Path(tmp) / 'generated.db'
        root = Path(tmp) / 'snap'
        with closing(opening(source)) as owner:
            owner.execute('PRAGMA journal_mode=WAL')
            owner.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, expected INTEGER)')

            def writer():
                rng = random.Random(42)
                try:
                    with closing(opening(source)) as db:
                        db.execute('PRAGMA wal_autocheckpoint=0')
                        next_row = time.monotonic()
                        while not stopped.is_set():
                            n = counts['written'] + 1
                            db.execute('INSERT INTO events VALUES(?,?)', (n, -n))
                            counts['written'] = n
                            if rng.randrange(32) == 0:
                                mode = rng.choice(('PASSIVE', 'RESTART', 'TRUNCATE'))
                                db.execute('PRAGMA wal_checkpoint(' + mode + ')').fetchone()
                                counts[mode] += 1
                            next_row += 0.005
                            stopped.wait(max(0, next_row - time.monotonic()))
                except BaseException as exc:
                    errors.append(exc)

            def scan():
                with snapshot(source, root, allow_copy=False) as path:
                    with closing(opening(path)) as db:
                        configure(db)
                        rows = db.execute(
                            'SELECT * FROM events WHERE id>? ORDER BY id', (counts['accepted'],)
                        ).fetchall()
                        if Path(str(path) + '-shm').exists():
                            raise AssertionError('unexpected shm')
                for row in rows:
                    n = counts['accepted'] + 1
                    if row != (n, -n):
                        raise AssertionError('gap, duplicate or invalid row')
                    counts['accepted'] = n
                counts['snapshots'] += 1

            start = time.monotonic()
            thread = threading.Thread(target=writer)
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
                    if counts['snapshots'] and counts['snapshots'] % 10000 == 0:
                        print(json.dumps(counts), flush=True)
            finally:
                stopped.set()
                thread.join()
            if errors:
                raise errors[0]
            scan()  # drain after the writer has stopped
            if not counts['written'] or counts['accepted'] != counts['written'] or list(root.iterdir()):
                raise AssertionError('incomplete drain or leaked clone')
            return dict(counts, seconds=round(time.monotonic() - start, 2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rounds', type=int, default=100000)
    args = parser.parse_args()
    if sys.platform != 'darwin' or args.rounds < 1:
        parser.error('Requires macOS and positive --rounds')
    print(json.dumps(exercise(args.rounds)))
