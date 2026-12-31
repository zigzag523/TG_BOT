"""#41 local business evidence, not alerts, predictions or marketplace operations."""
from __future__ import annotations

import asyncio
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.engine import MIGRATIONS_DIR
from database.models import Plan
from database.repository import UserScope, iso
from modules.business_risk import observed_negative_sales
from modules.sku_economics import MAX_SOURCE_ROWS
from tests.base import A, B
from tests.test_miniapp_server import TOKEN, signed_init_data
from tests.test_stock_history import StockFixture


class TestBusinessRisks(StockFixture):
    def setUp(self):
        super().setUp()
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.config = self.config
        self.service.users = self.users
        self.at = iso(self.now - timedelta(days=1))
        self.other = self.connect_test_account(A, "other-store")
        self.give(B, Plan.PRO)
        self.foreign = self.connect_test_account(B, "foreign-seller")
        self.scope(A).set_active_connection(self.cid)

    def read(self, actor=A, cid=None):
        return asyncio.run(self.service.miniapp_business_risks(actor, self.cid if cid is None else cid))

    def sale(self, scope, key, item, price, cost=None, fee=None, basis=None):
        scope.record_deal(key,"CONFIRMED",item_id=item,item_name="private name",buyer_id="private buyer",
                          price=price,transaction_fee=fee,amount_basis=basis,success_at=self.at,
                          confirmed_at=self.at,historical=True)
        if cost is not None:
            scope.set_profit(scope.get_deal_by_playerok_id(key).id,cost)

    def paid(self, scope, key, item):
        scope.record_deal(key,"PAID",item_id=item,item_name="private name",buyer_id="private buyer",
                          paid_at=self.at,historical=True)

    def pool(self, item, available=True):
        self.ctx.scope.set_customer_delivery_item(item,self.ref)
        self.add("dummy-pool-"+item,template=item)
        if not available:
            asyncio.run(self.delivery.clear_stock(self.ctx,item))

    def test_loss_cannot_be_masked_by_profits_or_other_stores(self):
        scope = self.ctx.scope
        self.sale(scope,"negative","sku",100,cost=90,fee=20)
        self.sale(scope,"positive","sku",100,cost=10,fee=20)
        self.sale(scope,"unknown-cost","sku",100,fee=20)
        self.sale(scope,"net-loss","sku",40,cost=50,basis="net")
        self.sale(scope,"gross-unknown-credit","sku",20,cost=50,basis="gross")
        self.sale(scope,"unknown-item",None,50,cost=60,basis="net")
        self.sale(self.scope(A).bind(self.other),"negative","sku",100,cost=999,fee=20)
        self.sale(self.scope(B).bind(self.foreign),"negative","sku",100,cost=999,fee=20)
        before = scope.list_profit()
        settings = scope.get_settings()
        result = self.read()
        f = result["financial"]
        self.assertEqual(f["observed_sales"],6)
        self.assertEqual(f["known_contribution_count"],4)
        self.assertEqual(f["unknown_contribution_count"],2)
        self.assertEqual(f["negative_count"],3)
        self.assertEqual(f["known_loss"],30)
        self.assertEqual(f["groups"][0]["item_id"],"sku")
        self.assertEqual(f["groups"][0]["known_loss"],20)
        self.assertIsNone(f["groups"][1]["item_id"])
        self.assertNotIn("private",str(result))
        self.assertEqual(scope.list_profit(),before)
        self.assertEqual(scope.get_settings(),settings)

    def test_inventory_intersection_exact_enabled_pool_no_delivery_record(self):
        scope = self.ctx.scope
        self.pool("exact")
        self.paid(scope,"already","exact")
        self.repo.begin_customer_delivery(self.uid,"already","exact","dummy-chat",self.ref,"exact",self.cid)
        self.paid(scope,"pending","exact")
        # An unbound legacy delivery row with the same deal reference is
        # ambiguous, not evidence of no delivery. Do not count that PAID row.
        self.paid(scope,"legacy-record","exact")
        with self.db.tx() as c:
            c.execute("INSERT INTO customer_deliveries(user_id,connection_id,playerok_deal_id,item_id,chat_id,secret_ref,created_at,updated_at) "
                      "VALUES (?,NULL,'legacy-record','exact','dummy-chat','legacy-private',?,?)",
                      (self.uid,self.at,self.at))
        self.pool("stock-left")
        self.paid(scope,"not-empty","stock-left")
        self.pool("disabled",available=False)
        scope.toggle_customer_delivery_item("disabled",False)
        self.paid(scope,"disabled-paid","disabled")
        self.pool("name:dummy",available=False)
        self.paid(scope,"name-paid","name:dummy")
        self.pool("*",available=False)
        self.paid(scope,"wildcard-paid","*")
        self.paid(scope,"not-exact-template","different-item")
        self.paid(self.scope(A).bind(self.other),"pending","exact")
        self.paid(self.scope(B).bind(self.foreign),"pending","exact")
        before = self.rows("SELECT id,status,deal_id FROM customer_delivery_stock_items")
        deliveries = self.rows("SELECT id,status FROM customer_deliveries")
        result = self.read()
        self.assertEqual(result["inventory"]["status"],"observed")
        self.assertEqual(result["inventory"]["groups"],[{"item_id":"exact","observed_paid":1,"verified_available":0}])
        self.assertNotIn("dummy",str(result))
        self.assertNotIn("pending",str(result))
        self.assertEqual(self.rows("SELECT id,status,deal_id FROM customer_delivery_stock_items"),before)
        self.assertEqual(self.rows("SELECT id,status FROM customer_deliveries"),deliveries)

    def test_owner_current_grant_and_visibility(self):
        self.assertTrue(self.service.miniapp_dashboard(A)["business_risks_available"])
        for actor,role in ((771410,"operator"),(771411,"analyst")):
            self.scope(A).team_member_add(actor,role)
            self.accept_team_invite(actor)
            with self.assertRaises(AccessDenied): self.read(actor)
        for cid in (self.other,self.foreign,0,True):
            with self.assertRaises((AccessDenied,ValueError)): self.read(cid=cid)
        self.scope(A).update_settings({"stats_visible":False})
        with self.assertRaises(AccessDenied): self.read()
        self.scope(A).update_settings({"stats_visible":True})
        for padded in (" a1 "," "):
            self.scope(A).set_connection_status(self.cid,"active",padded)
            with patch.object(UserScope,"sku_period_rows",side_effect=AssertionError("no financial read")), \
                    patch.object(UserScope,"business_risk_paid_pools",side_effect=AssertionError("no stock read")):
                with self.assertRaises(AccessDenied): self.read()
        self.scope(A).set_connection_status(self.cid,"active","dummy-shop")
        shop=self.scope(A).get_connection(self.cid)
        self.scope(A).replace_connection_credentials_ref(self.cid,shop.credentials_ref," ",verified_id=shop.playerok_account_id)
        with self.assertRaises(AccessDenied): self.read()

    def test_ambiguous_or_stale_selection_denies_before_financial_and_stock_reads(self):
        # The legacy repository falls back to the first store. This risk route
        # requires an explicit selection when multiple non-disabled stores exist.
        for selected in (None, self.foreign, str(self.cid), True):
            with self.subTest(selected=selected):
                self.scope(A).update_settings({"active_connection_id":selected})
                self.assertEqual(self.repo.active_connection_id(self.uid),self.cid)
                with patch.object(UserScope,"sku_period_rows") as financial, \
                        patch.object(UserScope,"business_risk_paid_pools") as stock:
                    with self.assertRaises(AccessDenied):
                        self.read()
                    financial.assert_not_called()
                    stock.assert_not_called()
                self.assertFalse(self.service.miniapp_dashboard(A)["business_risks_available"])
        self.scope(A).set_active_connection(self.cid)
        self.assertEqual(self.read()["connection_id"],self.cid)
        self.scope(A).set_connection_status(self.other,"disabled")
        self.scope(A).update_settings({"active_connection_id":None})
        self.assertEqual(self.read()["connection_id"],self.cid)
        self.assertTrue(self.service.miniapp_dashboard(A)["business_risks_available"])

    def test_no_cost_or_inventory_query_without_grants(self):
        self.repo.set_subscription_features(self.uid,[Feature.SALES_STATS.value])
        with patch.object(UserScope,"sku_period_rows",side_effect=AssertionError("no cost read")), \
                patch.object(UserScope,"business_risk_paid_pools",side_effect=AssertionError("no stock read")):
            result=self.read()
        self.assertEqual(result["financial"],{"status":"not_available"})
        self.assertEqual(result["inventory"],{"status":"not_available"})
        self.assertFalse(self.service.miniapp_dashboard(A)["business_risks_available"])

    def test_scope_change_mid_read_and_feature_revocation_discard(self):
        self.sale(self.ctx.scope,"loss","item",100,cost=90,fee=20)
        original=UserScope.sku_period_rows
        def switch(scope,start,end,limit):
            rows=original(scope,start,end,limit)
            self.scope(A).set_active_connection(self.other)
            return rows
        with patch.object(UserScope,"sku_period_rows",switch):
            with self.assertRaises(AccessDenied): self.read()
        self.scope(A).set_active_connection(self.cid)
        def revoke(scope,start,end,limit):
            rows=original(scope,start,end,limit)
            self.repo.set_subscription_features(self.uid,[Feature.SALES_STATS.value])
            return rows
        with patch.object(UserScope,"sku_period_rows",revoke):
            with self.assertRaises(AccessDenied): self.read()

    def test_ref_rotation_after_stock_read_discards_entire_result(self):
        original=UserScope.business_risk_paid_pools
        def rotate(scope,account):
            rows=original(scope,account)
            shop=self.scope(A).get_connection(self.cid)
            self.scope(A).replace_connection_credentials_ref(
                self.cid,shop.credentials_ref,"rotated-ref",verified_id=shop.playerok_account_id)
            return rows
        with patch.object(UserScope,"business_risk_paid_pools",rotate):
            with self.assertRaises(AccessDenied): self.read()

    def test_bounded_and_failed_source_not_zero(self):
        with patch.object(UserScope,"sku_period_rows",return_value=[{}]*(MAX_SOURCE_ROWS+1)), \
                patch.object(UserScope,"business_risk_paid_pools",side_effect=RuntimeError("private failure")):
            result=self.read()
        self.assertEqual(result["financial"]["status"],"period_too_large")
        self.assertIsNone(result["financial"]["negative_count"])
        self.assertEqual(result["inventory"],{"status":"unavailable"})
        self.assertNotIn("private failure",str(result))

    def test_signed_route_strict_query(self):
        async def run():
            config=replace(self.config,telegram_bot_token=TOKEN,mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config,self.service))) as client:
                path=f"/api/seller-tools/business-risks?connection_id={self.cid}"
                headers={"Authorization":"tma "+signed_init_data(A)}
                response=await client.get(path,headers=headers)
                self.assertEqual(response.status,200)
                self.assertIn("no-store",response.headers["Cache-Control"])
                self.assertEqual((await response.json())["connection_id"],self.cid)
                denied=await client.get(path,headers={"Authorization":"tma "+signed_init_data(B)})
                self.assertEqual(denied.status,403)
                for extra in ("&connection_id=2","&user_id=1","&days=30"):
                    self.assertEqual((await client.get(path+extra,headers=headers)).status,400)
                self.assertGreaterEqual((await client.get(path)).status,400)
        asyncio.run(run())


