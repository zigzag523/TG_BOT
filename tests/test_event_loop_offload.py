"""Проверки прав в фоновых проходах не блокируют event loop."""
from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace

from core.connections import ConnectionManager
from playerok.listener import ListenerManager


class _SlowPerms:
    def __init__(self, delay=0.005, allow=True):
        self.delay = delay
        self.allow = allow

    def authorize_basic(self, telegram_id):
        time.sleep(self.delay)
        return SimpleNamespace(user_id=telegram_id, scope=SimpleNamespace())

    def has_access(self, user_id):
        time.sleep(self.delay)
        return self.allow


class _Repo:
    def __init__(self, rows):
        self.rows = rows

    def list_retryable_connections(self):
        return self.rows


class _Client:
    async def close(self):
        return None


async def _max_ticker_lag(coro):
    lags = []

    async def ticker():
        while True:
            started = time.perf_counter()
            await asyncio.sleep(0.005)
            lags.append((time.perf_counter() - started - 0.005) * 1000)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.01)
    await coro
    await asyncio.sleep(0.01)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return max(lags) if lags else 0.0


class EventLoopOffloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_listener_start_all_offloads_sync_permissions(self):
        rows = [(i, i, 1000 + i) for i in range(30)]
        lm = ListenerManager(_Repo(rows), SimpleNamespace(), _SlowPerms())
        started = []

        async def fake_start(ctx, connection_id):
            started.append(connection_id)
            return True

        lm.start = fake_start
        lag = await _max_ticker_lag(lm.start_all())
        self.assertEqual(len(started), 30)
        self.assertLess(lag, 30.0)

    async def test_connection_sweep_offloads_sync_permissions(self):
        cm = object.__new__(ConnectionManager)
        cm._clients = {i: (i, _Client()) for i in range(30)}
        cm._locks = {}
        lag = await _max_ticker_lag(cm.sweep(_SlowPerms(allow=False)))
        self.assertEqual(len(cm._clients), 0)
        self.assertLess(lag, 30.0)


if __name__ == "__main__":
    unittest.main()
