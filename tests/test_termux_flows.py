"""Offline Mini App regressions. All Playerok transports are replaced."""
import asyncio
import json
import time
import unittest
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import openpyxl
from PlayerokAPI import Account
from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from database.models import Plan
from modules.recreate import RecreateService
from playerok.client import PlayerokClientFactory
from playerok.listener import ListenerManager
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_connect_flow import KEY
from tests.test_miniapp_server import FakeService, TOKEN, signed_init_data


class TestTermux(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ServiceBase.setUp(self)
        self.give(A, Plan.ULTRA)
        self.cid = self.connect_test_account(A)
        self.ctx = self.perms.authorize_basic(A).for_connection(self.cid)
        self.svc._api = AsyncMock(return_value=(self.ctx, self.cid, None))

    async def test_boot_before_wallet(self):
        from config import Config
        config = Config(db_path=":memory:", owner_telegram_id=1, license_pepper="p" * 32,
                        telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
        service = FakeService()
        finished, release = asyncio.Event(), asyncio.Event()

        async def wallet(tid):
            await asyncio.sleep(.25)
            await asyncio.wait_for(release.wait(), 2)
            finished.set()

        service.miniapp_refresh_dashboard_balance = AsyncMock(side_effect=wallet)
        async with TestClient(TestServer(create_app(config, service))) as client:
            start = time.monotonic()
            for _ in range(2):
                response = await client.get("/api/bootstrap", headers={"Authorization": "tma " + signed_init_data()})
                self.assertIn("dashboard", await response.json())
                print("bootstrap ms", round((time.monotonic()-start)*1000))
            self.assertFalse(finished.is_set())
            release.set()
            await asyncio.wait_for(finished.wait(), 1)
            self.assertEqual(service.miniapp_refresh_dashboard_balance.await_count, 1)

    async def test_limit(self):
        self.svc.relist = SimpleNamespace(find_expired=AsyncMock(return_value=([{"id": str(i)} for i in range(9)], False)),
                                           effective_limit=lambda ctx, n: n)
        for bad in (True, 0, 21, 1.5):
            with self.assertRaises(ValueError):
                await self.svc.miniapp_relist_preview(A, limit=bad)
        from dataclasses import replace
        config = replace(self.config, telegram_bot_token=TOKEN)
        async with TestClient(TestServer(create_app(config, self.svc))) as client:
            headers = {"Origin": str(client.make_url("/").origin()), "Authorization": "tma " + signed_init_data(A)}
            response = await client.post("/api/actions/relist/preview", headers=headers, json={"limit": 3})
            self.assertEqual(response.status, 200)
            preview = await response.json()
            self.assertEqual(len(preview["items"]), 3)
            bad = await client.post("/api/actions/relist/preview", headers=headers, json={"limit": True})
            self.assertEqual(bad.status, 400)
        self.assertEqual((await self.svc.miniapp_relist_preview(A))["limit"], 3)
        self.assertEqual(self.svc.miniapp_dashboard(A)["relist_limit"], 3)
        self.assertNotIn("relist_limit", self.repo.scope(self.ctx.user_id, self.cid + 1).get_settings())
        from modules.relist import RelistService
        self.svc.relist.effective_limit = RelistService(self.repo).effective_limit
        first = await self.svc.miniapp_relist_preview(A)
        self.assertEqual((first["requested_limit"], first["limit"], len(first["items"])), (3, 1, 1))

    async def test_region_after_large_place_group(self):
        def choice(field, i):
            return dict(field=field, id=f"{field}-{i}", label=str(i), group=field,
                        value=str(i), type="SELECTOR", multiple=False)
        options = [choice("place", i) for i in range(102)] + [choice("region", i) for i in range(2)]
        client = SimpleNamespace(
            get_catalog_game=AsyncMock(return_value={"name": "Game", "categories": [{"id": "cat", "name": "Category"}]}),
            get_catalog_obtaining_types=AsyncMock(return_value=[{"id": "obt", "name": "Method"}]),
            get_catalog_category=AsyncMock(return_value={"options": options}),
            get_catalog_data_fields=AsyncMock(return_value=[]))
        self.svc._api.return_value = self.ctx, self.cid, client
        rows = (await self.svc.miniapp_listing_catalog_options(A, "cat"))["items"]
        self.assertEqual([r["id"] for r in rows if r["field"] == "region"], ["region-0", "region-1"])
        for selected in (["place-1", "region-1"], ["place-1"]):
            if len(selected) == 1:
                del options[102:]
            payload = await self.svc.miniapp_listing_template(A, "create", "game", "cat", "obt", selected)
            sheet = openpyxl.load_workbook(BytesIO(payload))["_PA_SETUP"]
            setup = dict(sheet.iter_rows(min_row=2, max_col=2, values_only=True))
            self.assertEqual([r["id"] for r in json.loads(setup["options_json"])], selected)

    async def test_recreate_owned_full_sdk_item(self):
        with patch("PlayerokAPI.Account", Account):
            client = await PlayerokClientFactory().create(KEY)
        self.addAsyncCleanup(client.close)
        self.svc._api.return_value = self.ctx, self.cid, client
        self.svc.recreate = RecreateService(clock=self.repo.clock)
        row = {"id": "old", "name": "Listing", "description": "Description", "price": 100, "status": "APPROVED",
               "user": {"id": "seller"}, "category": {"id": "cat"}, "obtainingType": {"id": "obt"},
               "attachments": [{"url": "https://example.invalid/a.jpg", "id": "photo"}],
               "approvalDate": "2026-11-03T00:00:00Z", "attributes": {}, "dataFields": [],
               "quantity": None, "dataMask": {"masked": False}}
        ops = []

        async def send(request, **kwargs):
            op = json.loads(request.content)["operationName"]
            ops.append(op)
            if op not in ("viewer", "MyItemsWithMetrics", "Item"):
                return httpx.Response(400, request=request, json={"message": "unsupported projection"})
            return httpx.Response(200, request=request, json={"data": {"viewer": {"id": "seller"}, "item": row,
                "items": {"edges": [{"node": row}], "pageInfo": {"hasNextPage": False}, "totalCount": 1}}})

        from core.connections import ClientNotSent
        with patch.object(client._account.http.client, "send", send), \
                patch.object(client, "create_recreated_item", side_effect=ClientNotSent("offline")) as create, \
                patch.object(client, "remove_item") as remove:
            preview = await self.svc.miniapp_recreate_preview(A)
            self.assertFalse(preview["can_confirm"])
            self.assertFalse(preview["confirmation_token"])
            self.svc._api.assert_not_called()
            self.assertEqual(ops, [])
            result = await self.svc.miniapp_recreate_confirm(A, preview["confirmation_token"])
            self.assertFalse(result["success"])
            remove.assert_not_called()
            create.assert_not_called()
            self.assertIn("вручную", result["message"])

    async def test_dashboard_metric_coverage_does_not_substitute_partial_counter(self):
        scope = self.ctx.scope
        scope.save_item_metric_snapshots([
            {"id": "one", "views_counter": 80, "deals_counter": None},
            {"id": "two", "views_counter": 20, "deals_counter": 3},
        ])
        snap = self.svc.miniapp_dashboard(A)["analytics_snapshot"]
        self.assertEqual(snap["items"], 2)
        self.assertEqual(snap["views"], 100)
        self.assertIsNone(snap["deals"])
        self.assertEqual(snap["deals_known_count"], 1)
        self.assertEqual(snap["deals_observed_sum"], 3)
        self.now += timedelta(seconds=1)
        scope.save_item_metric_snapshots([{"id": "three", "views_counter": 0, "deals_counter": 0}])
        snap = self.svc.miniapp_dashboard(A)["analytics_snapshot"]
        self.assertEqual(snap["items"], 1)
        self.assertEqual(snap["deals"], 0)
        self.assertEqual(snap["deals_known_count"], 1)
        self.assertEqual(snap["deals_observed_sum"], 0)

    async def test_analytics_during_startup(self):
        scope = self.ctx.scope
        row = {"id": "one", "status": "APPROVED", "name": "Example", "price": 100,
               "views_counter": 80, "deals_counter": 4}
        scope.items_cache_upsert([row])
        scope.save_item_metric_snapshots([row])
        self.now += timedelta(hours=2)
        entered, release = asyncio.Event(), asyncio.Event()

        async def sync(ctx, client):
            entered.set()
            await release.wait()
            await asyncio.sleep(.12)
            scope.save_item_metric_snapshots([dict(row, views_counter=90)])
            scope.update_settings({"own_items_catalog_synced_at": scope.items_cache_clock()})

        async def fetch(*args):
            await asyncio.sleep(.25)
            return [row]

        self.svc._fetch_all_items = AsyncMock(side_effect=fetch)
        manager = ListenerManager(self.repo, None, self.perms, item_sync=SimpleNamespace(run=sync))
        self.svc.listeners = manager
        task = asyncio.create_task(manager._sync_items_loop(self.ctx, None, self.cid))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertIsNone(manager.catalog_pass(self.ctx.user_id, self.cid + 1))
            start = time.monotonic()
            dashboard = await asyncio.to_thread(self.svc.miniapp_dashboard, A)
            initial = time.monotonic() - start
            release.set()
            result = await self.svc.miniapp_analytics(A)
            print("snapshot", bool(dashboard.get("analytics_snapshot")), "dashboard ms", round(initial*1000),
                  "analytics ms", round((time.monotonic()-start)*1000), "extra scans", self.svc._fetch_all_items.await_count)
            self.svc._fetch_all_items.assert_not_awaited()
            self.assertEqual(result["views_total"], 90)
            self.assertEqual(dashboard["analytics_snapshot"]["views"], 80)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_start_catalog_without_waiting_for_balance(self):
        entered, wallet_done = asyncio.Event(), asyncio.Event()

        async def balance():
            await asyncio.sleep(.25)
            await asyncio.wait_for(entered.wait(), 1)
            wallet_done.set()
            return {"available": 1, "frozen": 0}

        async def sync(ctx, client):
            self.assertEqual(ctx.scope.connection_id, self.cid)
            entered.set()

        client = SimpleNamespace(get_balance=balance, run_deal_events=lambda *_: asyncio.Event().wait())
        connections = SimpleNamespace(get_client=AsyncMock(return_value=client))
        manager = ListenerManager(self.repo, connections, self.perms, item_sync=SimpleNamespace(run=sync))
        manager._sync_sales_history_until_success = AsyncMock()
        manager._online_keepalive_loop = AsyncMock()
        start = time.monotonic()
        task = asyncio.create_task(manager._run(self.ctx, self.cid))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            print("catalog start ms", round((time.monotonic()-start)*1000))
            self.assertFalse(wallet_done.is_set())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_first_connect_reuses_verified_session(self):
        from tests.base import B
        self.give(B, Plan.START)

        async def identify():
            await asyncio.sleep(.12)
            return "new-seller"

        self.svc.connect_begin(B)
        start = time.monotonic()
        with patch("tests.test_connections.FakeClient.whoami", side_effect=identify) as verify:
            result = await self.svc.connect_input(B, KEY)
            self.assertTrue(result.text.startswith("✅"))
            print("connect ms", round((time.monotonic()-start)*1000), "identity calls", verify.await_count)
            verify.assert_awaited_once()
        self.assertEqual(self.scope(B).list_connections()[0].playerok_account_id, "new-seller")

    async def test_recreation_requires_distinct_copy_and_handles_quantity_change(self):
        from core.listing_safety import QuantityItemError

        service = RecreateService(sleep=AsyncMock(), clock=self.repo.clock)

        async def snapshot(key):
            return {"id": key, "status": "APPROVED", "approval_date": "2026-11-03T00:00:00Z",
                    "name": "Listing", "description": "Description", "price": 100}

        for old, created in (("one", "two"), ("same", "same"), ("changed", None)):
            with self.subTest(old=old):
                client = SimpleNamespace(get_recreate_snapshot=snapshot, get_item=snapshot,
                                         remove_item=AsyncMock(return_value=True),
                                         create_recreated_item=AsyncMock(return_value=await snapshot(created),
                                             side_effect=None if created else QuantityItemError()))
                outcome, _ = await service._recreate_old_one(self.ctx, client, old)
                self.assertEqual(outcome, "blocked")
                client.create_recreated_item.assert_not_called()
                client.remove_item.assert_not_called()
