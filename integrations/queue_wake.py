"""Wait on worker hints and local SQLite commits, independently of source scans."""

import os
import select
import sys
import threading


class QueueWake(threading.Event):
    def __init__(self, store=None):
        super().__init__()
        # Keep the local WAL inode alive without holding a read transaction.
        self.db = store.connect() if store else None
        self.version = self.db.execute('PRAGMA data_version').fetchone()[0] if self.db else None
        self.queue = None
        self.files = []
        self.lock = threading.Lock()
        if store:
            self.arm(store.path, str(store.path) + '-wal')

    def arm(self, *paths):
        # Relay calls this under its device lock, before reading the earliest
        # deadline. No SQLite connection survives the lock release.
        if sys.platform != 'darwin':
            return
        with self.lock:
            self._close_queue()
            try:
                self.queue = select.kqueue()
                self.r, self.w = os.pipe()
                self.files.extend([self.r, self.w])
                os.set_blocking(self.w, False)
                changes = [select.kevent(self.r, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)]
                for path in paths:
                    fd = os.open(path, os.O_EVTONLY | os.O_NOFOLLOW)
                    self.files.append(fd)
                    changes.append(select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                                                  flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                                                  fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND))
                self.queue.control(changes, 0, 0)
            except OSError:
                self._close_queue()

    def set(self):
        super().set()
        with self.lock:
            if self.queue:
                try:
                    os.write(self.w, b'x')
                except BlockingIOError:
                    pass

    def wait_change(self, timeout):
        if self.is_set():
            return False
        if self.queue:
            events = self.queue.control([], 3, max(0, timeout))
            if any(e.ident == self.r for e in events):
                os.read(self.r, 4096)
            return any(e.ident != self.r for e in events)
        if self.db is None:
            self.wait(max(0, timeout))
            return False
        # Portable control checks still run on systems without kqueue.
        self.wait(min(.5, max(0, timeout)))
        previous = self.version
        self.version = self.db.execute('PRAGMA data_version').fetchone()[0]
        return self.version != previous

    def _close_queue(self):
        if self.queue:
            self.queue.close()
            self.queue = None
        for fd in self.files:
            os.close(fd)
        self.files.clear()

    def close(self):
        with self.lock:
            self._close_queue()
        if self.db:
            self.db.close()
