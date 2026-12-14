from __future__ import annotations

import asyncio
import unittest

from core.scheduler import PeriodicScheduler


class TestPeriodicScheduler(unittest.TestCase):
    def test_rejects_non_finite_intervals(self):
        scheduler = PeriodicScheduler()
        async def job():
            return None
        for interval in (float("nan"), float("inf"), float("-inf"), 0, -1):
            with self.subTest(interval=interval):
                with self.assertRaises(ValueError):
                    scheduler.add(f"job-{len(scheduler._jobs)}", interval, job)

    def test_stop_waits_for_active_callback_to_finish(self):
        async def scenario():
            scheduler = PeriodicScheduler()
            started = asyncio.Event()
            release = asyncio.Event()
            finished = asyncio.Event()

            async def job():
                started.set()
                await release.wait()
                finished.set()

            scheduler.add("trade", 60, job, run_immediately=True)
            scheduler.start()
            await asyncio.wait_for(started.wait(), timeout=1)
            stopping = asyncio.create_task(scheduler.stop(grace_seconds=1))
            await asyncio.sleep(0)
            self.assertFalse(stopping.done())
            release.set()
            await asyncio.wait_for(stopping, timeout=1)
            self.assertTrue(finished.is_set())

        asyncio.run(scenario())

    def test_stop_during_initial_delay_returns_immediately(self):
        async def scenario():
            scheduler = PeriodicScheduler()
            called = asyncio.Event()
            scheduler.add("delayed", 3600, lambda: _mark(called))
            scheduler.start()
            await asyncio.sleep(0)
            await asyncio.wait_for(scheduler.stop(grace_seconds=0.1), timeout=0.5)
            self.assertFalse(called.is_set())

        async def _mark(event):
            event.set()

        asyncio.run(scenario())

    def test_callback_error_logs_safe_message_and_source_location(self):
        async def scenario():
            scheduler = PeriodicScheduler()

            async def broken_job():
                raise AttributeError("'NoneType' object has no attribute 'backup'")

            scheduler.add("db_backup", 3600, broken_job, run_immediately=True)
            with self.assertLogs("core.scheduler", level="ERROR") as captured:
                scheduler.start()
                await asyncio.sleep(0.02)
                await scheduler.stop(grace_seconds=0.1)

            output = "\n".join(captured.output)
            self.assertIn("db_backup", output)
            self.assertIn("AttributeError", output)
            self.assertIn("backup", output)
            self.assertIn("test_scheduler.py:", output)

        asyncio.run(scenario())

    def test_stop_cancels_callback_after_grace_period(self):
        async def scenario():
            scheduler = PeriodicScheduler()
            started = asyncio.Event()
            cancelled = asyncio.Event()

            async def job():
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            scheduler.add("stuck", 60, job, run_immediately=True)
            scheduler.start()
            await asyncio.wait_for(started.wait(), timeout=1)
            await asyncio.wait_for(scheduler.stop(grace_seconds=0.01), timeout=1)
            self.assertTrue(cancelled.is_set())

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
