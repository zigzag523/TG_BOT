"""Автоподтверждение не опрашивает Playerok, когда выключено, и соблюдает backoff."""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.permissions import Feature
from database.models import Plan
from modules.auto_confirm import AutoConfirm
from playerok.listener import ListenerManager
from tests.base import A
from tests.test_bot_service import ServiceBase


class _Client:
    def __init__(self):
        self.get_deal_calls = 0

    async def get_deal(self, deal_id):
        self.get_deal_calls += 1
        return {"id": deal_id, "direction": "OUT", "status": "SENT", "item_id": "it-1"}


class _NoPlugins:
    async def is_kosell_mapped(self, *args, **kwargs):
        return False


class AutoConfirmPollingTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA, 30)
        self.ctx = self.perms.authorize_basic(A)
        self.cid = self.ctx.scope.add_connection("tok", 5).id
        self.ctx.scope.set_connection_status(self.cid, "active", "acc")
        self.scope = self.ctx.for_connection(self.cid).scope
        self.client = _Client()

    async def _run_loop_once(self, iterations=3):
        import playerok.listener as listener_module
        original = listener_module.AUTO_CONFIRM_RECOVERY_EVERY
        listener_module.AUTO_CONFIRM_RECOVERY_EVERY = 0.01
        try:
            connections = SimpleNamespace(
                is_current_client=lambda ctx, client: ctx.scope.connection_id == self.cid and client is self.client,
            )
            lm = ListenerManager(self.repo, connections, self.perms,
                                 auto_confirm=AutoConfirm(), plugin_manager=_NoPlugins())
            task = asyncio.create_task(lm._auto_confirm_recovery_loop(self.ctx, self.client, self.cid))
            await asyncio.sleep(0.01 * iterations + 0.01)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return lm
        finally:
            listener_module.AUTO_CONFIRM_RECOVERY_EVERY = original

    async def test_review_poll_does_not_dispatch_provider_from_historical_marker(self):
        self.scope.update_settings({"auto_confirm_enabled": True})
        self.scope.record_deal("d", "SENT", "Товар", 100, item_id="it-1")
        self.scope.claim_event("auto_confirm_delivery_verified", "d")
        self.assertTrue(self.scope.list_auto_confirm_candidates(20))
        connections = SimpleNamespace(is_current_client=lambda ctx, client: client is self.client)
        plugin = AsyncMock()
        plugin.is_kosell_mapped.return_value = True
        review = AutoConfirm()
        review.recover_pending = AsyncMock(side_effect=asyncio.CancelledError)
        lm = ListenerManager(self.repo, connections, self.perms, auto_confirm=review, plugin_manager=plugin)
        with patch("playerok.listener.AUTO_CONFIRM_RECOVERY_EVERY", 0):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(lm._auto_confirm_recovery_loop(self.ctx, self.client, self.cid), 3)
        review.recover_pending.assert_awaited_once()
        plugin.is_kosell_mapped.assert_not_awaited()
        plugin.kosell_auto_fulfill.assert_not_awaited()
        self.assertEqual(self.client.get_deal_calls, 0)

    async def test_disabled_auto_confirm_makes_zero_upstream_calls(self):
        self.scope.update_settings({"auto_confirm_enabled": False})
        for index in range(5):
            self.scope.record_deal(f"d{index}", "PAID", "Товар", 100, item_id="it-1")
            with self.db.tx() as conn:
                conn.execute("UPDATE deals SET status='SENT', category='active' WHERE playerok_deal_id=?",
                             (f"d{index}",))
        await self._run_loop_once()
        self.assertEqual(self.client.get_deal_calls, 0)

    async def test_enabled_auto_confirm_uses_backoff_for_unsent_deals(self):
        self.scope.update_settings({"auto_confirm_enabled": True})
        lm = ListenerManager(self.repo, SimpleNamespace(), self.perms,
                             auto_confirm=AutoConfirm(), plugin_manager=_NoPlugins())
        lm._clock = lambda: 1000.0
        self.assertTrue(lm._auto_confirm_allowed(1, "d1"))
        lm._auto_confirm_mark(1, "d1", retry=True)
        self.assertFalse(lm._auto_confirm_allowed(1, "d1"))
        first_delay = lm._auto_confirm_backoff[(1, "d1")][0] - 1000.0
        lm._auto_confirm_mark(1, "d1", retry=True)
        second_delay = lm._auto_confirm_backoff[(1, "d1")][0] - 1000.0
        self.assertGreater(second_delay, first_delay)
        lm._auto_confirm_mark(1, "d1", retry=False)
        self.assertTrue(lm._auto_confirm_allowed(1, "d1"))

        # После истечения паузы сделка снова опрашивается.
        lm2 = ListenerManager(self.repo, SimpleNamespace(), self.perms,
                              auto_confirm=AutoConfirm(), plugin_manager=_NoPlugins())
        lm2._clock = lambda: 1000.0
        lm2._auto_confirm_mark(1, "d2", retry=True)
        lm2._clock = lambda: 2000.0
        self.assertTrue(lm2._auto_confirm_allowed(1, "d2"))


if __name__ == "__main__":
    unittest.main()
