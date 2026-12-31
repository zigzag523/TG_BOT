"""Synthetic SDK events through the normal local ingestion and service paths."""
import asyncio
import sqlite3
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PlayerokAPI.types import Deal

from core.permissions import Feature
from database.models import Plan
from playerok.client import PlayerokClient, _deal_dict
from playerok.listener import ingest_deal
from tests.base import A, B
from tests.test_bot_service import ServiceBase


class SaleCostVersions(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.shop = self.scope(A).bind(self.connect_test_account(A, "one"))
        self.second = self.scope(A).bind(self.connect_test_account(A, "two"))
        self.shop.set_active_connection(self.shop.connection_id)

    def save(self, amount, shop=None):
        (shop or self.shop).set_catalog_item_cost_default("x", amount, amount, "RUB")

    def event(self, key, **fields):
        return _deal_dict(Deal.from_dict({
            "id": key, "status": "CONFIRMED", "direction": "OUT",
            "completedAt": self.now.isoformat(), "item": {"id": "x", "name": "fixture"},
            "transaction": {"value": "80", "fee": "20"}, **fields,
        }))

    def sale(self, key, shop=None, historical=False, **fields):
        shop = shop or self.shop
        ingest_deal(shop, self.event(key, **fields), historical=historical)
        return shop.get_deal_by_playerok_id(key).id

    def test_late_arrival_uses_event_time_inclusive_boundary_and_clear(self):
        self.save(11)
        self.now += timedelta(microseconds=500000)
        self.save(23)
        self.now += timedelta(seconds=1)
        self.shop.clear_catalog_item_cost_default("x")
        for key, stamp, expected in [
            ("older", "2026-12-01T11:59:59Z", None),
            ("late", "2026-12-01T12:00:00.499999Z", 11),
            ("boundary", "2026-12-01T15:00:00.500+03:00", 23),
            ("cleared", self.now.isoformat(), None),
        ]:
            record = self.shop.get_profit(self.sale(key, completedAt=stamp))
            self.assertEqual(record and record["cost_price"], expected, key)
        self.save(0)
        self.assertEqual(self.shop.get_profit(self.sale("free"))["cost_price"], 0)

    def test_store_and_seller_isolation_even_with_same_listing_and_deal(self):
        self.save(10)
        self.save(20, self.second)
        other = self.scope(B).bind(self.connect_test_account(B, "other"))
        for shop, cost in [(self.shop, 10), (self.second, 20), (other, None)]:
            record = shop.get_profit(self.sale("same", shop))
            self.assertEqual(record and record["cost_price"], cost)
        self.shop.set_connection_status(self.shop.connection_id, "active", "replacement")
        self.assertIsNone(self.shop.get_profit(self.sale("replacement")))

    def test_unproved_timestamps_history_and_replays_stay_unknown(self):
        self.save(12)
        for i, stamp in enumerate([None, "bad", "2026-12-01", "2026-12-01T12:00:00",
                                   "2026-12-01T12:00:01Z"]):
            self.sale(str(i), completedAt=stamp, createdAt=self.now.isoformat())
        self.sale("history", historical=True)
        self.sale("history")
        self.sale("0")
        self.sale("missing", transaction=None)
        self.sale("quantity", quantity={"quantity": 2, "totalMinor": 10000})
        dto = self.event("fallback", completedAt=None)
        PlayerokClient._apply_deal_details(dto, {}, {"updatedAt": self.now.isoformat()})
        self.assertTrue(dto["completed_at"])
        ingest_deal(self.shop, dto)
        self.assertEqual(self.shop.list_profit(), [])

    def test_legacy_preferences_and_current_catalog_row_do_not_seed_versions(self):
        self.shop.update_settings({"cost_default": 7, "cost_by_item": {"x": 9}})
        with self.db.tx() as c:
            c.execute("INSERT INTO playerok_item_cost_defaults "
                      "VALUES (?,?,'x',18,18,'RUB',NULL,'2026-10-01T00:00:00Z')",
                      (self.shop.user_id, self.shop.connection_id))
        self.assertIsNone(self.shop.get_profit(self.sale("legacy")))

    def test_first_confirmation_preserves_snapshot_then_manual_correction(self):
        self.save(12)
        pk = self.sale("paid", status="PAID")
        self.assertIsNone(self.shop.get_profit(pk))
        self.assertEqual(ingest_deal(self.shop, self.event("paid")), "updated")
        self.now += timedelta(seconds=1)
        self.save(30)
        self.sale("paid")
        self.assertEqual(self.shop.get_profit(pk)["cost_price"], 12)
        self.assertEqual(self.shop.apply_item_costs({"x": 44}, selected_only=True), 0)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT v.cost_price_rub FROM profit_records p "
                                       "JOIN item_cost_versions v ON v.id=p.cost_version_id").fetchone()[0], 12)
        self.shop.set_profit(pk, 15)
        self.sale("paid")
        self.assertEqual(self.shop.get_profit(pk)["cost_price"], 15)
        with self.db.tx(write=False) as c:
            self.assertEqual(tuple(c.execute("SELECT cost_version_id,cost_event_at FROM profit_records").fetchone()),
                             (None, None))

    def test_mocked_seller_confirmation_and_read_only_net_and_gross(self):
        ctx = self.perms.authorize(A, Feature.PROFIT).for_connection(self.shop.connection_id)
        client = AsyncMock()
        client.get_item.return_value = {"id": "x"}
        with patch.object(self.svc, "_api", new=AsyncMock(return_value=(ctx, self.shop.connection_id, client))):
            preview = asyncio.run(self.svc.miniapp_cost_preview(A, [{"id": "x", "cost_price": 10}]))
            self.assertIsNone(self.shop.catalog_item_cost("x"))
            asyncio.run(self.svc.miniapp_cost_confirm(A, preview["confirmation_token"]))
        self.sale("net", transaction={"value": "80"})
        self.sale("gross")
        self.sale("unknown", historical=True)

        def snapshot():
            with self.db.tx(write=False) as c:
                return [list(map(tuple, c.execute("SELECT * FROM " + table + " ORDER BY id")))
                        for table in ("profit_records", "item_cost_versions")]

        self.now += timedelta(minutes=1)
        before = snapshot()
        self.svc.profit_report(A, "month")
        totals = asyncio.run(self.svc.miniapp_financials(A, 30))["profit"]
        self.assertEqual((totals["net_profit"], totals["missing_cost"]), (140, 1))
        self.assertEqual(snapshot(), before)

    def test_mocked_sdk_subscription_after_explicit_item_correction(self):
        old = self.sale("previous", historical=True)
        self.assertIn("✅", self.svc.cost_item_apply(A, f"{old}_17").text)
        self.now += timedelta(seconds=1)
        account = Mock()
        listener = account.listener.return_value
        handlers = {}
        listener.on.side_effect = lambda kind: lambda callback: handlers.setdefault(kind, callback)
        results = []

        async def run():
            from PlayerokAPI import EventType
            event = SimpleNamespace(deal=Deal.from_dict({
                "id": "subscription", "direction": "OUT", "status": "CONFIRMED",
                "completedAt": self.now.isoformat(), "item": {"id": "x"},
                "transaction": {"value": "80"},
            }))
            await handlers[EventType.DEAL_UPDATED](event)
            await handlers[EventType.DEAL_UPDATED](event)

        async def receive(dto):
            results.append(ingest_deal(self.shop, dto))

        listener.run = run
        asyncio.run(PlayerokClient(account, None).run_deal_events(receive))
        self.assertEqual(results, ["new", "duplicate"])
        pk = self.shop.get_deal_by_playerok_id("subscription").id
        self.assertEqual(self.shop.get_profit(pk)["cost_price"], 17)
        self.assertEqual(self.shop.get_profit(old)["cost_price"], 17)

    def test_mismatched_item_and_preexisting_record_are_protected(self):
        self.save(10)
        pk = self.sale("mismatch", status="PAID", item={"id": "other"})
        self.sale("mismatch")
        self.assertIsNone(self.shop.get_profit(pk))
        pk = self.sale("manual", status="PAID")
        self.shop.set_profit(pk, 42)
        self.sale("manual")
        self.assertEqual(self.shop.get_profit(pk)["cost_price"], 42)

    def test_capture_failure_rolls_back_deal(self):
        self.save(10)
        with self.db.tx() as c:
            c.execute("CREATE TRIGGER fail_insert BEFORE INSERT ON profit_records "
                      "BEGIN SELECT RAISE(ABORT, 'test rollback'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.sale("atomic")
        self.assertIsNone(self.shop.get_deal_by_playerok_id("atomic"))
