from __future__ import annotations

import asyncio
import unittest

from core.permissions import Feature
from database.models import Plan
from modules.automation import AutomationRunner
from modules.pricing import PricingService
from modules.recreate_schedule import RecreateSchedule
from tests.base import A, Base


class TestMultiAccount(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)

    def _conn(self, ref: str, account: str) -> int:
        ctx = self.perms.authorize_basic(A)
        c = ctx.scope.add_connection(ref, 3)
        ctx.scope.set_connection_status(c.id, "active", account)
        return c.id

    def test_deals_stats_and_active_switch_are_separated(self):
        c1, c2 = self._conn("r1", "acc-1"), self._conn("r2", "acc-2")
        uid = self.repo.find_user_by_telegram_id(A).id
        self.repo.scope(uid, c1).record_deal("d1", "CONFIRMED", "x", 100, success_at="2026-12-01T10:00:00Z")
        self.repo.scope(uid, c2).record_deal("d2", "CONFIRMED", "y", 40, success_at="2026-12-01T11:00:00Z")
        s1, s2 = self.repo.scope(uid, c1), self.repo.scope(uid, c2)
        self.assertEqual(s1.period_summary("success_at", "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z")[:2], (1, 100.0))
        self.assertEqual(s2.period_summary("success_at", "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z")[:2], (1, 40.0))
        self.assertEqual(len(self.repo.scope(uid).list_deals()), 2)           # без привязки — всё
        self.assertEqual(self.perms.authorize_basic(A).scope.connection_id, c1)   # активный по умолчанию — первый
        self.assertTrue(self.scope(A).set_active_connection(c2))
        self.assertEqual(self.perms.authorize(A, Feature.ITEMS_LIST).scope.connection_id, c2)

    def test_catalog_cache_costs_and_popularity_are_connection_scoped(self):
        c1, c2 = self._conn("r1", "acc-1"), self._conn("r2", "acc-2")
        uid = self.repo.find_user_by_telegram_id(A).id
        s1, s2 = self.repo.scope(uid, c1), self.repo.scope(uid, c2)

        s1.catalog_cache_put("games:query", {"games": [{"id": "g1"}]})
        self.assertEqual(s1.catalog_cache_get("games:query")["games"][0]["id"], "g1")
        self.assertIsNone(s2.catalog_cache_get("games:query"))

        s1.set_catalog_item_cost_default("same-item", 90, 1, "USDT", 90)
        s2.set_catalog_item_cost_default("same-item", 120, 120, "RUB", None)
        s1.record_deal("d1", "CONFIRMED", "Card 1", 200, item_id="same-item")
        s2.record_deal("d2", "CONFIRMED", "Card 2", 200, item_id="same-item")
        self.assertEqual(s1.apply_item_costs({}, None), 1)
        self.assertEqual(s2.apply_item_costs({}, None), 1)
        self.assertEqual(s1.list_profit()[0]["cost_price"], 90)
        self.assertEqual(s2.list_profit()[0]["cost_price"], 120)

        usage = dict(game_id="g1", game_name="Game", category_id="c1", category_name="Category",
                     obtaining_type_id="o1", obtaining_name="Instant")
        eu = [{"id": "region-eu", "field": "region", "value": "eu", "group": "Region", "label": "Europe"}]
        us = [{"id": "region-us", "field": "region", "value": "us", "group": "Region", "label": "USA"}]
        s1.catalog_usage_record(**usage, options=eu)
        s1.catalog_usage_record(**usage, options=eu)
        s1.catalog_usage_record(**usage, options=us)
        popular = s1.catalog_usage_popular()
        self.assertEqual(len(popular), 2)  # разные регионы — разные позиции каталога
        eu_row = next(row for row in popular if 'region-eu' in row["options_json"])
        self.assertEqual(eu_row["selected_count"], 2)
        self.assertEqual(s2.catalog_usage_popular(), [])

    def test_account_keys_and_foreign_connection(self):
        c1, c2 = self._conn("r1", "acc-1"), self._conn("r2", "acc-2")
        uid = self.repo.find_user_by_telegram_id(A).id
        self.repo.scope(uid, c1).update_settings({"balance": {"at": "x", "available": "5"}})
        self.assertNotIn("balance", self.repo.scope(uid, c2).get_settings())
        self.assertFalse(self.scope(A).set_active_connection(9999))

    def test_limits_by_plan_and_reconnect_keeps_all_account_state(self):
        cfg = self.config
        self.assertEqual((cfg.connection_limit("START"), cfg.connection_limit("PRO"), cfg.connection_limit("ULTRA")), (1, 3, 5))
        c1 = self._conn("r1", "acc-1")
        uid = self.repo.find_user_by_telegram_id(A).id
        old = self.repo.scope(uid, c1)
        old.record_deal("d1", "CONFIRMED", "x", 100, success_at="2026-12-01T10:00:00Z")
        old.set_customer_delivery_item("item-1", "secret-ref")
        old.save_item_metric_snapshots([{"id": "item-1", "views_counter": 8}])
        self.assertIsNotNone(old.competitor_watch_add("public-item", "monitor", 100))
        draft_id = old.listing_draft_create(c1, "source-item", "draft-secret")
        old.update_settings({"balance": {"available": 12, "at": "2026-12-01T10:00:00Z"}})
        self.assertTrue(old.claim_event("auto_confirm", "d1"))
        self.assertTrue(old.claim_excel_import_row(c1, "hash-1", 1, "item"))

        self.repo.scope(uid).set_connection_status(c1, "disabled", clear_credentials_ref=True)
        c2 = self._conn("r1b", "acc-1")                       # тот же аккаунт Playerok подключён заново
        new = self.repo.scope(uid, c2)
        self.assertEqual(len(new.list_deals()), 1)
        self.assertEqual(new.get_customer_delivery_item("item-1")["secret_ref"], "secret-ref")
        self.assertEqual(new.item_metric_history()[0]["views"], 8)
        self.assertEqual(new.competitor_watches()[0]["label"], "monitor")
        self.assertEqual(new.listing_draft_get(draft_id)["connection_id"], c2)
        self.assertEqual(new.get_settings()["balance"]["available"], 12)
        self.assertFalse(new.claim_event("auto_confirm", "d1"))
        self.assertFalse(new.claim_excel_import_row(c2, "hash-1", 1, "item"))

    def test_price_and_customer_delivery_queues_are_isolated_by_connection(self):
        c1, c2 = self._conn("r1", "acc-1"), self._conn("r2", "acc-2")
        uid = self.repo.find_user_by_telegram_id(A).id
        s1, s2 = self.repo.scope(uid, c1), self.repo.scope(uid, c2)

        p1 = s1.price_enqueue("same-item-id", 100, 90, "manual")
        p2 = s2.price_enqueue("same-item-id", 100, 80, "manual")
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)  # одинаковые ID разных магазинов не конфликтуют
        self.assertIsNone(s1.price_enqueue("same-item-id", 100, 70, "manual"))
        self.assertEqual([r["id"] for r in s1.price_list()], [p1])
        self.assertEqual([r["id"] for r in s2.price_list()], [p2])
        self.assertEqual([r["id"] for r in s1.price_claim_due(10, "2026-12-01T11:00:00Z")], [p1])
        self.assertEqual([r["id"] for r in s2.price_claim_due(10, "2026-12-01T11:00:00Z")], [p2])

        s1.set_customer_delivery_item("item", "secret1")
        s2.set_customer_delivery_item("item", "secret2")
        d1, made1 = self.repo.begin_customer_delivery(uid, "same-deal-id", "item", "chat", "secret1",
                                                      connection_id=c1)
        d2, made2 = self.repo.begin_customer_delivery(uid, "same-deal-id", "item", "chat", "secret2",
                                                      connection_id=c2)
        self.assertTrue(made1 and made2)
        self.assertNotEqual(d1, d2)
        self.repo.finish_customer_delivery(d1, uid, "failed", "interrupted_before_send", connection_id=c1)
        self.repo.finish_customer_delivery(d2, uid, "failed", "interrupted_before_send", connection_id=c2)
        self.assertEqual(self.repo.due_customer_deliveries(uid, connection_id=c1), [d1])
        self.assertEqual(self.repo.due_customer_deliveries(uid, connection_id=c2), [d2])
        self.assertEqual(self.repo.get_customer_delivery(uid, "same-deal-id", c1)["secret_ref"], "secret1")
        self.assertEqual(self.repo.get_customer_delivery(uid, "same-deal-id", c2)["secret_ref"], "secret2")


    def test_external_ids_and_account_bound_settings_are_independent(self):
        c1, c2 = self._conn("r1", "acc-1"), self._conn("r2", "acc-2")
        uid = self.repo.find_user_by_telegram_id(A).id
        s1, s2 = self.repo.scope(uid, c1), self.repo.scope(uid, c2)

        self.assertEqual(s1.record_deal("same-deal", "PAID", "Shop 1", 100, item_id="same-item"), "new")
        self.assertEqual(s2.record_deal("same-deal", "PAID", "Shop 2", 200, item_id="same-item"), "new")
        self.assertEqual(s1.get_deal_by_playerok_id("same-deal").item_name, "Shop 1")
        self.assertEqual(s2.get_deal_by_playerok_id("same-deal").item_name, "Shop 2")
        self.assertEqual(s1.record_deal("same-deal", "PAID", "Shop 1", 100), "duplicate")

        s1.items_cache_upsert([{"id": "same-item", "name": "Shop 1", "photo_url": "https://cdn.playerok.com/a.jpg",
                                "status": "APPROVED", "approval_date": "2026-11-01T00:00:00Z"}])
        s2.items_cache_upsert([{"id": "same-item", "name": "Shop 2", "status": "EXPIRED", "approval_date": "2026-11-02T00:00:00Z"}])
        self.assertEqual(s1.items_cache_old("APPROVED", "2099-01-01T00:00:00Z", 10)[0]["name"], "Shop 1")
        self.assertEqual(s2.items_cache_old("EXPIRED", "2099-01-01T00:00:00Z", 10)[0]["name"], "Shop 2")
        self.assertEqual(s1.items_cache_list()[0]["photo_url"], "https://cdn.playerok.com/a.jpg")
        self.assertIsNone(s2.items_cache_list()[0]["photo_url"])
        self.assertEqual(s1.items_cache_names(["same-item"]), {"same-item": "Shop 1"})
        self.assertEqual(s2.items_cache_search("SHOP", 10)[0]["name"], "Shop 2")
        self.assertEqual(s1.items_cache_search("shop 2", 10), [])

        self.assertTrue(s1.relist_begin("same-item"))
        self.assertTrue(s2.relist_begin("same-item"))
        self.assertEqual(s1.relist_get("same-item")["status"], "started")
        self.assertEqual(s2.relist_get("same-item")["status"], "started")
        self.assertEqual(s1.recreate_begin("same-item", '{"shop":1}')[0], "new")
        self.assertEqual(s2.recreate_begin("same-item", '{"shop":2}')[0], "new")

        s1.set_customer_delivery_item("same-item", "secret-ref-1")
        s2.set_customer_delivery_item("same-item", "secret-ref-2")
        self.assertEqual(s1.get_customer_delivery_item("same-item")["secret_ref"], "secret-ref-1")
        self.assertEqual(s2.get_customer_delivery_item("same-item")["secret_ref"], "secret-ref-2")

        self.assertTrue(s1.claim_event("auto_confirm", "same-deal"))
        self.assertTrue(s2.claim_event("auto_confirm", "same-deal"))
        self.assertFalse(s1.claim_event("auto_confirm", "same-deal"))
        self.assertTrue(s1.has_event("auto_confirm", "same-deal"))
        self.assertTrue(s2.has_event("auto_confirm", "same-deal"))
        self.assertTrue(s1.claim_event("auto_confirm_delivery_verified", "proof"))
        self.assertTrue(s1.has_event("auto_confirm_delivery_verified", "proof"))
        self.assertFalse(s2.has_event("auto_confirm_delivery_verified", "proof"))

        s1.save_item_metric_snapshots([{"id":"same-item", "views_counter": 1}])
        s2.save_item_metric_snapshots([{"id":"same-item", "views_counter": 2}])
        self.assertEqual(s1.item_metric_history()[0]["views"], 1)
        self.assertEqual(s2.item_metric_history()[0]["views"], 2)
        self.assertIsNotNone(s1.competitor_watch_add("public-id", "shop1", 100))
        self.assertIsNotNone(s2.competitor_watch_add("public-id", "shop2", 200))
        self.assertEqual(s1.competitor_watches()[0]["label"], "shop1")
        self.assertEqual(s2.competitor_watches()[0]["label"], "shop2")

    def test_legacy_automation_is_bound_only_to_the_active_connection(self):
        c1, c2 = self._conn("r1", "acc-1"), self._conn("r2", "acc-2")
        uid = self.repo.find_user_by_telegram_id(A).id
        task = self.repo.scope(uid).create_task("relist_expired", {
            "interval_minutes": 30, "limit": 1, "next_run_at": "2026-12-01T11:00:00Z",
        }, True)

        class FakeRelist:
            def __init__(self, repo):
                self.repo, self.calls = repo, []

            async def run(self, ctx, client, limit):
                self.calls.append(ctx.scope.connection_id)
                return {"verified": [], "failed": [], "stopped": ""}

        relist = FakeRelist(self.repo)
        runner = AutomationRunner(relist)
        ctx1 = self.perms.authorize(A, Feature.AUTOMATION_REPEAT).for_connection(c1)
        ctx2 = self.perms.authorize(A, Feature.AUTOMATION_REPEAT).for_connection(c2)

        self.assertEqual(asyncio.run(runner.run_due(ctx2, object())), 0)
        self.assertNotIn("connection_id", self.repo.scope(uid).get_task(task.id).settings)
        self.assertEqual(asyncio.run(runner.run_due(ctx1, object())), 1)
        saved = self.repo.scope(uid).get_task(task.id).settings
        self.assertEqual(saved["connection_id"], c1)
        self.assertEqual(relist.calls, [c1])
        self.assertEqual(asyncio.run(runner.run_due(ctx2, object())), 0)

    def test_legacy_discount_and_recreate_tasks_bind_to_selected_shop_once(self):
        c1, c2 = self._conn("r1", "acc-1"), self._conn("r2", "acc-2")
        uid = self.repo.find_user_by_telegram_id(A).id
        discount = self.repo.scope(uid).create_task("auto_discount", {"item_id": "old-item"}, True)
        recreate = self.repo.scope(uid).create_task("recreate_auto", {"next_run_at": "2099-01-01T00:00:00Z"}, True)
        ctx1 = self.perms.authorize(A, Feature.EDIT_ITEMS).for_connection(c1)
        ctx2 = self.perms.authorize(A, Feature.EDIT_ITEMS).for_connection(c2)
        pricing = PricingService(self.repo)

        self.assertFalse(asyncio.run(pricing._task_belongs_to_connection(ctx2, discount)))
        self.assertTrue(asyncio.run(pricing._task_belongs_to_connection(ctx1, discount)))
        self.assertEqual(self.repo.scope(uid).get_task(discount.id).settings["connection_id"], c1)
        self.assertFalse(asyncio.run(pricing._task_belongs_to_connection(ctx2, discount)))

        schedule = RecreateSchedule(object(), self.repo)
        self.assertIsNone(asyncio.run(schedule._task(ctx2)))
        bound = asyncio.run(schedule._task(ctx1))
        self.assertIsNotNone(bound)
        self.assertEqual(bound.settings["connection_id"], c1)
        self.assertEqual(self.repo.scope(uid).get_task(recreate.id).settings["connection_id"], c1)


    def test_metric_snapshots_reject_values_outside_sqlite_integer_range(self):
        scope = self.scope(A)
        saved = scope.save_item_metric_snapshots([
            {"id": "metric-huge", "views_counter": "9223372036854775808", "deals_counter": 1},
        ])
        self.assertEqual(saved, 1)
        row = scope.item_metric_history(5)[0]
        self.assertIsNone(row["views"])
        self.assertEqual(row["deals"], 1)

    def test_metric_snapshots_store_invalid_external_values_as_null(self):
        scope = self.scope(A)
        saved = scope.save_item_metric_snapshots([
            {"id": "metric-bad", "views_counter": "unknown", "deals_counter": "3.2", "price": "NaN"},
        ])
        self.assertEqual(saved, 1)
        row = scope.item_metric_history(5)[0]
        self.assertIsNone(row["views"])
        self.assertIsNone(row["deals"])

if __name__ == "__main__":
    unittest.main()
