"""#42 owner-only local comparison: exact store, actual amounts, no financial writes."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan
from database.repository import UserScope, iso
from modules.portfolio_coverage import portfolio_observation
from modules.sku_economics import MAX_SOURCE_ROWS
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class TestPortfolioCoverage(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.START)
        self.a1 = self.connect_test_account(A, "a1-private")
        self.a2 = self.connect_test_account(A, "a2-private")
        self.b1 = self.connect_test_account(B, "b1-private")
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.config = self.config
        self.service.users = self.users
        self.at = iso(self.now - timedelta(days=1))

    def add(self, actor, cid, deal, price, cost=None, fee=None, basis=None, refund=False):
        scope = self.scope(actor).bind(cid)
        scope.record_deal(deal, "CONFIRMED", item_name="private item", item_id="same-item", price=price,
                          success_at=self.at, confirmed_at=self.at, historical=True,
                          transaction_fee=fee, amount_basis=basis, buyer_id="private buyer")
        if cost is not None:
            scope.set_profit(scope.get_deal_by_playerok_id(deal).id, cost)
        if refund:
            scope.record_deal(deal, "ROLLED_BACK", item_id="same-item", price=price,
                              refund_at=self.at, historical=True, transaction_fee=fee, amount_basis=basis)

    def read(self, actor=A, days=30):
        return asyncio.run(self.service.miniapp_owner_portfolio(actor, days))

    def test_exact_store_known_subset_unknown_gross_and_no_mutations(self):
        self.add(A, self.a1, "same-deal", 100, cost=30, fee=20, refund=True)
        self.add(A, self.a1, "net-only", 80, basis="net")
        self.add(A, self.a1, "missing-price", None)
        self.add(A, self.a2, "same-deal", 200, cost=30, fee=20)
        self.add(B, self.b1, "same-deal", 9999, fee=1)
        self.scope(A).set_active_connection(self.a2)
        old_settings = self.scope(A).get_settings()
        old_profit = self.scope(A).bind(self.a1).list_profit()
        result = self.read()
        self.assertEqual(result["currency"], "RUB")
        self.assertEqual(result["currency_basis"], "local_model")
        self.assertEqual(result["coverage"], "observed_only")
        rows = {r["connection_id"]: r["observation"] for r in result["accounts"]}
        self.assertEqual(set(rows), {self.a1,self.a2})
        first = rows[self.a1]
        self.assertEqual(first["observed_sales"], 3)
        self.assertEqual(first["gross_count"], 1)
        self.assertEqual(first["credit_known_count"], 2)
        self.assertEqual(first["cost_known_count"], 1)
        self.assertEqual(first["contribution_known_count"], 1)
        self.assertEqual(first["known_contribution"], 50)
        self.assertEqual(first["observed_refunds"], 1)
        self.assertEqual(first["recorded_refund_value"], 100)
        self.assertIsNone(first["gross"])
        self.assertEqual(rows[self.a2]["known_contribution"], 150)
        self.assertEqual(result["aggregate"]["observed_sales"], 4)
        self.assertIsNone(result["aggregate"]["contribution"])
        self.assertIsNone(result["aggregate"]["gross"])
        self.assertNotIn("private", str(result))
        self.assertEqual(self.scope(A).get_settings(), old_settings)
        self.assertEqual(self.scope(A).bind(self.a1).list_profit(), old_profit)
        self.assertEqual(self.scope(A).connection_id, self.a2)

    def test_complete_observed_amounts_and_disabled_unverified_unknown(self):
        self.add(A,self.a1,"a",100,cost=20,fee=10)
        self.add(A,self.a2,"b",200,cost=30,fee=20)
        result = self.read()
        self.assertEqual(result["aggregate"]["gross"],300)
        self.assertEqual(result["aggregate"]["contribution"],220)
        self.scope(A).set_connection_status(self.a2,"auth_failed")
        result = self.read()
        self.assertIsNone(result["aggregate"]["gross"])
        self.assertIsNone(result["aggregate"]["contribution"])
        self.assertEqual(result["aggregate"]["observed_stores"],1)
        rows = {r["connection_id"]:r for r in result["accounts"]}
        self.assertEqual(rows[self.a2]["status"],"unverified")
        self.assertIsNone(rows[self.a2]["observation"])
        self.scope(A).set_connection_status(self.a1,"disabled")
        result = self.read()
        self.assertIsNone(result["aggregate"]["observed_sales"])
        self.assertIsNone(result["aggregate"]["gross"])
        self.assertNotIn(self.a1,[r["connection_id"] for r in result["accounts"]])

    def test_blank_local_credential_reference_is_unverified(self):
        row = self.scope(A).get_connection(self.a1)
        self.scope(A).replace_connection_credentials_ref(
            self.a1, row.credentials_ref, " ", verified_id=row.playerok_account_id)
        result = self.read()
        self.assertEqual(result["accounts"][0]["status"],"unverified")
        self.assertIsNone(result["accounts"][0]["observation"])

    def test_padded_account_identifier_is_unverified_and_not_read(self):
        self.add(A,self.a1,"sale",100,cost=20,fee=10)
        self.scope(A).set_connection_status(self.a1,"active"," a1-private ")
        original = UserScope.portfolio_period_rows
        read_ids = []
        def inspect(scope,start,end,limit,*,include_cost):
            read_ids.append(scope.connection_id)
            return original(scope,start,end,limit,include_cost=include_cost)
        with patch.object(UserScope,"portfolio_period_rows",inspect):
            result = self.read()
        self.assertEqual(read_ids,[self.a2])
        self.assertEqual(result["accounts"][0]["status"],"unverified")
        self.assertIsNone(result["accounts"][0]["observation"])
        self.assertIsNone(result["aggregate"]["contribution"])

    def test_profit_permission_required_before_any_cost_read_and_legacy_staff_unchanged(self):
        self.add(B,self.b1,"b",90,fee=10)
        original = UserScope.portfolio_period_rows
        requested = []
        def inspect(scope,start,end,limit,*,include_cost):
            requested.append(include_cost)
            return original(scope,start,end,limit,include_cost=include_cost)
        with patch.object(UserScope,"portfolio_period_rows",inspect):
            result = self.read(B)
        self.assertEqual(requested,[False])
        self.assertFalse(result["profit_available"])
        row = result["accounts"][0]["observation"]
        self.assertIsNone(row["cost_known_count"])
        self.assertIsNone(row["known_contribution"])
        self.assertEqual(row["observed_sales"],1)
        for actor,role in ((771421,"operator"),(771422,"analyst")):
            self.scope(A).team_member_add(actor,role)
            self.accept_team_invite(actor)
            with self.assertRaises(AccessDenied):
                self.read(actor)
            self.assertFalse(self.service.miniapp_dashboard(actor)["portfolio_coverage_available"])
            old = asyncio.run(self.service.miniapp_accounts_analytics(actor,30))
            self.assertIn("aggregate",old)
            self.assertNotIn("coverage",old)
        self.assertTrue(self.service.miniapp_dashboard(A)["portfolio_coverage_available"])

    def test_mid_read_revoked_store_discarded_and_revoked_feature_denies(self):
        self.add(A,self.a1,"sale",100,cost=10,fee=10)
        self.add(A,self.a2,"sale",200,cost=20,fee=20)
        original = UserScope.portfolio_period_rows
        def revoke_store(scope,start,end,limit,*,include_cost):
            rows = original(scope,start,end,limit,include_cost=include_cost)
            if scope.connection_id == self.a1:
                self.scope(A).set_connection_status(self.a1,"auth_failed")
            return rows
        with patch.object(UserScope,"portfolio_period_rows",revoke_store):
            result = self.read()
        rows = {r["connection_id"]:r for r in result["accounts"]}
        self.assertIsNone(rows[self.a1]["observation"])
        self.assertEqual(rows[self.a1]["status"],"changed")
        self.assertEqual(rows[self.a2]["observation"]["known_contribution"],160)
        self.scope(A).set_connection_status(self.a1,"active")
        def revoke_profit(scope,start,end,limit,*,include_cost):
            rows = original(scope,start,end,limit,include_cost=include_cost)
            self.repo.set_subscription_features(scope.user_id,[Feature.SALES_STATS.value])
            return rows
        with patch.object(UserScope,"portfolio_period_rows",revoke_profit):
            with self.assertRaises(AccessDenied):
                self.read()

    def test_earlier_store_ref_rotation_during_later_read_is_discarded(self):
        self.add(A,self.a1,"sale",100,cost=10,fee=10)
        self.add(A,self.a2,"sale",200,cost=20,fee=20)
        original = UserScope.portfolio_period_rows
        def rotate(scope,start,end,limit,*,include_cost):
            rows = original(scope,start,end,limit,include_cost=include_cost)
            if scope.connection_id == self.a2:
                shop = self.scope(A).get_connection(self.a1)
                self.scope(A).replace_connection_credentials_ref(
                    self.a1, shop.credentials_ref, "rotated-ref", verified_id=shop.playerok_account_id)
            return rows
        with patch.object(UserScope,"portfolio_period_rows",rotate):
            result = self.read()
        rows = {r["connection_id"]:r for r in result["accounts"]}
        self.assertIsNone(rows[self.a1]["observation"])
        self.assertEqual(rows[self.a1]["status"],"changed")
        self.assertEqual(rows[self.a2]["observation"]["known_contribution"],160)
        self.assertIsNone(result["aggregate"]["contribution"])

    def test_bounded_source_and_one_store_error(self):
        original = UserScope.portfolio_period_rows
        def too_large(scope,start,end,limit,*,include_cost):
            return ([{}] * (MAX_SOURCE_ROWS+1) if scope.connection_id == self.a1
                    else original(scope,start,end,limit,include_cost=include_cost))
        with patch.object(UserScope,"portfolio_period_rows",too_large):
            result = self.read()
        self.assertEqual(result["accounts"][0]["status"],"period_too_large")
        self.assertIsNone(result["accounts"][0]["observation"])
        self.assertIsNone(result["aggregate"]["gross"])
        def fail(scope,start,end,limit,*,include_cost):
            if scope.connection_id == self.a1: raise RuntimeError("private fixture")
            return original(scope,start,end,limit,include_cost=include_cost)
        with patch.object(UserScope,"portfolio_period_rows",fail):
            result = self.read()
        self.assertEqual(result["accounts"][0]["status"],"unavailable")
        self.assertIsNone(result["accounts"][0]["observation"])
        self.assertNotIn("private fixture",str(result))

    def test_common_exact_local_window_and_hidden(self):
        self.now = datetime(2026,3,30,12,0,tzinfo=timezone.utc)
        # Existing future subscription does not create entitlement at this earlier clock;
        # use a separate local account whose grant starts at this time.
        local_actor=887421
        self.users.register(local_actor)
        self.give(local_actor,Plan.PRO)
        self.connect_test_account(local_actor,"local-zone")
        self.scope(local_actor).update_settings({"stats_timezone":"Europe/Berlin"})
        result=self.read(local_actor,7)
        expected=self.now.astimezone(ZoneInfo("Europe/Berlin"))
        self.assertEqual(result["start_at"],iso(expected-timedelta(days=7)))
        self.assertEqual(result["end_at"],iso(expected))
        self.assertEqual(result["timezone"],"Europe/Berlin")
        self.scope(local_actor).update_settings({"stats_visible":False})
        result=self.read(local_actor,7)
        self.assertEqual(result["accounts"][0]["status"],"hidden")
        self.assertIsNone(result["aggregate"]["observed_sales"])

    def test_signed_route_strict_selector_and_foreign_identity(self):
        async def run():
            config = replace(self.config, telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config,self.service))) as client:
                path="/api/analytics/portfolio?days=30"
                headers={"Authorization":"tma "+signed_init_data(A)}
                response=await client.get(path,headers=headers)
                self.assertEqual(response.status,200)
                self.assertIn("no-store",response.headers["Cache-Control"])
                self.assertEqual({r["connection_id"] for r in (await response.json())["accounts"]},{self.a1,self.a2})
                other=await client.get(path,headers={"Authorization":"tma "+signed_init_data(B)})
                self.assertEqual({r["connection_id"] for r in (await other.json())["accounts"]},{self.b1})
                for suffix in ("&days=7","&connection_id=1","&user_id=1"):
                    self.assertEqual((await client.get(path+suffix,headers=headers)).status,400)
                self.assertEqual((await client.get("/api/analytics/portfolio?days=31",headers=headers)).status,400)
                self.assertGreaterEqual((await client.get(path)).status,400)
        asyncio.run(run())


def test_malformed_fee_and_missing_price_are_not_zero():
    rows=[{"success_at":"2026-01-03","price":10,"transaction_fee":20,"cost_price":1},
          {"success_at":"2026-01-03","price":None,"cost_price":None}]
    result=portfolio_observation(rows,"2026-01-01","2026-02-01",include_cost=True)
    assert result["observed_sales"]==2
    assert result["cost_known_count"]==1
    assert result["contribution_known_count"]==0
    assert result["known_contribution"] is None
