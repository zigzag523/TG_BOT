"""Financial report reads must never backfill or reprice profit records."""
import asyncio
from unittest.mock import AsyncMock, patch

from core.permissions import Feature
from database.models import Plan
from playerok.listener import ingest_deal
from playerok.client import _deal_dict
from tests.base import A, B
from tests.test_bot_service import ServiceBase


class FinancialReportReadOnlyTests(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.PRO)
        self.cid = self.connect_test_account(A, "readonly-shop")
        self.other_cid = self.connect_test_account(B, "other-shop")
        self.scope_a = self.scope(A).bind(self.cid)
        self.scope_b = self.scope(B).bind(self.other_cid)
        self.sale("unrecorded")
        self.scope_a.update_settings({"cost_default": 10})

    def sale(self, key, scope=None):
        scope = scope or self.scope_a
        raw = {"id": key, "direction": "OUT", "status": "CONFIRMED",
               "item": {"id": "listing", "name": "Fixture"},
               "completedAt": "2026-11-30T12:00:00Z",
               "transaction": {"value": "80", "fee": "20"}}
        ingest_deal(scope, _deal_dict(raw), historical=True)

    def test_profit_and_costing_list_reads_leave_cost_unknown(self):
        report = self.svc.profit_report(A, "month")
        self.assertIn("Без себестоимости: 1", report.text)
        costing = self.svc.profit_sales(A)
        self.assertIn("себестоимость не указана", costing.text)
        self.assertEqual(self.scope_a.list_profit(), [])

    def test_period_and_catalog_analytics_leave_cost_unknown(self):
        period = asyncio.run(self.svc.miniapp_financials(A, 30))
        self.assertEqual(period["profit"]["missing_cost"], 1)
        self.assertEqual(period["profit"]["costed_count"], 0)
        self.assertIsNone(period["profit"]["net_profit"])
        ctx = self.perms.authorize(A, Feature.ITEMS_LIST).for_connection(self.cid)
        with patch.object(self.svc, "_api", new=AsyncMock(return_value=(ctx, self.cid, object()))), \
                patch.object(self.svc, "_fetch_all_items", new=AsyncMock(return_value=[])):
            catalog = asyncio.run(self.svc.miniapp_analytics(A))
        self.assertEqual(catalog["all_time"]["missing_cost"], 1)
        self.assertEqual(catalog["all_time"]["costed_count"], 0)
        self.assertIsNone(catalog["all_time"]["net_profit"])
        self.assertEqual(self.scope_a.list_profit(), [])

    def test_multistore_report_does_not_write_or_present_partial_profit_as_complete(self):
        self.sale("recorded")
        self.scope_a.set_profit(self.scope_a.get_deal_by_playerok_id("recorded").id, 30)
        before = self.scope_a.list_profit()
        other_store = self.scope_a.bind(self.connect_test_account(A, "readonly-shop-2"))
        self.sale("other-store", other_store)
        other_store.set_profit(other_store.get_deal_by_playerok_id("other-store").id, 20)
        store_before = other_store.list_profit()
        self.sale("other-seller", self.scope_b)
        self.scope_b.update_settings({"cost_default": 15})
        result = asyncio.run(self.svc.miniapp_accounts_analytics(A))
        self.assertEqual(result["aggregate"]["sales_count"], 3)
        self.assertIsNone(result["aggregate"]["profit"])
        self.assertEqual(self.scope_a.list_profit(), before)
        self.assertEqual(other_store.list_profit(), store_before)
        self.assertEqual(self.scope_b.list_profit(), [])
        # Completing the missing explicit cost enables the portfolio total.
        self.scope_a.set_profit(self.scope_a.get_deal_by_playerok_id("unrecorded").id, 10)
        result = asyncio.run(self.svc.miniapp_accounts_analytics(A))
        self.assertEqual(result["aggregate"]["profit"], 180)

    def test_read_after_explicit_default_setting_change_preserves_recorded_history(self):
        # Explicit application is a write; reads do not replay it.
        self.assertEqual(self.scope_a.apply_item_costs({}, 10), 1)
        before = self.scope_a.list_profit()
        self.assertEqual(before[0]["cost_price"], 10)
        self.sale("still-unknown")
        self.scope_a.update_settings({"cost_default": 15})
        self.svc.profit_report(A, "month")
        self.svc.profit_sales(A)
        result = asyncio.run(self.svc.miniapp_financials(A, 30))
        self.assertEqual(self.scope_a.list_profit(), before)
        self.assertEqual(result["profit"]["costed_count"], 1)
        self.assertEqual(result["profit"]["missing_cost"], 1)
        self.assertEqual(result["profit"]["net_profit"], 70)
