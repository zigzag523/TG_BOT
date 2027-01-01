"""Reconnect не повторяет полный обход истории; отрицательный chat-resolve кэшируется."""
from __future__ import annotations

import asyncio
import unittest

from tests.base import A, B
from core.connections import ClientTransientError
from unittest.mock import AsyncMock, patch
from tests.test_listener import ListenerBase, deal, until


class ListenerReconnectTests(ListenerBase):
    async def test_fresh_history_skips_full_rescan_on_reconnect(self):
        self.ctx[A].scope.update_settings(
            {"sales_sync": {"state": "done", "at": "2026-12-01T12:00:00Z"}}
        )
        self.factory.history["tokA"] = {
            None: {"items": [deal("fresh-skip", "CONFIRMED")], "has_next": False, "end_cursor": None},
        }
        await self.lm.start(self.ctx[A], self.cid[A])
        await asyncio.sleep(0.08)
        self.assertIsNone(self.ctx[A].scope.get_deal_by_playerok_id("fresh-skip"))

    async def test_stale_history_still_resyncs_after_reconnect(self):
        self.ctx[A].scope.update_settings(
            {"sales_sync": {"state": "done", "at": "2026-12-01T00:00:00Z"}}
        )
        self.factory.history["tokA"] = {
            None: {"items": [deal("stale-sync", "CONFIRMED")], "has_next": False, "end_cursor": None},
        }
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_deal_by_playerok_id("stale-sync") is not None))

    async def test_fresh_reconnect_catches_paid_without_replaying_mutations(self):
        scope = self.ctx[A].scope
        scope.update_settings({"sales_sync": {"state": "done", "at": self.now.isoformat()}})
        self.factory.history["tokA"] = {None: {
            "items": [dict(deal("missed-paid", "PAID"), paid_at="2026-12-01T11:55:00Z"),
                      deal("unverified-paid", "PAID"), deal("old-sent", "SENT")],
            "has_next": False, "end_cursor": None}}
        self.factory.runs["tokA"] = [[ClientTransientError("socket lost")], []]
        self.lm.customer_delivery = AsyncMock()
        self.lm.auto_replies = AsyncMock()
        self.lm.plugin_manager = AsyncMock()
        self.lm.notifier = AsyncMock()
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: scope.get_settings().get("sales_recent_observation") is not None))
        self.assertTrue(await until(lambda: not self.factory.runs["tokA"]))
        paid = scope.get_deal_by_playerok_id("missed-paid")
        self.assertEqual((paid.status, paid.paid_at, paid.paid_at_verified), ("PAID", "2026-12-01T11:55:00Z", True))
        unknown = scope.get_deal_by_playerok_id("unverified-paid")
        self.assertIsNone(unknown.paid_at)
        self.assertFalse(unknown.paid_at_verified)
        self.assertIsNone(scope.get_deal_by_playerok_id("old-sent"))
        marker = scope.get_settings()["sales_recent_observation"]
        self.assertEqual((marker["scope"], marker["pages"], marker["observed"], marker["unknown_paid_at"]),
                         ("recent_paid_observation_only", 1, 2, 1))
        self.assertIsNone(self.ctx[B].scope.get_settings().get("sales_recent_observation"))
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.auto_replies.handle_paid.assert_not_awaited()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()
        self.lm.notifier.on_deal.assert_not_awaited()

    async def test_periodic_healthy_socket_catches_new_missed_paid(self):
        scope = self.ctx[A].scope
        scope.update_settings({"sales_sync": {"state": "done", "at": self.now.isoformat()}})
        with patch("playerok.listener.RECENT_PAID_EVERY", 0.03):
            await self.lm.start(self.ctx[A], self.cid[A])
            self.assertTrue(await until(lambda: scope.get_settings().get("sales_recent_observation") is not None))
            self.factory.history["tokA"] = {None: {"items": [
                dict(deal("healthy-missed", "PAID"), paid_at="2026-12-01T11:59:00Z")],
                "has_next": False, "end_cursor": None}}
            self.assertTrue(await until(lambda: scope.get_deal_by_playerok_id("healthy-missed") is not None))
            self.assertFalse(self.lm._tasks[self.cid[A]][1].done())
            await self.lm.stop_connection(self.cid[A])

    async def test_stop_when_recent_page_completes_does_not_lose_cancellation(self):
        ctx, cid = self.ctx[A], self.cid[A]
        ctx.scope.update_settings({"sales_sync": {"state": "done", "at": self.now.isoformat()}})
        client = await self.mgr.get_client(ctx, cid)
        stopping = asyncio.get_running_loop().create_future()

        async def last_page(**kwargs):
            # Stop in the same event-loop turn in which the page becomes ready.
            stopping.set_result(asyncio.create_task(self.lm.stop_connection(cid)))
            return {"items": [], "has_next": False}

        client.list_my_deals = last_page
        self.assertTrue(await self.lm.start(ctx, cid))
        listener = self.lm._tasks[cid][1]
        async with asyncio.timeout(5):
            stop = await stopping
        try:
            done, _ = await asyncio.wait({stop}, timeout=2)
            self.assertIn(stop, done, "listener shutdown stuck after recent page returned")
            await stop
            self.assertTrue(listener.done())
        finally:
            if not stop.done():
                stop.cancel()
                await asyncio.gather(stop, return_exceptions=True)

    async def test_recent_observation_is_bounded_and_continues_without_losing_head(self):
        scope = self.ctx[A].scope
        client = await self.mgr.get_client(self.ctx[A], self.cid[A])
        self.factory.history["tokA"] = {
            None: {"items": [deal("head", "PAID")], "has_next": True, "end_cursor": "p2"},
            "p2": {"items": [deal("second", "PAID")], "has_next": True, "end_cursor": "p3"},
            "p3": {"items": [deal("third", "PAID")], "has_next": True, "end_cursor": "p4"},
            "p4": {"items": [deal("fourth", "PAID")], "has_next": False, "end_cursor": None},
        }
        client.list_my_deals = AsyncMock(wraps=client.list_my_deals)
        resume = await self.lm._sync_recent_paid(self.ctx[A], client, self.cid[A])
        self.assertEqual((client.list_my_deals.await_count, resume), (3, "p4"))
        self.assertIsNone(scope.get_deal_by_playerok_id("fourth"))
        self.assertEqual(scope.get_settings()["sales_recent_observation"]["state"], "partial")
        self.factory.history["tokA"][None]["items"].append(deal("new-head", "PAID"))
        resume = await self.lm._sync_recent_paid(self.ctx[A], client, self.cid[A], resume)
        self.assertIsNone(resume)
        self.assertIsNotNone(scope.get_deal_by_playerok_id("fourth"))
        self.assertIsNotNone(scope.get_deal_by_playerok_id("new-head"))
        self.assertEqual(len(scope.list_deals()), 5)

    async def test_stale_client_after_read_cannot_record_paid_or_watermark(self):
        scope = self.ctx[A].scope
        client = await self.mgr.get_client(self.ctx[A], self.cid[A])
        entered, release = asyncio.Event(), asyncio.Event()

        async def stale_page(**kwargs):
            entered.set()
            await release.wait()
            return {"items": [deal("wrong-generation", "PAID")], "has_next": False}

        client.list_my_deals = stale_page
        sync = asyncio.create_task(self.lm._sync_recent_paid(self.ctx[A], client, self.cid[A]))
        await entered.wait()
        await self.mgr.verify_and_save(self.ctx[A], "tokA", self.cid[A])
        release.set()
        await sync
        self.assertIsNone(scope.get_deal_by_playerok_id("wrong-generation"))
        self.assertIsNone(scope.get_settings().get("sales_recent_observation"))

    async def test_missing_chat_id_is_cached_negatively(self):
        class Client:
            def __init__(self):
                self.calls = 0

            async def list_chats(self, cursor, first):
                self.calls += 1
                return {"items": [], "has_next": False, "end_cursor": None}

        client = Client()
        payload = {"id": "no-chat-deal", "buyer_id": "buyer-1"}
        self.assertIsNone(await self.lm._resolve_chat(self.ctx[A], client, payload))
        self.assertIsNone(await self.lm._resolve_chat(self.ctx[A], client, payload))
        self.assertEqual(client.calls, 1)


if __name__ == "__main__":
    unittest.main()
