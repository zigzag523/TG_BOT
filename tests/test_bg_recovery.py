"""Фоновое восстановление не блокирует запуск и ограничено по времени/параллельности."""
from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.bg_recovery import recover_connections
from core.permissions import AccessDenied, Feature


class _Perms:
    def authorize(self, telegram_id, feature, audit=False):
        if telegram_id == 404:
            raise AccessDenied("no_access", "Нет доступа.")
        return SimpleNamespace(user_id=telegram_id, enabled_features=(feature,),
                               for_connection=lambda cid: SimpleNamespace(
                                   user_id=telegram_id, enabled_features=(feature,), connection_id=cid))


class _Repo:
    def __init__(self, rows):
        self.rows = rows

    def list_retryable_connections(self):
        return self.rows


class _Manager:
    def __init__(self, delay=0.0, fail=()):
        self.delay, self.fail = delay, set(fail)
        self.started = 0
        self.active = 0
        self.peak = 0

    async def get_client(self, ctx, connection_id):
        self.started += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            if connection_id in self.fail:
                raise RuntimeError("upstream")
            return object()
        finally:
            self.active -= 1


class _Recovery:
    def __init__(self, status="ok"):
        self.status = status
        self.calls = []

    async def recover(self, ctx, client, *, startup=False):
        self.calls.append((ctx.connection_id, startup))
        return {"status": self.status, "errors": []}


class BackgroundRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_recreation_alone_does_not_acquire_client(self):
        manager, recovery = _Manager(), _Recovery()
        count = await recover_connections(_Repo([(1, 1, 1001)]), _Perms(), manager, recovery,
                                          startup=True, features=(Feature.RECREATE_ITEMS,))
        self.assertEqual((count, manager.started, recovery.calls), (0, 0, []))

    async def test_deadline_cancels_remaining_connections_and_bounds_parallelism(self):
        rows = [(i, i, 1000 + i) for i in range(6)]
        manager = _Manager(delay=1.0)
        recovery = _Recovery()
        started = asyncio.get_running_loop().time()
        count = await recover_connections(
            _Repo(rows), _Perms(), manager, recovery, startup=True,
            concurrency=2, deadline_seconds=0.05,
        )
        elapsed = asyncio.get_running_loop().time() - started
        self.assertLess(elapsed, 0.5)
        self.assertEqual(count, 0)
        self.assertLessEqual(manager.peak, 2)
        self.assertGreaterEqual(manager.started, 2)
        # Отменённые задачи не должны продолжать работу после возврата.
        self.assertEqual(manager.active, 0)

    async def test_only_authorized_connections_are_recovered(self):
        rows = [(1, 1, 1001), (2, 2, 404), (3, 3, 1003)]
        manager = _Manager()
        recovery = _Recovery()
        count = await recover_connections(_Repo(rows), _Perms(), manager, recovery, deadline_seconds=1.0)
        self.assertEqual(count, 2)
        self.assertEqual(sorted(call[0] for call in recovery.calls), [1, 3])

    async def test_busy_and_failed_connections_do_not_stop_others(self):
        rows = [(1, 1, 1001), (2, 2, 1002), (3, 3, 1003)]
        manager = _Manager(fail={2})
        recovery = _Recovery()
        count = await recover_connections(_Repo(rows), _Perms(), manager, recovery, deadline_seconds=1.0)
        self.assertEqual(count, 2)
        self.assertEqual(sorted(call[0] for call in recovery.calls), [1, 3])

    async def test_startup_recovery_is_scheduled_in_background_before_polling(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("startup_recovered = await recovery_once", source)
        self.assertIn('asyncio.create_task(\n        recovery_once(startup=True, deadline_seconds=60.0)', source)
        self.assertLess(source.index("startup-recovery"), source.index("await dp.start_polling"))


if __name__ == "__main__":
    unittest.main()
