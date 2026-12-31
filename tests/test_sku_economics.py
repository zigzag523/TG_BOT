"""Read-only per-item economics: scope, provenance, returns and coverage."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from dataclasses import replace

from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from tests.test_miniapp_server import TOKEN, signed_init_data

from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan
from modules.sku_economics import MAX_SOURCE_ROWS, sku_economics
from tests.base import A, B, Base


class TestSkuEconomics(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.PRO)
        self.a1 = self.connect_test_account(A, "sku-a1")
        self.a2 = self.connect_test_account(A, "sku-a2")
        self.b1 = self.connect_test_account(B, "sku-b1")
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.at = (self.now - timedelta(days=1)).isoformat()

    def add(self, actor, cid, deal, item, price, cost=None, fee=None, basis=None, name="Same name"):
        scope = self.scope(actor).bind(cid)
        scope.record_deal(deal, "CONFIRMED", item_name=name, item_id=item, price=price,
                          success_at=self.at, confirmed_at=self.at, historical=True,
                          transaction_fee=fee, amount_basis=basis)
        if cost is not None:
            # Query exact local sale via the existing cost binding helper.
            self.scope(actor).set_active_connection(cid)
            ctx = self.perms.authorize(actor, Feature.PROFIT)
            binding = ctx.scope.manual_cost_binding(actor, None, ctx.plan.value, False)
            ref = ctx.scope.manual_cost_ref(binding, deal_key=deal)
            scope.set_manual_deal_profit(binding, ref, cost)

    def read(self, actor=A, cid=None, days=30):
        store = self.a1 if cid is None else cid
        return asyncio.run(self.service.miniapp_sku_economics(actor, days, store))

    def test_basis_costs_same_name_isolation_and_no_write(self):
        self.add(A, self.a1, "sale1", "item1", 100, 30, 20, "gross")
        self.add(A, self.a1, "sale2", "item1", 80, 30, None, "net")
        self.add(A, self.a1, "sale3", "item1", 80)
        self.add(A, self.a1, "sale4", "item2", 50, 10, 10, "gross")
        self.add(A, self.a2, "foreign-store-sale", "item1", 999, 1, 1, "gross")
        self.add(B, self.b1, "foreign-seller-sale", "item1", 9999, 1, 1, "gross")
        self.scope(A).set_active_connection(self.a1)
        old = self.scope(A).get_settings()
        before = self.scope(A).list_profit()
        result = self.read()
        items = {row["item_id"]: row for row in result["items"]}
        self.assertEqual(set(items), {"item1", "item2"})
        one = items["item1"]
        self.assertEqual(one["sales"], 3)
        self.assertEqual(one["covered_count"], 2)
        self.assertEqual(one["known_contribution"], 100)
        self.assertIsNone(one["gross"])
        self.assertIsNone(one["fee"])
        self.assertIsNone(one["credit"])
        self.assertEqual(one["gross_count"], 1)
        self.assertEqual(one["credit_count"], 2)
        self.assertEqual(items["item2"]["known_contribution"], 30)
        self.assertEqual(self.scope(A).list_profit(), before)
        self.assertEqual(self.scope(A).get_settings(), old)
        with self.assertRaises(AccessDenied):
            self.read(A, self.a2)
        with self.assertRaises(AccessDenied):
            self.read(A, self.b1)
        with self.assertRaises(PermissionError):
            self.scope(A).bind(None).sku_period_rows("2000", "2100", 10)

    def test_refund_event_separate_and_missing_identity(self):
        scope = self.scope(A).bind(self.a1)
        scope.record_deal("refund", "CONFIRMED", item_id="item", price=100,
                          success_at=self.at, confirmed_at=self.at, historical=True, transaction_fee=20)
        scope.record_deal("refund", "ROLLED_BACK", item_id="item", price=100,
                          refund_at=self.at, historical=True, transaction_fee=20)
        scope.record_deal("unknown", "CONFIRMED", price=44, success_at=self.at,
                          confirmed_at=self.at, historical=True)
        self.scope(A).set_active_connection(self.a1)
        result = self.read()
        self.assertEqual(result["unknown_item_sales"], 1)
        row = result["items"][0]
        self.assertEqual(row["sales"], 1)
        self.assertEqual(row["refunds"], 1)
        self.assertIsNone(row["known_contribution"])

    def test_denied_role_expiry_and_period(self):
        actor = 900030
        self.scope(A).team_member_add(actor, "analyst")
        self.accept_team_invite(actor)
        self.scope(A).set_active_connection(self.a1)
        with self.assertRaises(AccessDenied):
            self.read(actor, self.a1)
        with self.assertRaises(ValueError):
            self.read(A, self.a1, 31)
        self.now += timedelta(days=31)
        with self.assertRaises(AccessDenied):
            self.read(A, self.a1)

    def test_bounded_source_refuses_instead_of_truncating_sales(self):
        result = sku_economics([{}] * (MAX_SOURCE_ROWS+1), "2026-01-01", "2026-03-01")
        self.assertFalse(result["available"])
        self.assertNotIn("items", result)
        rows = [{"item_id": "a", "item_name": "x", "success_at": "2026-02-01",
                 "price": 10, "transaction_fee": 20, "cost_price": 1}]
        item = sku_economics(rows, "2026-01-01", "2026-03-01")["items"][0]
        self.assertEqual(item["covered_count"], 0)
        self.assertIsNone(item["credit"])

    def test_signed_route_rejects_foreign_scope_and_duplicate_params(self):
        self.scope(A).set_active_connection(self.a1)
        self.scope(B).set_active_connection(self.b1)
        async def run():
            config = replace(self.config, telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config, self.service))) as client:
                path = f"/api/finance/sku?days=30&connection_id={self.a1}"
                headers = {"Authorization": "tma " + signed_init_data(A)}
                result = await client.get(path, headers=headers)
                self.assertEqual(result.status, 200)
                body = await result.json()
                self.assertEqual(body["connection_id"], self.a1)
                self.assertEqual(body["coverage"], "local_history_only")
                self.assertEqual((await client.get(path, headers={
                    "Authorization": "tma " + signed_init_data(B)})).status, 403)
                self.assertEqual((await client.get(path + "&connection_id=2", headers=headers)).status, 400)
                self.assertEqual((await client.get(path + "&user_id=1", headers=headers)).status, 400)
                self.assertGreaterEqual((await client.get(path)).status, 400)
        asyncio.run(run())

    def test_switch_during_read_does_not_return_previous_store(self):
        from unittest.mock import patch
        self.scope(A).set_active_connection(self.a1)
        cls = type(self.scope(A))
        original = cls.sku_period_rows
        def switched(scope, start, end, limit):
            rows = original(scope, start, end, limit)
            self.scope(A).set_active_connection(self.a2)
            return rows
        with patch.object(cls, "sku_period_rows", switched):
            with self.assertRaises(AccessDenied):
                self.read(A, self.a1)

    def test_comparable_local_delta_does_not_invent_unmatched_zero(self):
        prior, start, end = "2026-01-01", "2026-02-01", "2026-03-01"
        def row(item, when, credit, cost=0, refund=None):
            return {"item_id":item,"success_at":when,"refund_at":refund,
                    "price":credit,"amount_basis":"net","cost_price":cost}
        before = [row("common","2026-01-15",100) for _ in range(10)]
        after = [row("common","2026-02-15",80) for _ in range(12)]
        before += [row("prior-only","2026-01-15",100),row("refund","2026-01-15",30),row("unknown","2026-01-15",30)]
        after += [row("new","2026-02-15",200),row("refund","2026-02-15",60,refund="2026-02-16"),
                  row("unknown","2026-02-15",30,cost=None)]
        r = sku_economics(after,start,end,prior_rows=before,prior_start=prior)
        comp=r["comparison"]
        self.assertEqual(comp["known_matched_delta"],-40)
        self.assertEqual(comp["matched_items"],1)
        self.assertEqual(comp["excluded_items"],4)
        self.assertEqual(comp["previous_only_items"],1)
        cards={x["item_id"]:x for x in r["items"]}
        self.assertEqual(cards["common"]["previous_contribution"],1000)
        self.assertEqual(cards["common"]["contribution_delta"],-40)
        self.assertEqual(cards["common"]["previous_sales"],10)
        for item in ("new","refund","unknown"):
            self.assertIsNone(cards[item]["contribution_delta"])

    def test_comparison_one_snapshot_for_adjacent_periods(self):
        self.at=(self.now-timedelta(days=35)).isoformat()
        self.add(A,self.a1,"prior","item",100,20,20,"gross")
        self.at=(self.now-timedelta(days=1)).isoformat()
        self.add(A,self.a1,"new","item",100,10,20,"gross")
        self.scope(A).set_active_connection(self.a1)
        result=asyncio.run(self.service.miniapp_sku_economics(A,30,self.a1,compare=True))
        self.assertEqual(result["comparison"]["known_matched_delta"],10)
        self.assertEqual(result["items"][0]["previous_sales"],1)
