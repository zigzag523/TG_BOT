import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import JOBS_KEY, create_app
from core.connections import ClientTransientError
from core.permissions import Feature
from playerok.client import PlayerokClient
from playerok.listener import ListenerManager
from tests.base import A
from tests.test_analytics_freshness import BaseAnalytics
from tests.test_miniapp_server import TOKEN, signed_init_data
from tools.summarize_revenue import summarize


class AllTimeRevenueTests(BaseAnalytics):
    def setUp(self):
        super().setUp()
        self.connect_test_account(A, "shop-a")
        self.scope_ = self.scope(A)
        self.svc.perms = self.perms
        self.ctx = self.perms.authorize_basic(A)
        self.svc._optional_feature_context = lambda _tid, feature: (
            self.ctx if feature == Feature.SALES_STATS else None
        )

    async def analytics(self):
        app = create_app(replace(self.config, telegram_bot_token=TOKEN), self.svc)
        async with TestClient(TestServer(app)) as client:
            headers = {"X-Telegram-Init-Data": signed_init_data(A), "Origin": str(client.make_url("/").origin())}
            response = await client.post("/api/analytics/jobs", headers=headers, json={})
            self.assertEqual(response.status, 202, await response.text())
            started = await response.json()
            self.assertEqual(started["status"], "running")
            # The fixture has a fresh app and exactly one job. Await its actual
            # completion (including persistence), rather than flood the signed
            # status endpoint at 100 Hz and consume the real 20/10s API budget.
            # An already completed job may have been removed from _tasks.
            async with asyncio.timeout(4):
                pending = tuple(app[JOBS_KEY]._tasks)
                if pending:
                    await asyncio.gather(*pending)
                response = await client.get(f"/api/jobs/{started['job_id']}", headers=headers)
                self.assertEqual(response.status, 200, await response.text())
                job = await response.json()
                self.assertEqual(job["status"], "succeeded", job)
                return job["result"]

    async def test_slow_analytics_uses_one_authenticated_status_request(self):
        original = self.svc.miniapp_analytics
        status_requests = []
        original_get = TestClient.get

        async def slow_analytics(actor):
            # Deliberate synthetic latency exceeding the old fixture's 20-poll
            # budget. The assertion is on request count, not elapsed time.
            await asyncio.sleep(0.8)
            return await original(actor)

        async def counted_get(client, path, **kwargs):
            if path.startswith("/api/jobs/"):
                status_requests.append(path)
            return await original_get(client, path, **kwargs)

        with patch.object(self.svc, "miniapp_analytics", slow_analytics), patch.object(
            TestClient, "get", counted_get
        ):
            result = await self.analytics()
        self.assertEqual(len(status_requests), 1)
        self.assertEqual(result["all_time"]["revenue"], 0)

    async def test_all_time_includes_confirmed_legacy_row_without_confirmation_date(self):
        old = self.iso(self.now - timedelta(days=180))
        self.scope_.record_deal("dated", "CONFIRMED", price=25900, success_at=old)
        self.scope_.import_deal("historical", "CONFIRMED", "success", "Товар", 6978, old, None, None, None)
        self.scope_.record_deal("confirmed-refund", "CONFIRMED", price=100, success_at=old)
        self.scope_.record_deal("confirmed-refund", "ROLLED_BACK")
        self.scope_.record_deal("only-refund", "ROLLED_BACK", price=500, historical=True)
        self.scope_.record_deal("failed", "FAILED", price=600, historical=True)
        self.scope_.record_deal("paid", "PAID", price=700, historical=True)
        self.repo.scope(self.ctx.user_id).record_deal("unassigned", "CONFIRMED", price=800, success_at=old)
        other = self.scope_.add_connection("test-other-shop", 3)
        self.repo.scope(self.ctx.user_id, other.id).record_deal("dated", "CONFIRMED", price=900, success_at=old)

        result = await self.analytics()
        self.assertEqual(result["all_time"]["revenue"], 32978)
        self.assertEqual(result["all_time"]["sales_count"], 3)
        # The home dashboard and Analytics must use the same gross confirmed
        # revenue definition, including a sale later refunded (refund shown separately).
        self.svc._ctx = lambda _telegram_id: self.ctx
        self.svc.config = self.config
        self.scope_.update_settings({"sales_sync": {"state": "done"}, "sales_sync_cursor": "partial"})
        dashboard = self.svc.miniapp_dashboard(A)
        self.assertEqual(dashboard["sales"]["revenue"], result["all_time"]["revenue"])
        self.assertEqual(dashboard["sales"]["confirmed_count"], result["all_time"]["sales_count"])
        self.assertEqual(dashboard["sales_sync_state"], "partial")
        self.assertEqual(result["all_time"]["sales_unknown_date_count"], 1)
        self.assertEqual(result["all_time"]["refund_amount"], 600)
        self.assertEqual(result["sales"]["revenue"], 0)
        self.assertIsNone(self.scope_.get_deal_by_playerok_id("historical").success_at)
        diagnostic = summarize(Path(self.db.path), self.scope_.connection_id)
        self.assertEqual(diagnostic["currency"], "RUB")
        self.assertEqual(sum(row["revenue"] for row in diagnostic["statuses"]), 32978)
        rows = {row["status"]: row for row in diagnostic["statuses"]}
        self.assertEqual(rows["CONFIRMED"]["unknown_event_day"], 1)
        self.assertEqual(rows["ROLLED_BACK"]["records"], 2)

    async def test_history_ingests_fixed_quantity_total_if_transaction_is_missing(self):
        old = self.iso(self.now - timedelta(days=180))
        self.scope_.record_deal("existing", "CONFIRMED", price=26000, success_at=old)
        self.scope_.record_deal("quantity-sale", "CONFIRMED", historical=True, success_at=old)
        raw = {
            "id": "quantity-sale", "status": "CONFIRMED", "direction": "OUT",
            "completedAt": old, "item": {"id": "item", "name": "Товар", "price": 123},
            "quantity": {"quantity": 2, "stepPriceMinor": 348900, "totalMinor": 697800},
        }
        execute = AsyncMock(return_value={"deals": {
            "edges": [{"node": raw}], "pageInfo": {"hasNextPage": False}, "totalCount": 1,
        }, "deal": raw})
        account = SimpleNamespace(graphql=SimpleNamespace(execute=execute))
        client = PlayerokClient(account, AsyncExitStack())
        client._my_id = AsyncMock(return_value="shop-a")
        manager = ListenerManager(self.repo, None, self.perms, sync_page_pause=0)
        await manager._sync_sales_history(self.ctx, client)

        result = await self.analytics()
        self.assertEqual(result["all_time"]["revenue"], 32978)
        self.assertEqual(result["all_time"]["missing_price"], 0)
        self.assertEqual(execute.await_count, 2)
        self.assertLessEqual(execute.await_args_list[0].args[1]["pagination"]["first"], 24)

    async def test_sync_follows_reported_total_and_marks_missing_cursor_partial(self):
        old = self.iso(self.now - timedelta(days=180))
        entries = [
            {"id": key, "direction": "OUT", "status": "CONFIRMED",
             "item_price": amount, "completed_at": old}
            for key, amount in (("recent", 26000), ("older", 6978))
        ]
        first = {"items": entries[:1], "has_next": False, "end_cursor": "next", "total": 2}
        broken = {"items": [], "has_next": False, "end_cursor": None, "total": 2}
        last = {**broken, "items": entries[1:]}
        client = SimpleNamespace(list_my_deals=AsyncMock(side_effect=[first, broken, last]))
        manager = ListenerManager(self.repo, None, self.perms, sync_page_pause=0)
        self.scope_.update_settings({"sales_sync": {"state": "done"}})

        with self.assertRaises(ClientTransientError):
            await manager._sync_sales_history(self.ctx, client)
        partial = (await self.analytics())["all_time"]
        self.assertEqual(partial["revenue"], 26000)
        self.assertEqual(partial["history_status"], "partial")
        self.assertEqual(self.scope_.get_settings()["sales_sync_cursor"], "next")

        await manager._sync_sales_history(self.ctx, client)
        complete = (await self.analytics())["all_time"]
        self.assertEqual(complete["revenue"], 32978)
        self.assertEqual(complete["history_status"], "done")
        self.assertEqual([call.kwargs["cursor"] for call in client.list_my_deals.await_args_list],
                         [None, "next", "next"])

    async def test_chat_fallback_saves_deals_but_cannot_verify_full_history(self):
        old = self.iso(self.now - timedelta(days=180))
        deal = {"id": "chat-sale", "direction": "OUT", "status": "CONFIRMED", "item_price": 150,
                "completed_at": old}
        client = SimpleNamespace(list_my_deals=AsyncMock(return_value={
            "items": [deal], "has_next": False, "end_cursor": None, "history_source": "chats",
        }))
        manager = ListenerManager(self.repo, None, self.perms, sync_page_pause=0)
        await manager._sync_sales_history(self.ctx, client)
        all_time = (await self.analytics())["all_time"]
        self.assertEqual(all_time["revenue"], 150)
        self.assertEqual(all_time["history_status"], "partial")
