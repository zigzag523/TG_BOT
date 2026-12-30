"""Reconnect не повторяет полный обход истории; отрицательный chat-resolve кэшируется."""
from __future__ import annotations

import asyncio
import unittest

from tests.base import A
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
