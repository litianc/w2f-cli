"""Wait on worker hints and local SQLite commits, independently of source scans."""

import math
import os
import select
import sys
import threading
import time


class QueueWake(threading.Event):
    def __init__(self, store=None):
        super().__init__()
        # Keep the local WAL inode alive without holding a read transaction.
        self.db = store.connect() if store else None
        self.version = self.db.execute('PRAGMA data_version').fetchone()[0] if self.db else None
        self.queue = None
        self.notify = self.windows = None
        self.files = []
        self.lock = threading.Lock()
        if store:
            self.arm(store.path, str(store.path) + '-wal')

    def arm(self, *paths):
        # Relay calls this under its device lock, before reading the earliest
        # deadline. No SQLite connection survives the lock release.
        if sys.platform != 'darwin':
            if self.db is not None:
                self._arm_portable(paths)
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

    def _arm_portable(self, paths):
        # Observe only the queue DB/WAL. The relay has no persistent DB handle
        # and retains its own cross-process wakeup mechanism.
        if sys.platform.startswith('linux'):
            import ctypes
            libc = ctypes.CDLL(None)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd < 0:
                return
            for path in paths:
                if libc.inotify_add_watch(fd, os.fsencode(path), 2) < 0:  # IN_MODIFY
                    os.close(fd)
                    return
            self.notify = fd
            self.r, self.w = os.pipe()
            self.files.extend([fd, self.r, self.w])
            os.set_blocking(self.w, False)
        elif sys.platform == 'win32':
            import win32event
            import win32file
            import win32con
            import pywintypes
            try:
                changes = win32file.FindFirstChangeNotification(
                    str(os.path.dirname(os.path.abspath(paths[0]))), False,
                    win32con.FILE_NOTIFY_CHANGE_LAST_WRITE | win32con.FILE_NOTIFY_CHANGE_SIZE)
                self.windows = (changes, win32event.CreateEvent(None, False, False, None))
            except pywintypes.error:
                return

    def set(self):
        super().set()
        with self.lock:
            if self.windows:
                import win32event
                win32event.SetEvent(self.windows[1])
            if self.queue or self.notify is not None:
                try:
                    os.write(self.w, b'x')
                except BlockingIOError:
                    pass

    def wait_change(self, timeout):
        if self.is_set():
            return False
        timeout = None if timeout == math.inf else max(0, timeout)
        if self.queue:
            events = self.queue.control([], 3, timeout)
            if any(e.ident == self.r for e in events):
                os.read(self.r, 4096)
            return any(e.ident != self.r for e in events)
        if self.db is None:
            self.wait(timeout)
            return False
        if self.notify is not None:
            ready, _, _ = select.select([self.notify, self.r], [], [], timeout)
            for fd in ready:
                os.read(fd, 65536)
            return self.notify in ready
        if self.windows:
            return self._wait_windows(timeout)
        # Only unsupported systems or failed native watches need a bounded
        # control check. Never turn an infinite wait into a poll.
        self.wait(None if timeout is None else min(.5, timeout))
        return self._committed()

    def _committed(self):
        previous = self.version
        self.version = self.db.execute('PRAGMA data_version').fetchone()[0]
        return self.version != previous

    def _wait_windows(self, timeout):
        import win32event
        import win32file
        deadline = math.inf if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            remaining = max(0, deadline - time.monotonic())
            ms = win32event.INFINITE if math.isinf(remaining) else min(0xfffffffe, math.ceil(remaining * 1000))
            if win32event.WaitForMultipleObjects(self.windows, False, ms) != win32event.WAIT_OBJECT_0:
                return self._committed()
            # Directory notifications can precede the SQLite commit, or
            # concern an unrelated file. Rearm before reading data_version.
            # Coalesce a WAL burst once, then block on the same deadline.
            win32file.FindNextChangeNotification(self.windows[0])
            if self._committed():
                return True
            self.wait(min(.05, max(0, deadline - time.monotonic())))
            if self._committed():
                return True
            if time.monotonic() >= deadline:
                return False
        return False

    def _close_queue(self):
        if self.queue:
            self.queue.close()
            self.queue = None
        if self.windows:
            import win32file
            win32file.FindCloseChangeNotification(self.windows[0])
            self.windows[1].Close()
            self.windows = None
        self.notify = None
        for fd in self.files:
            os.close(fd)
        self.files.clear()

    def close(self):
        with self.lock:
            self._close_queue()
        if self.db:
            self.db.close()
