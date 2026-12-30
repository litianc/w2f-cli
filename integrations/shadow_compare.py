"""Read-only paired scans. Only allowlisted diagnostics cross the reporting boundary."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import math
import os
import statistics
import subprocess
import time

from .readerd_client import Client


PAGE_FIELDS = ('contract', 'through_local_id', 'has_more', 'next', 'messages')
ROW_FIELDS = ('talker', 'local_id', 'create_time', 'server_id', 'sender_wxid', 'sender',
              'local_type', 'kind_name', 'text', 'content', 'from_me', 'forward_items', 'article')
MAX_ID = 2**63


class Difference(Exception):
    def __init__(self, fields):
        self.fields = Counter(fields)


def check(condition, field):
    if not condition:
        raise Difference([field])


def number(n):
    return type(n) is int and 0 <= n < MAX_ID


def same(a, b):
    # JSON equality with type sensitivity, including true vs 1 in nested data.
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


def compare(left, right):
    check(isinstance(left, dict) and isinstance(right, dict), 'page')
    errors = []
    for field in (left.keys() | right.keys()) - {'messages'}:
        if field not in left or field not in right or not same(left[field], right[field]):
            errors.append(field if field in PAGE_FIELDS or field == 'talker' else 'other_page')
    a, b = left.get('messages'), right.get('messages')
    check(isinstance(a, list) and isinstance(b, list), 'messages')
    if len(a) != len(b):
        errors.append('length')
    for x, y in zip(a, b):
        check(isinstance(x, dict) and isinstance(y, dict), 'row')
        for field in x.keys() | y.keys():
            if field not in x or field not in y or not same(x[field], y[field]):
                errors.append(field if field in ROW_FIELDS else 'other_row')
    if errors:
        raise Difference(errors)


def paired_scan(pool, daemon, cli, talker, base, limit, accept):
    params = dict(talker=talker, after_local_id=base, limit=limit)
    previous = None
    seen = set()
    for _ in range(10000):
        left = pool.submit(daemon, **params)
        right = pool.submit(cli, **params)
        page = left.result()
        compare(page, right.result())
        check(page.get('contract') == 'ordered_sync_v1', 'contract')
        check(page.get('talker', talker) == talker, 'talker')
        high = page.get('through_local_id')
        check(number(high) and high >= base and high == params.get('through_local_id', high),
              'through_local_id')
        check(type(page.get('has_more')) is bool, 'has_more')
        rows = page['messages']
        check(len(rows) <= limit and (rows or not previous and not page['has_more']), 'length')
        for row in rows:
            check(row.get('talker') == talker, 'talker')
            n, at = row.get('local_id'), row.get('create_time')
            check(number(n) and base < n <= high and n not in seen, 'local_id')
            check(number(at), 'create_time')
            check(previous is None or previous < (at, n), 'order')
            for key in ('sender_wxid', 'sender', 'kind_name', 'text'):
                check(isinstance(row.get(key), str), key)
            check(type(row.get('local_type')) is int, 'local_type')
            check('server_id' in row and type(row['server_id']) in (int, str, type(None)), 'server_id')
            previous = at, n
            seen.add(n)
        anchor = dict(time=previous[0], local_id=previous[1]) if rows else None
        check('next' in page and (same(page['next'], anchor)
              or (page['next'] is None and not page['has_more'])), 'next')
        if not page['has_more']:
            check(high == base or high in seen, 'missing_high')
            accept(rows)
            return high
        accept(rows)
        params.update(through_local_id=high, page_after_time=previous[0], page_after_local_id=previous[1])
    raise Difference(['page_limit'])


class Peer(Client):
    """Pin every Darwin connection to the same peer. Never enter Client.page fallback."""

    process = None

    @contextmanager
    def connect(self):
        import psutil
        with super().connect() as channel:
            pid = channel[0].getsockopt(0, 2)  # Darwin sys/un.h SOL_LOCAL, LOCAL_PEERPID
            if pid <= 0 or pid == os.getpid():
                raise RuntimeError
            if self.process is None:
                self.process = psutil.Process(pid)
            if self.process.pid != pid or not self.process.is_running():
                raise RuntimeError
            yield channel

    def read(self, **params):
        with self.connect() as channel:
            self._require(channel, 'io_stats_v1')
            return self._call(channel, 'sync.page', params)


def p0(command, env, payload=None, **params):
    args = [*command, 'sync-page']
    for key, value in params.items():
        args.extend(['--' + key.replace('_', '-'), str(value)])
    proc = subprocess.run(args, env=env, input=payload or b'', stdout=subprocess.PIPE,
                          cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if payload else None,
                          stderr=subprocess.DEVNULL, timeout=12)
    data = json.loads(proc.stdout)
    if proc.returncode or data['ok'] is not True:
        raise RuntimeError
    return data['data']


def sustained(medians):
    if len(medians) < 6:
        return None
    return all(a < b for a, b in zip(medians[-6:], medians[-5:]))


class Report:
    def __init__(self, live):
        self.live = live
        self.start = time.monotonic()
        self.rounds = self.pages = self.messages = self.targets_without_samples = 0
        self.errors = Counter()
        self.current = self.peak = None
        self.hourly = []
        self.hour_samples = []
        self.times = []
        self.stats = self.initial = None

    def sample(self, client):
        data = client.call('stats.io')
        if data.get('degraded') is not False:
            raise RuntimeError
        current = tuple(data.get(k, 0) for k in ('snapshots', 'watch_scans', 'noise_filtered'))
        if not all(number(n) for n in current) or current[2] > current[1]:
            raise ValueError
        if self.initial is None:
            self.initial = current
        diff = tuple(n - base for n, base in zip(current, self.initial))
        if any(n < old for n, old in zip(diff, self.stats or (0, 0, 0))) or diff[2] > diff[1]:
            raise ValueError
        self.stats = diff
        self.current = client.process.memory_info().rss
        if self.current <= 0:
            raise ValueError
        self.peak = max(self.peak or 0, self.current)
        hour = int((time.monotonic() - self.start) // 3600)
        if hour > len(self.hourly):
            if hour != len(self.hourly) + 1 or len(self.hour_samples) < 2:
                raise RuntimeError
            self.hourly.append(statistics.median(self.hour_samples))
            self.hour_samples.clear()
        self.hour_samples.append(self.current)
        if self.peak > 200_000_000 or sustained(self.hourly):
            raise MemoryError

    def summary(self, status):
        elapsed = time.monotonic() - self.start
        samples = sorted(self.times)
        p50, p95 = [samples[math.ceil(len(samples) * p) - 1] if samples else None for p in (.5, .95)]
        snapshots, scans, filtered = self.stats or (None, None, None)
        growth = sustained(self.hourly)
        measured = not self.live and bool(samples)
        latency_ok = (p50 <= 1.5 and p95 <= 3.5) if measured else None
        complete = (status == 'complete' and self.rounds > 0 and self.messages > 0 and samples
                    and not self.targets_without_samples and snapshots and self.peak
                    and self.peak <= 200_000_000 and not self.errors)
        ok = bool(complete and ((elapsed >= 72 * 3600 and growth is False) if self.live else latency_ok))
        return dict(status=status, mode='live' if self.live else 'synthetic', comparison_ok=ok,
                    seconds=elapsed, rounds=self.rounds, pages=self.pages, messages=self.messages,
                    targets_without_samples=self.targets_without_samples,
                    differences=sum(self.errors.values()), fields=dict(self.errors),
                    rss_bytes=self.current, peak_rss_bytes=self.peak, sustained_growth=growth,
                    completed_hours=len(self.hourly), growth_rule='six strictly increasing hourly medians',
                    snapshots=snapshots, noise_filter_rate=filtered / scans if scans else None,
                    latency_source=('commit_to_fixture_queue' if measured else
                                    'create_time_estimate' if samples else 'unavailable'),
                    samples=len(samples), p50_s=p50, p95_s=p95, measured_latency_ok=latency_ok)


def run(report, peer, cli, cursors, fixture=None):
    missing = set(cursors)
    report.targets_without_samples = len(missing)
    next_report = report.start + 60

    def accept(rows):
        nonlocal next_report
        report.pages += 1
        if rows:
            missing.discard(rows[0]['talker'])
            report.targets_without_samples = len(missing)
        report.messages += len(rows)
        if fixture is not None:
            from scripts.p1_fixture import enqueue
            enqueue(fixture.queue, rows)
            report.times.extend(time.monotonic() - commits[r['local_id']] for r in rows)
        else:
            observed = time.time()
            report.times.extend(observed - r['create_time'] for r in rows if 0 < r['create_time'] <= observed)

        if time.monotonic() >= next_report:
            report.sample(peer)
            print(json.dumps(report.summary('running')), flush=True)
            next_report = time.monotonic() + 60

    report.sample(peer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        while True:
            if fixture is not None:
                from scripts.p1_fixture import insert
                commits = {}
                base = cursors['probe']
                for n, at in ((1, 2), (2, 1), (3, 2)):
                    insert(fixture.writer, base + n, at)
                    commits[base + n] = time.monotonic()
            for talker, cursor in cursors.items():
                cursors[talker] = paired_scan(pool, peer.read, cli, talker, cursor,
                                              100 if report.live else 1, accept)
            report.rounds += 1
            report.sample(peer)
            now = time.monotonic()
            if fixture is not None:
                print(json.dumps(report.summary('running')), flush=True)
                if report.rounds == 3:
                    expected = [(base + n,) for base in (0, 3, 6) for n in (2, 1, 3)]
                    check(list(fixture.queue.execute('SELECT id FROM pending ORDER BY rowid')) == expected,
                          'queue')
                    return
            elif now - report.start >= 72 * 3600:
                return
            else:
                time.sleep(1)