class TestBusinessRiskLegacyStock(StockFixture):
    def setUp(self):
        with tempfile.TemporaryDirectory() as old:
            for source in MIGRATIONS_DIR.glob("*.sql"):
                if source.name < "060":
                    (Path(old)/source.name).write_bytes(source.read_bytes())
            with patch("database.engine.MIGRATIONS_DIR",Path(old)):
                super().setUp()

    def test_unverified_legacy_inventory_suppresses_signal_not_zero(self):
        scope=self.ctx.scope
        scope.set_customer_delivery_item("exact",self.ref)
        with self.db.tx() as c:
            c.execute("UPDATE customer_delivery_items SET stock_mode='pool' WHERE user_id=? AND item_id='exact'",(self.uid,))
            c.execute("INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,secret_ref,status,created_at,updated_at) "
                      "VALUES (?,?,'exact','legacy-private','available','t','t')",(self.uid,self.cid))
        self.assertIn("060_stock_history",self.db.migrate())
        # Observe payment using current application code only after schema upgrade;
        # legacy inventory remains unverified independently of payment provenance.
        scope.record_deal("waiting","PAID",item_id="exact",paid_at=iso(self.now-timedelta(days=1)),historical=True)
        service=object.__new__(BotService)
        service.perms=self.perms
        service.repo=self.repo
        result=asyncio.run(service.miniapp_business_risks(A,self.cid))
        self.assertEqual(result["inventory"],{"status":"unverified_history","groups":[],"truncated":False})
        self.assertNotIn("legacy-private",str(result))


def test_unobserved_or_malformed_amounts_and_dates_are_not_negative():
    start,end="2026-01-01T00:00:00Z","2026-02-01T00:00:00Z"
    rows=[{"success_at":"2026-01-03T00:00:00Z","price":10,"transaction_fee":20,"cost_price":100},
          {"success_at":"2026-01-04T00:00:00Z","price":None,"cost_price":None},
          {"success_at":"2026-01-99T00:00:00Z","price":10,"transaction_fee":1,"cost_price":100}]
    result=observed_negative_sales(rows,start,end)
    assert result["observed_sales"]==2
    assert result["known_contribution_count"]==0
    assert result["unknown_contribution_count"]==2
    assert result["invalid_date_count"]==1
    assert result["negative_count"] is None
    assert result["known_loss"] is None
