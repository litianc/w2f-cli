"""Real kqueue, balanced profile, encrypted noise and durable target delivery."""

import queue
import threading
import time

from scripts.p1_fixture import Fixture, enqueue, insert
from integrations.kqueue_watch import Watch


def noise(mode):
    period, first, duration = (60, 15, 180) if mode == 'full' else (12, 10, 30)
    schedule = list(range(first, duration - 4, period))
    with Fixture() as f:
        service = f.service()
        events = service.dispatch('watch.subscribe', {'talkers': ['probe']})
        watch = Watch(service)
        watch.reconcile()
        base = service.stats['snapshots']
        thread = threading.Thread(target=watch.run, daemon=True)
        thread.start()
        committed, delays = [], []
        spurious = writes = after = 0
        start = time.monotonic()
        try:
            while True:
                now = time.monotonic() - start
                if now >= duration:
                    break
                if writes / 20 <= now:
                    f.writer.execute('INSERT INTO Msg_noise VALUES(?)', (writes,))
                    writes += 1
                if schedule and now >= schedule[0]:
                    schedule.pop(0)
                    insert(f.writer, len(committed) + 1)
                    committed.append(time.monotonic())
                try:
                    event = events.get(timeout=max(0, start + min(duration, writes / 20) - time.monotonic()))
                except queue.Empty:
                    continue
                if event is not True:
                    raise RuntimeError('watch_failed')
                rows = service.dispatch('sync.page', dict(talker='probe', after_local_id=after))['messages']
                if not rows:
                    spurious += 1
                enqueue(f.queue, rows)
                for row in rows:
                    after = row['local_id']
                    delays.append(time.monotonic() - committed[after - 1])
        finally:
            service.stop.set()
            thread.join(5)
        elapsed = time.monotonic() - start
        snapshots = service.stats['snapshots'] - base
        delivered = list(f.queue.execute('SELECT id FROM pending ORDER BY rowid'))
        expected = [(n + 1,) for n in range(len(committed))]
        # Both profiles have fewer than twenty targets, nearest-rank P95 is max.
        p95 = max(delays, default=None)
        ok = (not thread.is_alive() and not schedule and p95 is not None and p95 <= 4
              and writes >= duration * 20 - 1 and snapshots <= elapsed and not spurious
              and service.stats['vnode_events'] > 0 and service.stats['noise_filtered'] >= 5
              and expected == delivered and not service.warning)
        return dict(ok=ok, mode=mode, target_period_s=period, seconds=elapsed, noise_writes=writes,
                    noise_per_s=writes / elapsed, targets=len(committed), samples=len(delays),
                    missed=len(committed) - len(delivered), spurious=spurious, snapshots=snapshots,
                    snapshots_per_s=snapshots / elapsed, filtered=service.stats['noise_filtered'],
                    vnode_events=service.stats['vnode_events'], latency_s=delays, p95_s=p95,
                    goal_met=p95 is not None and p95 <= 3.5)
