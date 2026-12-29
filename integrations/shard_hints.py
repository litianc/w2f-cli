"""Advisory per-table schema hints. Never store source paths or message rows."""

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

if __package__:
    from .poll_guard import fingerprint
    from .snapshot_io import private, root_dir
else:
    from poll_guard import fingerprint
    from snapshot_io import private, root_dir


def token(value):
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def identity(path):
    main, wal = fingerprint(Path(path))
    return [list(main), list(wal) if wal else None]


class Hints:
    def __init__(self, db, table):
        self.file = None
        self.before = {}
        self.previous = {}
        self.current = {}
        if sys.platform == 'darwin' and hasattr(db, 'config_path'):
            directory = private(root_dir() / 'schema')
            self.file = directory / (token(str(db.config_path) + ':' + table) + '.json')
            try:
                data = json.loads(self.file.read_text())
                if isinstance(data, dict):
                    self.previous = data
            except (ValueError, FileNotFoundError):
                pass
        else:
            self.previous = getattr(db, '_w2f_schema', {}).get(table, {})
        for path in db.message_dbs:
            self.before[path] = identity(path)

    def excluded(self, path):
        key = token(path)
        if self.previous.get(key) == [self.before[path], False]:
            self.current[key] = self.previous[key]
            return True
        return False

    def record(self, path, present):
        self.current[token(path)] = [self.before[path], present]

    def changed(self, path):
        # Include a previously quiet shard that moved while another was read.
        if not self.current[token(path)][1]:
            return self.before[path] != identity(path)
        return self.previous.get(token(path)) != [self.before[path], True] or self.before[path] != identity(
            path
        )

    def commit(self, db, table):
        if self.current == self.previous:
            return
        if self.file:
            with tempfile.NamedTemporaryFile(mode='w', dir=self.file.parent, delete=False) as out:
                json.dump(self.current, out)
            os.replace(out.name, self.file)
        elif hasattr(db, '__dict__'):
            db.__dict__.setdefault('_w2f_schema', {})[table] = self.current
