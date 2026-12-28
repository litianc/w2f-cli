"""Exercise the production admission queue with simulated asynchronous service."""
import asyncio
from collections import Counter
import time
import unittest
from unittest.mock import patch

from cloud.tenant_preflight import retry_after
from cloud.tenant_schedule import Admission, LIMITS, Scope


class Scheduling(unittest.IsolatedAsyncioTestCase):
    async def test_100_bindings_hot_first_20(self):
        gate = Admission()
        active, peaks, turns = Counter(), Counter(), Counter()
        waits, first = [], []
        launch = time.monotonic()

        async def client(index):
            # 10 tenants x 2 apps x 5 bindings. The two apps share targets.
            scope = Scope(str(index//10), str(index//5), str((index//10, index%5)), str(index))
            for _ in range(20 if index < 20 else 3):
                start = time.monotonic()
                async with gate.slot(scope) as admitted:
                    self.assertTrue(admitted)
                    now = time.monotonic()
                    waits.append(now-start)
                    if not turns[index]:
                        first.append(now-launch)
                    turns[index] += 1
                    active.update(scope.keys)
                    for i, key in enumerate(scope.keys):
                        peaks[i] = max(peaks[i], active[key])
                        self.assertLessEqual(active[key], LIMITS[i])
                    await asyncio.sleep(.01)
                    active.subtract(scope.keys)

        await asyncio.gather(*(client(i) for i in range(100)))
        self.assertEqual(len(turns), 100)
        self.assertEqual(sum(turns.values()), 640)
        self.assertEqual(min(turns.values()), 3)
        self.assertFalse(gate.active or gate.waiting)
        self.assertEqual(tuple(peaks[i] for i in range(4)), LIMITS)
        print(f"bindings={len(turns)} turns={sum(turns.values())} first_max_s={max(first):.3f} "
              f"wait_max_s={max(waits):.3f} peaks={tuple(peaks[i] for i in range(4))}", flush=True)

    async def test_full_chat_timeout_and_cancellation_release(self):
        gate = Admission()
        scope = Scope("one", "app", "target", "binding")

        async def blocked():
            async with gate.slot(scope) as admitted:
                return admitted

        with patch("cloud.tenant_schedule.WAIT_SECONDS", .15):
            async with gate.slot(scope):
                waiters = [asyncio.create_task(blocked()) for _ in range(4)]
                await asyncio.sleep(0)
                self.assertEqual(len(gate.waiting), 4)
                self.assertFalse(await blocked())
                waiters[0].cancel()
                async with gate.slot(Scope("two", "other", "healthy", "another")) as ok:
                    self.assertTrue(ok)
                results = await asyncio.gather(*waiters, return_exceptions=True)
                self.assertIsInstance(results[0], asyncio.CancelledError)
                self.assertEqual(results[1:], [False]*3)
        self.assertFalse(gate.active or gate.waiting)

    def test_retry_after_seconds_date_and_invalid(self):
        self.assertEqual(retry_after("7200", 0), 7200)
        self.assertEqual(retry_after("Thu, 01 Jan 1970 00:01:00 GMT", 1.5), 59)
        self.assertEqual(retry_after("0", 0), 1)
        self.assertEqual(retry_after("bad", 0), 5)
