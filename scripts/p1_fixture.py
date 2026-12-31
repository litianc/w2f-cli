"""Disposable SQLCipher engine for Darwin gates. Never load the real reader."""

from contextlib import closing, contextmanager, ExitStack
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace

import sqlcipher3


def engine_for(root, keys):
    config = root / 'fixture'
    return SimpleNamespace(
        DatabaseSet=lambda _: SimpleNamespace(
            config_path=config, keys_path=config, message_dbs=[root / 'db' / 'a.db'],
            self_username='', contact_index=dict, key_spec_for=lambda p: keys.get(p.name),
            validated_key_spec=lambda spec, _: spec),
        resolve_username=lambda _, name: name,
        sqlcipher_driver=lambda: (sqlcipher3, None), json_safe=lambda v: v,
        message_table=lambda _: 'Msg_probe', message_projection=lambda *_: '*',
        decode_message_content=lambda row: row['body'], visible_message_content=lambda v, *_: v,
        time_iso=str, message_kind=lambda *_: 'text',
    )


def open_cipher(path, key):
    db = sqlcipher3.connect(str(path), isolation_level=None)
    db.execute(f"""PRAGMA key="x'{key}'" """)
    return db


def enqueue(queue, rows):
    if rows:
        with queue:
            queue.executemany('INSERT INTO pending VALUES(?,?)',
                              [(r['local_id'], r['text']) for r in rows])


class Fixture(ExitStack):
    def __init__(self):
        super().__init__()
        self.root = Path(self.enter_context(tempfile.TemporaryDirectory(prefix='p1-'))).resolve()
        self.runtime = self.root / 'r'
        self.config = self.root / 'fixture'
        self.keys = {}
        self.engine = engine_for(self.root, self.keys)

    def __enter__(self):
        try:
            self.config.touch()
            self.runtime.mkdir(mode=0o700)
            (self.root / 'db').mkdir()
            self.source = self.root / 'db' / 'a.db'
            self.writer = self.add('a.db')
            self.queue = self.enter_context(closing(sqlite3.connect(self.root / 'queue')))
            self.queue.execute('PRAGMA journal_mode=WAL')
            self.queue.execute('PRAGMA synchronous=FULL')
            self.queue.execute('CREATE TABLE pending(id, text)')
            return self
        except BaseException:
            self.close()
            raise

    def add(self, name):
        key = os.urandom(32).hex()
        self.keys[name] = dict(key=key)
        db = self.enter_context(closing(open_cipher(self.root / 'db' / name, key)))
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA wal_autocheckpoint=0')
        db.execute('CREATE TABLE Name2Id(user_name)')
        db.execute('CREATE TABLE Msg_probe(local_id INTEGER PRIMARY KEY, create_time INTEGER, '
                   'server_id TEXT, local_type INTEGER, body TEXT)')
        db.execute('CREATE TABLE Msg_noise(n)')
        return db

    def service(self):
        from integrations import readerd
        obj = readerd.Service(self.engine, self.config, self.runtime)
        self.callback(obj.invalidate)
        return obj


def insert(db, n, at=None):
    db.execute('INSERT INTO Msg_probe VALUES(?,?,?,1,?)',
               (n, n if at is None else at, str(n), 'sample-' + str(n)))


def child():
    """Private test subprocess. The fixture key only travels through stdin."""
    import argparse
    import json
    import sys
    from integrations import reader_sync, readerd, snapshot_io

    root, keys = json.loads(sys.stdin.readline())
    root = Path(root)
    engine = engine_for(root, keys)
    config = root / 'fixture'
    if sys.argv[1:] == ['serve']:
        readerd.serve(engine, config, root / 'r')
        return
    parser = argparse.ArgumentParser()
    reader_sync.register(parser.add_subparsers(dest='command'))
    args = parser.parse_args()
    if args.command != 'sync-page' or args.talker != 'probe':
        raise ValueError

    @contextmanager
    def connect(source):
        with snapshot_io.snapshot(source, root / 'cli', allow_copy=False) as copy:
            with closing(open_cipher(copy, keys[source.name]['key'])) as db:
                db.row_factory = sqlcipher3.Row
                snapshot_io.configure(db)
                yield db

    db = engine.DatabaseSet(config)
    db.connect = connect
    print(json.dumps(dict(ok=True, data=reader_sync.read_page(engine, db, args))))


if __name__ == '__main__':
    child()
