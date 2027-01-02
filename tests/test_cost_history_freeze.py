"""New preferences cannot rewrite historical cost facts; explicit item corrections are scoped."""
import asyncio
from unittest.mock import AsyncMock, patch

from core.permissions import Feature
from database.models import Plan
from tests.base import A, B
from tests.test_bot_service import ServiceBase


class CostHistoryFreezeTests(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.first = self.connect_test_account(A, "cost-store-one")
        self.second = self.connect_test_account(A, "cost-store-two")
        self.other = self.connect_test_account(B, "cost-other-seller")
        self.ctx = self.perms.authorize(A, Feature.PROFIT).for_connection(self.first)
        self.shop = self.ctx.scope
        self.shop2 = self.shop.bind(self.second)
        self.other_shop = self.perms.authorize(B, Feature.PROFIT).for_connection(self.other).scope
        self.shop.set_active_connection(self.first)

    def sale(self, key, item, scope=None, price=100):
        scope = scope or self.shop
        scope.record_deal(key, "CONFIRMED", price=price, item_id=item,
                          success_at="2026-11-30T12:00:00Z", historical=True, amount_basis="net")
        return scope.get_deal_by_playerok_id(key).id

    def test_default_set_and_off_preserve_recorded_costs_and_unknown_history(self):
        known = self.sale("known", "x")
        # Simulate a historical default-derived record written before the fix.
        with self.db.tx() as c:
            c.execute("INSERT INTO profit_records(user_id,deal_id,cost_price,profit,is_default) VALUES (?,?,?,?,1)",
                      (self.shop.user_id, known, 10, 90))
        uncosted = self.sale("uncosted", "y")
        self.sale("same-store", "x", self.shop2)
        self.sale("other", "x", self.other_shop)
        before = self.shop.list_profit()
        self.assertIn("История продаж не изменена", self.svc.set_default_cost(A, "45").text)
        self.assertEqual(self.shop.get_settings()["cost_default"], 45)
        self.assertIsNone(self.shop.get_profit(uncosted))
        self.svc.profit_report(A, "month")
        self.assertEqual(self.shop.list_profit(), before)
        self.assertEqual(self.shop2.list_profit(), [])
        self.assertEqual(self.other_shop.list_profit(), [])
        self.assertIn("сохранена", self.svc.set_default_cost(A, "off").text)
        self.assertEqual(self.shop.list_profit(), before)
        self.assertIsNone(self.shop.get_settings().get("cost_default"))

    def test_selected_item_correction_does_not_apply_unrelated_defaults(self):
        selected = self.sale("selected", "x")
        manual = self.sale("manual", "x")
        self.shop.set_profit(manual, 99)
        different = self.sale("different", "y")
        missing_price = self.sale("no-price", "x", price=None)
        other_store = self.sale("same-item", "x", self.shop2)
        other_seller = self.sale("same-item", "x", self.other_shop)
        self.shop.set_catalog_item_cost_default("y", 22, 22, "RUB")
        self.shop.update_settings({"cost_default": 30, "cost_by_item": {"y": 22}})
        self.assertEqual(self.shop.apply_item_costs({"x": 0}, selected_only=True), 1)
        self.assertEqual(self.shop.get_profit(selected)["cost_price"], 0)
        self.assertEqual(self.shop.get_profit(manual)["cost_price"], 99)
        self.assertIsNone(self.shop.get_profit(different))
        self.assertIsNone(self.shop.get_profit(missing_price))
        self.assertIsNone(self.shop2.get_profit(other_store))
        self.assertIsNone(self.other_shop.get_profit(other_seller))
        self.assertEqual(self.shop.apply_item_costs({"x": 0}, selected_only=True), 0)

    def test_selected_item_replaces_default_record_but_not_manual_rows(self):
        deal = self.sale("historical", "x")
        self.assertEqual(self.shop.apply_item_costs({}, 10), 1)
        self.assertEqual(self.shop.apply_item_costs({}, 15), 0)
        self.assertEqual(self.shop.get_profit(deal)["cost_price"], 10)
        self.assertEqual(self.shop.apply_item_costs({"x": 7}, selected_only=True), 1)
        self.assertEqual(self.shop.get_profit(deal)["cost_price"], 7)

    def test_miniapp_single_cost_and_removal_only_touch_selected_item(self):
        chosen = self.sale("chosen", "x")
        unrelated = self.sale("unrelated", "y")
        self.shop.set_catalog_item_cost_default("y", 20, 20, "RUB")
        client = AsyncMock()
        client.get_item.return_value = {"id": "x"}
        with patch.object(self.svc, "_api", new=AsyncMock(return_value=(self.ctx, self.first, client))):
            result = asyncio.run(self.svc.miniapp_item_cost_set(A, "x", "12"))
            self.assertTrue(result["success"])
            self.assertEqual(self.shop.get_profit(chosen)["cost_price"], 12)
            self.assertIsNone(self.shop.get_profit(unrelated))
            asyncio.run(self.svc.miniapp_item_cost_set(A, "x", None))
        self.assertIsNone(self.shop.catalog_item_cost("x"))
        self.assertEqual(self.shop.get_profit(chosen)["cost_price"], 12)

    def test_stale_other_store_reference_cannot_be_bulk_corrected(self):
        sale = self.sale("other-store", "x", self.shop2)
        self.assertIsNone(self.shop.get_deal_ref(sale))
        reply = self.svc.cost_item_apply(A, f"{sale}_10")
        self.assertNotIn("✅", reply.text)
        self.assertIsNone(self.shop2.get_profit(sale))

    def test_ingest_replays_do_not_invent_current_default_cost(self):
        self.svc.set_default_cost(A, "45")
        for key, stamp, historical in (("old", "2026-11-01T12:00:00Z", True),
                                       ("unknown-date", None, True),
                                       ("new-observed", "2026-12-01T12:00:00Z", False)):
            self.shop.record_deal(key, "CONFIRMED", price=80, item_id="x", success_at=stamp,
                                  historical=historical, amount_basis="net")
            self.shop.record_deal(key, "CONFIRMED", price=80, item_id="x", success_at=stamp,
                                  historical=historical, amount_basis="net")
        self.assertEqual(self.shop.list_profit(), [])
