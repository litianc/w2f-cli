"""Darwin vnode hints. Only a successful MAX probe may notify subscribers."""

import os
import select
import time
from pathlib import Path

if __package__:
    from .poll_guard import fingerprint
else:
    from poll_guard import fingerprint


# quiet, maximum, noise cap, active and idle reconciliation intervals
PROFILES = {
    'balanced': (.3, 1, 3, 30, 300),
    'eco': (1, 3, 10, 300, 300),
    'fast': (.2, .5, 3, 30, 30),
}


class Epochs:
    def __init__(self, now, profile_mode='balanced', interval=None):
        quiet, maximum, self.cap, self.active, self.idle = PROFILES[profile_mode]
        self.normal = quiet, maximum
        if interval is not None:
            if not 0 < interval <= 86400:
                raise ValueError('invalid_interval')
            self.active = self.idle = interval
        self.dirty_epoch = self.scan_epoch = self.noise = 0
        self.first = self.last = None
        self.large = False
        self.interval = self.active
        self.reconcile = now + self.interval
        self.guard = now + 2
        self.clock = time.time() - now

    def dirty(self, now):
        if self.first is None:
            self.first = now
        self.last = now
        self.dirty_epoch += 1
        self.interval = self.active
        self.reconcile = min(self.reconcile, now + self.active)

    @property
    def window(self):
        if self.large:
            if self.noise >= 5 and self.cap > 5:
                return self.cap, self.cap
            return 3, 5
        if self.noise >= 5:
            seconds = self.cap if self.cap > 3 else min(self.cap, self.noise - 3)
            return seconds, seconds
        return self.normal

    def due(self, now):
        quiet, maximum = self.window
        return self.first is not None and now >= min(self.last + quiet, self.first + maximum)

    def start(self):
        self.scan_epoch = self.dirty_epoch
        self.first = self.last = None

    def finish(self, growth):
        self.noise = 0 if growth else self.noise + 1
        # Queued writes retain their own first/last for due(), even when
        # sustained noise or a large WAL rules out an immediate tail scan.
        return self.dirty_epoch != self.scan_epoch and (
            growth or (self.noise < 5 and not self.large)
        )

    def check(self, now, wall):
        woke = abs(wall - now - self.clock) > 2
        self.clock = wall - now
        full = woke or now >= self.reconcile
        active = now >= self.guard and self.last_event_recent(now)
        if full:
            self.interval = min(self.idle, self.interval * 2)
            self.reconcile = now + self.interval
        if full or active:
            self.guard = now + 2
        return full, active, woke

    def last_event_recent(self, now):
        return self.interval == self.active and now < self.reconcile


class VNodes:
    def __init__(self):
        self.queue = select.kqueue()
        self.fds = {}
        self.flags = (
            select.KQ_NOTE_WRITE
            | select.KQ_NOTE_EXTEND
            | select.KQ_NOTE_DELETE
            | select.KQ_NOTE_RENAME
            | select.KQ_NOTE_ATTRIB
        )

    def close(self):
        for fd in self.fds:
            os.close(fd)
        self.fds.clear()
        self.queue.close()

    def bind(self, paths):
        # Bind directories first so creations during file registration queue up.
        for fd in self.fds:
            os.close(fd)
        self.fds.clear()
        dirs = {p.parent for p in paths}
        for path in [*dirs, *paths, *(Path(str(p) + '-wal') for p in paths)]:
            try:
                fd = os.open(path, os.O_EVTONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            self.fds[fd] = None if path in dirs else path
            self.queue.control(
                [
                    select.kevent(
                        fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                        fflags=self.flags,
                    )
                ],
                0,
                0,
            )

    def poll(self, timeout):
        events = self.queue.control([], max(1, len(self.fds)), timeout)
        rebind = any(
            self.fds.get(e.ident) is None
            or e.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME)
            or e.flags & select.KQ_EV_ERROR
            for e in events
        )
        return [self.fds.get(e.ident) for e in events], rebind


class Watch:
    """One listener and one shared probe across all active connections."""

    def __init__(self, service):
        self.service = service
        self.stats = service.stats
        self.state = Epochs(time.monotonic(), getattr(service, 'profile_mode', 'balanced'),
                            getattr(service, 'interval', None))
        self.nodes = VNodes()
        self.sample = {}
        self.version = None

    def reconcile(self, rebind=False, force=False):
        with self.service.lock:
            version, paths = self.service.sources()
        current = {p: fingerprint(p) for p in paths}
        if (
            rebind
            or self.sample.keys() != current.keys()
            or any(
                tuple(x[:2] if x else None for x in stamp)
                != tuple(x[:2] if x else None for x in self.sample[p])
                for p, stamp in current.items()
            )
        ):
            self.nodes.bind(paths)
            force = True
            self.stats['rebinds'] += 1
        if force or self.version != version or self.sample != current:
            self.state.dirty(time.monotonic())
        self.version, self.sample = version, current
        self.state.large = self.service.wal_stats(current)

    def collect(self, timeout):
        events, rebind = self.nodes.poll(timeout)
        now = time.monotonic()
        full, active, woke = self.state.check(now, time.time())
        if events:
            self.stats['vnode_events'] += len(events)
            self.state.dirty(now)
        if rebind or full or self.version is None:
            self.reconcile(rebind, woke)
        elif events or active:
            # Ordinary appends need only their own stat, not directory discovery.
            paths = {p if p in self.sample else Path(str(p)[:-4]) for p in events}
            if active:
                with self.service.lock:
                    paths.update(p for p, s in self.service.router.shards.items() if s.kind == 'HOT')
            for path in paths:
                current = fingerprint(path)
                previous = self.sample.get(path)
                if previous != current:
                    if previous is None or any(
                        (a and a[:2]) != (b and b[:2]) for a, b in zip(previous, current)
                    ):
                        self.reconcile(True)
                        break
                    self.state.dirty(now)
                    self.sample[path] = current
            self.state.large = self.service.wal_stats(self.sample)
        return woke

    def run(self):
        try:
            while not self.service.stop.is_set():
                try:
                    woke = self.collect(0.05)
                    if not woke and not self.state.due(time.monotonic()):
                        continue
                    # At most one immediate follow-up, even under constant growth.
                    for tail in (False, True):
                        if self.service.stop.is_set():
                            break
                        if tail:
                            self.stats['tail_scans'] += 1
                        self.state.start()
                        growth = self.service.notify()
                        if growth is None:
                            break
                        self.stats['watch_scans'] = self.stats.get('watch_scans', 0) + 1
                        if not growth:
                            self.stats['noise_filtered'] += 1
                        # Drain kernel events queued while the scan held the lock.
                        self.collect(0)
                        if not self.state.finish(growth):
                            break
                except Exception as exc:
                    self.service.watch_error(exc)
                    self.version = None
                    self.service.stop.wait(1)
        finally:
            self.nodes.close()
