"""Bounded per-store read slices preserve full-history fairness and honest progress."""
import asyncio
from unittest.mock import patch

from core.connections import ClientTransientError
from database.models import Plan
from playerok.listener import ListenerManager
from tests.base import A, B
from tests.test_listener import ListenerBase, deal


class HistoryFairnessTests(ListenerBase):
    async def test_third_seller_runs_before_large_histories_complete(self):
        third = 1003
        self.users.register(third)
        self.give(third, Plan.START)
        cid = self.connect_test_account(third, "third-shop")
        cctx = self.perms.authorize_basic(third).for_connection(cid)
        entered = {seller: asyncio.Event() for seller in (A, B, third)}
        read_gate = asyncio.Event()
        history_gate = asyncio.Event()
        calls = []

        class Client:
            def __init__(self, seller):
                self.seller = seller

            async def list_my_deals(self, cursor=None, first=20):
                calls.append((self.seller, cursor, first))
                entered[self.seller].set()
                if cursor is None and self.seller != third:
                    await read_gate.wait()
                if cursor is not None:
                    await history_gate.wait()
                return {"items": [deal(f"{self.seller}:{cursor}", "PAID")],
                        "has_next": self.seller != third and cursor is None,
                        "end_cursor": "deep" if cursor is None else None}

        # First two sellers occupy both request slots. Third queues.
        tasks = [asyncio.create_task(self.lm._sync_sales_history(self.ctx[seller], Client(seller)))
                 for seller in (A, B)]
        try:
            await asyncio.wait_for(asyncio.gather(entered[A].wait(), entered[B].wait()), 3)
            tasks.append(asyncio.create_task(self.lm._sync_sales_history(cctx, Client(third))))
            # The third scan reaches the semaphore while the first two are blocked.
            await asyncio.sleep(0.05)
            self.assertFalse(entered[third].is_set())
            read_gate.set()
            await asyncio.wait_for(entered[third].wait(), 3)
            self.assertEqual(await asyncio.wait_for(tasks[2], 3), (1, 1))
            self.assertFalse(tasks[0].done())
            self.assertFalse(tasks[1].done())
            self.assertTrue(all(first == 20 for _, _, first in calls))
            self.assertIsNotNone(cctx.scope.get_deal_by_playerok_id(f"{third}:None"))
            self.assertIsNone(cctx.scope.get_deal_by_playerok_id(f"{A}:None"))
            self.assertEqual(self.notified, [])
            history_gate.set()
            await asyncio.wait_for(asyncio.gather(*tasks[:2]), 3)
            self.assertEqual(self.ctx[A].scope.get_settings()["sales_sync"]["state"], "done")
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_timed_out_continuation_retains_cursor_and_partial_coverage(self):
        scope = self.ctx[A].scope
        calls = []

        class Client:
            async def list_my_deals(self, cursor=None, first=20):
                calls.append(cursor)
                if cursor is None:
                    return {"items": [deal("first", "CONFIRMED")], "history_source": "chats",
                            "has_next": True, "end_cursor": "deep"}
                await asyncio.Event().wait()

        with patch("playerok.listener.HISTORY_PAGE_TIMEOUT", 0.05):
            with self.assertRaises(ClientTransientError):
                await self.lm._sync_sales_history(self.ctx[A], Client())
        state = scope.get_settings()
        self.assertEqual(state["sales_sync_cursor"], "deep")
        self.assertEqual(state["sales_sync"]["state"], "partial")
        self.assertTrue(state["sales_sync"]["coverage_unknown"])
        self.assertEqual(calls, [None, "deep"])

        resumes = []

        class Resumed:
            async def list_my_deals(self, cursor=None, first=20):
                resumes.append(cursor)
                return {"items": [deal("second", "CONFIRMED")], "has_next": False}

        resumed = ListenerManager(self.repo, self.mgr, self.perms, sync_page_pause=0)
        self.assertEqual(await resumed._sync_sales_history(self.ctx[A], Resumed()), (1, 1))
        self.assertEqual(resumes, ["deep"])
        state = scope.get_settings()
        self.assertNotIn("sales_sync_cursor", state)
        self.assertEqual(state["sales_sync"]["state"], "partial")
        self.assertIsNotNone(scope.get_deal_by_playerok_id("first"))
        self.assertIsNotNone(scope.get_deal_by_playerok_id("second"))
