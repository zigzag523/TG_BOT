"""Owner-selected general cost versions through the command and real local DTO ingest."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.handlers.commands import cost_default
from database.models import Plan
from modules.pricing import PricingService
from playerok.client import _deal_dict
from playerok.listener import ingest_deal
from tests.base import A, B
from tests.test_bot_service import ServiceBase


class ShopSaleCost(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.first = self.scope(A).bind(self.connect_test_account(A, "first-shop"))
        self.second = self.scope(A).bind(self.connect_test_account(A, "second-shop"))
        self.first.set_active_connection(self.first.connection_id)

    def command(self, value):
        message = SimpleNamespace(from_user=SimpleNamespace(id=A))
        with patch("bot.handlers.commands._send", new_callable=AsyncMock) as send:
            asyncio.run(cost_default(message, SimpleNamespace(args=f"sales {value}"), self.svc))
        return send.await_args.args[1].text

    def sale(self, key, item="x", scope=None, historical=False, **fields):
        scope = scope or self.first
        dto = _deal_dict({"id": key, "direction": "OUT", "status": "CONFIRMED",
                          "item": {"id": item}, "transaction": {"value": "80"},
                          "completedAt": self.now.isoformat(), **fields})
        ingest_deal(scope, dto, historical=historical)
        row = scope.get_profit(scope.get_deal_by_playerok_id(key).id)
        return row and row["cost_price"]

    def snapshot(self):
        with self.db.tx(write=False) as c:
            return [list(map(tuple, c.execute("SELECT * FROM " + table + " ORDER BY id")))
                    for table in ("profit_records", "item_cost_versions")]

    def test_inclusive_boundary_delayed_confirmation_and_disable(self):
        self.assertIn("✅", self.command("12,50"))
        self.now += timedelta(microseconds=100)
        self.command("0")
        self.now += timedelta(seconds=1)
        self.command("off")
        for key, stamp, expected in [
            ("before", "2026-12-01T11:59:59Z", None),
            ("first", "2026-12-01T12:00:00Z", 12.5),
            ("late", "2026-12-01T12:00:00.000099Z", 12.5),
            ("exact", "2026-12-01T15:00:00.000100+03:00", 0),
            ("off", self.now.isoformat(), None),
        ]:
            self.assertEqual(self.sale(key, completedAt=stamp), expected, key)

    def test_item_priority_and_explicit_clear_blocks_fallback(self):
        self.first.set_catalog_item_cost_default("x", 15, 15, "RUB")
        self.now += timedelta(seconds=1)
        self.command("30")
        self.assertEqual(self.sale("specific"), 15)
        self.assertEqual(self.sale("generic", "y"), 30)
        self.first.clear_catalog_item_cost_default("x")
        self.assertIsNone(self.sale("cleared"))
        self.command("40")
        self.assertIsNone(self.sale("still-cleared"))
        self.first.set_catalog_item_cost_default("x", 0, 0, "RUB")
        self.command("off")
        self.assertEqual(self.sale("free"), 0)
        self.assertIsNone(self.sale("without", "y"))

    def test_floor_setting_remains_separate_for_both_stores(self):
        self.svc.set_default_cost(A, "50")
        self.first.update_settings({"commission_default": 20})
        self.assertIsNone(self.sale("legacy"))
        self.command("10")
        for shop in (self.first, self.second):
            self.assertEqual(PricingService.profit_floor(shop.get_settings(), "x", 30), 100)
        self.svc.set_default_cost(A, "off")
        self.assertEqual(self.sale("same"), 10)
        self.assertIsNone(self.sale("same", scope=self.second))
        self.second.set_active_connection(self.second.connection_id)
        self.command("20")
        self.assertEqual(self.sale("next", scope=self.second), 20)
        self.assertEqual(self.sale("next"), 10)
        self.assertNotIn("cost_default", self.first.get_settings())

    def test_no_fallback_owner_mismatch_or_changed_selection(self):
        self.first.update_settings({"active_connection_id": None})
        reply = self.svc.set_default_cost(A, "sales 15")
        self.assertNotIn("✅", reply.text)
        self.assertEqual(reply.menu[0][1], f"m:acc:switch:{self.first.connection_id}")
        self.svc.account_switch(A, str(self.first.connection_id))
        self.assertEqual(self.first.get_settings()["active_connection_id"], self.first.connection_id)
        self.second.set_active_connection(self.second.connection_id)
        with self.assertRaises(ValueError):
            self.first.set_shop_sale_cost(A, "first-shop", 20)
        with self.assertRaises(ValueError):
            self.second.set_shop_sale_cost(B, "second-shop", 20)
        for invalid in ("-1", "NaN", "1.001", "1000000001", "off 45"):
            self.assertNotIn("✅", self.command(invalid))
        self.assertEqual(self.snapshot(), [[], []])

    def test_pending_and_disabled_stale_account_cannot_write_or_clear(self):
        self.command("10")
        self.first.set_catalog_item_cost_default("x", 20, 20, "RUB")
        before = self.snapshot()
        for status in ("pending", "disabled"):
            self.first.set_connection_status(self.first.connection_id, status)
            self.assertNotIn("✅", self.command("60"))
            self.assertNotIn("✅", self.command("off"))
            with self.assertRaises(ValueError):
                self.first.set_shop_sale_cost(A, "first-shop", 50)
            with self.assertRaises(ValueError):
                self.first.set_catalog_item_cost_default("x", 44, 44, "RUB")
            with self.assertRaises(ValueError):
                self.first.clear_catalog_item_cost_default("x")
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.first.catalog_item_cost_defaults(), {"x": 20})
        self.first.set_connection_status(self.first.connection_id, "active", "first-shop")
        self.assertEqual(self.sale("restored"), 20)
        self.assertEqual(self.sale("restored-general", "y"), 10)

    def test_replacement_does_not_inherit_or_correct_old_shop_cost(self):
        self.command("10")
        self.assertEqual(self.sale("prior"), 10)
        self.first.set_connection_status(self.first.connection_id, "active", "replacement")
        with self.assertRaises(ValueError):
            self.first.set_shop_sale_cost(A, "first-shop", 99)
        self.assertIsNone(self.sale("unknown", "y"))
        self.command("31")
        self.assertEqual(self.sale("new", "y"), 31)
        self.assertEqual(self.first.apply_item_costs({"x": 45}, selected_only=True), 0)
        self.assertEqual(self.sale("prior"), 10)

    def test_history_read_replay_and_explicit_correction(self):
        self.command("11")
        self.assertIsNone(self.sale("history", "h", historical=True))
        self.assertIsNone(self.sale("unknown", "u", completedAt=None))
        self.assertIsNone(self.sale("unknown", "u"))
        self.assertIsNone(self.sale("missing-item", ""))
        original = self.now.isoformat()
        self.assertEqual(self.sale("captured"), 11)
        self.sale("manual")
        pk = self.first.get_deal_by_playerok_id("manual").id
        self.first.set_profit(pk, 42)
        self.now += timedelta(minutes=1)
        self.command("22")
        self.assertEqual(self.sale("captured", completedAt=original), 11)
        self.assertEqual(self.first.apply_item_costs({"x": 99}), 0)
        before = self.snapshot()
        self.svc.profit_report(A, "month")
        totals = asyncio.run(self.svc.miniapp_financials(A, 30))["profit"]
        self.assertEqual((totals["net_profit"], totals["missing_cost"]), (107, 3))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.first.apply_item_costs({"x": 19}, selected_only=True), 1)
        self.assertEqual(self.sale("captured"), 19)
        self.assertEqual(self.first.get_profit(pk)["cost_price"], 42)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM profit_records WHERE cost_version_id IS NOT NULL "
                                       "OR cost_event_at IS NOT NULL").fetchone()[0], 0)
