"""Проверки прав в фоновых проходах не блокируют event loop.

The worker must run off the loop thread AND the loop must execute its
callback while the synchronous worker waits. This tests the actual offload
contract rather than a machine-load-sensitive millisecond scheduling target.
"""
from __future__ import annotations

import asyncio
from collections import Counter
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.connections import ConnectionManager
from playerok.listener import ListenerManager


class _OffloadProbe:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.loop_thread = threading.get_ident()
        self.calls = []

    def record(self, name):
        worker = threading.get_ident()
        self.calls.append((name, worker))
        if worker == self.loop_thread:
            # Do not deadlock the test's loop on a deliberately inline call.
            # check() will fail the exact thread contract below.
            return
        ack = threading.Event()
        self.loop.call_soon_threadsafe(ack.set)
        if not ack.wait(5):
            raise AssertionError("event loop did not run callback while worker was active")

    def check(self, case, expected):
        case.assertEqual(Counter(name for name, _ in self.calls), Counter(expected))
        case.assertTrue(all(worker != self.loop_thread for _, worker in self.calls),
                        "synchronous permission/repository call ran on the event loop thread")


class _SlowPerms:
    def __init__(self, probe, allow=True):
        self.probe = probe
        self.allow = allow

    def authorize_basic(self, telegram_id):
        self.probe.record("authorize_basic")
        return SimpleNamespace(user_id=telegram_id, scope=SimpleNamespace())

    def has_access(self, user_id):
        self.probe.record("has_access")
        return self.allow


class _Repo:
    def __init__(self, rows, probe):
        self.rows = rows
        self.probe = probe

    def list_retryable_connections(self):
        self.probe.record("list_retryable_connections")
        return self.rows


class _Client:
    async def close(self):
        return None


class EventLoopOffloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_listener_start_all_offloads_sync_permissions(self):
        probe = _OffloadProbe()
        rows = [(i, i, 1000 + i) for i in range(30)]
        lm = ListenerManager(_Repo(rows, probe), SimpleNamespace(), _SlowPerms(probe))
        started = []

        async def fake_start(ctx, connection_id):
            started.append(connection_id)
            return True

        lm.start = fake_start
        self.assertEqual(await lm.start_all(), 30)
        self.assertEqual(started, list(range(30)))
        probe.check(self, {"list_retryable_connections": 1, "authorize_basic": 30, "has_access": 30})

    async def test_connection_sweep_offloads_sync_permissions(self):
        probe = _OffloadProbe()
        cm = object.__new__(ConnectionManager)
        cm._clients = {i: (i, _Client()) for i in range(30)}
        cm._locks = {}
        self.assertEqual(await cm.sweep(_SlowPerms(probe, allow=False)), list(range(30)))
        self.assertEqual(len(cm._clients), 0)
        probe.check(self, {"has_access": 30})

    async def test_probe_rejects_inline_permission_call_negative_control(self):
        probe = _OffloadProbe()
        cm = object.__new__(ConnectionManager)
        cm._clients = {1: (1, _Client())}
        cm._locks = {}

        async def inline(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        # A fake inline implementation closes the client but must fail the
        # offload assertion; the test cannot silently pass a regression.
        with patch("asyncio.to_thread", inline):
            self.assertEqual(await cm.sweep(_SlowPerms(probe, allow=False)), [1])
        with self.assertRaisesRegex(AssertionError, "event loop thread"):
            probe.check(self, {"has_access": 1})


if __name__ == "__main__":
    unittest.main()
