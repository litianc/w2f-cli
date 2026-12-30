"""Process-local measurements. No telemetry file, source names or message bodies."""

import ctypes
import math
import os
import time
from collections import deque

if __package__:
    from .shard_router import ReadError
else:
    from shard_router import ReadError


def written():
    # Darwin rusage_info_v2: UUID, 16 uint64 counters, disk read and write.
    info = (ctypes.c_uint64 * 20)()
    try:
        if ctypes.CDLL(None).proc_pid_rusage(os.getpid(), 2, ctypes.byref(info)) == 0:
            return info[-1]
    except (AttributeError, OSError):
        pass
    return None


class Meter:
    def __init__(self):
        self.day = time.strftime('%Y-%m-%d')
        self.base = written()
        self.samples = deque(maxlen=2048)

    def record(self, samples):
        if (not isinstance(samples, list) or len(samples) > 1000 or
                any(type(n) not in (int, float) or not 0 <= n <= 1e13 for n in samples)):
            raise ReadError('invalid_params')
        self.samples.extend(samples)
        return True

    def report(self, service):
        today, current = time.strftime('%Y-%m-%d'), written()
        if today != self.day or self.base is None or (current is not None and current < self.base):
            self.day, self.base = today, current
        data = service.stats
        samples = sorted(self.samples)
        reason = service.warning or data.get('snapshot_mode')
        def percentile(p):
            return samples[math.ceil(len(samples) * p) - 1] if samples else None

        return dict(data, warning=service.warning, profile_mode=service.profile_mode,
                    write_scope='proc_pid_rusage 今日进程采样增量，不含 APFS 元数据与 CoW 间接写入',
                    today_write_bytes=current - self.base if current is not None else None,
                    fence_retry_rate=(data['fence_retries'] / data['snapshot_attempts']
                                      if data['snapshot_attempts'] else None),
                    noise_filter_rate=(data['noise_filtered'] / data['watch_scans']
                                       if data['watch_scans'] else None),
                    shards={k: data['classes'].get(k, 0) for k in ('HOT', 'COLD', 'UNCOVERED')},
                    capture_samples=len(samples), capture_p50_ms=percentile(.5), capture_p95_ms=percentile(.95),
                    capture_scope='消息 create_time 至本地队列提交的估计值，含积压',
                    degraded=bool(reason), degraded_reason=reason)
