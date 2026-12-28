"""Process-local read hints. Only a completed scan can arm a quiet period."""

import json
import os
import sys
import time
from pathlib import Path


def stamp(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def fingerprint(path):
    try:
        wal = stamp(Path(str(path) + '-wal'))
    except FileNotFoundError:
        wal = None
    return stamp(path), wal


class PollGuard:
    def __init__(self, interval=300):
        self.interval = interval
        self.config = self.last = None
        self.until = 0
        self.paths = []

    def probe(self, reader, scope):
        if sys.platform != 'darwin' or Path(reader).name != 'rion-wechat-cli':
            return None
        config = Path(
            os.environ.get('RION_WECHAT_READER_CONFIG', '~/.config/rion-wechat-reader/config.json')
        ).expanduser()
        try:
            version = (config, stamp(config))
            if version != self.config or time.monotonic() >= self.until:
                data = json.loads(config.read_text(encoding='utf-8'))
                names = data['message_dbs']
                if not isinstance(names, list) or not names:
                    return None
                paths = [Path(p).expanduser() for p in names]
                for key in ('contact_db', 'session_db'):
                    if data.get(key):
                        paths.append(Path(data[key]).expanduser())
                if stamp(config) != version[1] or not all(p.is_absolute() for p in paths):
                    return None
                self.paths, self.config = paths, version
            return reader, scope, version, tuple(fingerprint(p) for p in self.paths)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return None

    def quiet(self, sample):
        if sample is not None and sample == self.last and time.monotonic() < self.until:
            return True
        self.last = None
        return False

    def commit(self, sample):
        # Remember pre-scan identity, never absorb changes during a scan.
        self.last = sample
        self.until = time.monotonic() + self.interval
