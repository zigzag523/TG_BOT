"""Свежесть кэша аналитики и отсутствие двойного подсчёта (P2-05).

Правила, которые защищают эти тесты:

* свежим считается только полный снимок каталога и метрик моложе 30 минут;
* устаревший или «будущий» (сбитые часы) снимок не подменяет живой ответ Playerok;
* возраст кэша виден в ответе (`catalog_cache_age_seconds`, `metrics_age_seconds`,
  `cache_age_seconds`), а неизвестное время — это `None`, а не ноль;
* повторный расчёт не создаёт дубль контрольной точки и не суммирует историю снимков.
"""
from __future__ import annotations

import unittest
from datetime import timedelta
from types import SimpleNamespace

from bot.service import BotService
from tests.base import A, Base


class FakeClient:
    """Минимальный клиент Playerok: только чтение каталога карточек."""

    def __init__(self, items=None):
        self.items = list(items if items is not None else [
            {"id": "live-1", "name": "Живая карточка", "price": 100, "status": "APPROVED",
             "views_counter": 40, "deals_counter": 2},
        ])
        self.list_calls = 0

    async def list_my_items(self, status=None, cursor=None, first=24):
        self.list_calls += 1
        return {"items": [dict(item) for item in self.items], "has_next": False,
                "end_cursor": None, "total": len(self.items)}


class BaseAnalytics(Base, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.setUp(self)
        from database.models import Plan
        self.give(A, Plan.PRO)
        self.scope_ = self.scope(A)
        self.client = FakeClient()
        self.svc = object.__new__(BotService)
        self.svc.repo = self.repo
        self.svc._ctx = lambda _telegram_id: None
        self.svc._optional_feature_context = lambda *_args, **_kwargs: None
        self.svc.perms = SimpleNamespace(authorize=lambda *_args, **_kwargs: SimpleNamespace(
            team_role=None, scope=self.scope_))

        async def api(_telegram_id, _feature):
            return SimpleNamespace(scope=self.scope_), self.scope_.connection_id, self.client

        self.svc._api = api

    def seed_catalog(self, *, synced_ago: timedelta | None, metrics_ago: timedelta | None,
                     item_id: str = "cached-1", views: int = 90):
        self.scope_.items_cache_upsert([{
            "id": item_id, "name": "Кэшированная карточка", "price": 250, "status": "APPROVED",
        }])
        if synced_ago is not None:
            self.scope_.update_settings({"own_items_catalog_synced_at": self.iso(self.now - synced_ago)})
        if metrics_ago is not None:
            snapshot_now = self.repo.clock
            self.repo.clock = lambda: self.now - metrics_ago
            try:
                self.scope_.save_item_metric_snapshots([{
                    "id": item_id, "name": "Кэшированная карточка", "price": 250,
                    "status": "APPROVED", "views_counter": views, "deals_counter": 2,
                }])
            finally:
                self.repo.clock = snapshot_now

    @staticmethod
    def iso(moment):
        from database.repository import iso
        return iso(moment)


class AnalyticsCacheFreshnessTests(BaseAnalytics):
    async def test_partial_conversion_uses_only_matching_pairs(self):
        # The owned-item detail read accepts exact UUIDs, not arbitrary slugs.
        a, b, c = ("00000000-0000-4000-8000-000000000001",
                   "00000000-0000-4000-8000-000000000002",
                   "00000000-0000-4000-8000-000000000003")
        self.client.items = [{"id": a}, {"id": b, "views_counter": 600},
                             {"id": c, "deals_counter": 99}]

        async def detail(key):
            return {"id": a, "views_counter": 400, "deals_counter": 1}

        self.client.get_item = detail
        result = await self.svc.miniapp_analytics(A)
        self.assertIsNone(result["conversion_percent"])
        self.assertEqual(result["conversion_sample"], {"count": 1, "percent": 0.25})
        self.assertEqual(result["top_items"][1]["conversion_percent"], 0.25)
        self.assertIsNone(result["top_items"][0]["conversion_percent"])

    async def test_stale_snapshot_is_not_presented_as_fresh(self):
        self.seed_catalog(synced_ago=timedelta(hours=2), metrics_ago=timedelta(hours=2))
        result = await self.svc.miniapp_analytics(A)
        self.assertEqual(result["catalog_source"], "playerok")
        self.assertIsNone(result["catalog_cache_age_seconds"])
        self.assertGreaterEqual(self.client.list_calls, 1)
        self.assertEqual(result["top_items"][0]["id"], "live-1")

    async def test_future_dated_snapshot_is_not_treated_as_fresh(self):
        # Сбитые часы: время синхронизации «из будущего» не должно включать кэш.
        self.seed_catalog(synced_ago=timedelta(hours=-1), metrics_ago=timedelta(minutes=1))
        result = await self.svc.miniapp_analytics(A)
        self.assertEqual(result["catalog_source"], "playerok")
        self.assertGreaterEqual(self.client.list_calls, 1)

    async def test_fresh_snapshot_reports_its_age_and_skips_playerok(self):
        self.seed_catalog(synced_ago=timedelta(minutes=10), metrics_ago=timedelta(minutes=5), views=90)
        result = await self.svc.miniapp_analytics(A)
        self.assertEqual(result["catalog_source"], "snapshot_cache")
        self.assertEqual(self.client.list_calls, 0, "свежий полный снимок не требует запросов каталога")
        self.assertIsInstance(result["catalog_cache_age_seconds"], int)
        self.assertGreaterEqual(result["catalog_cache_age_seconds"], 300)
        self.assertLess(result["catalog_cache_age_seconds"], 900)
        self.assertEqual(result["items_count"], 1)

    async def test_repeated_calculation_does_not_duplicate_metric_snapshots(self):
        first = await self.svc.miniapp_analytics(A)
        snapshots_after_first = len(self.scope_.item_metric_history(1000))
        second = await self.svc.miniapp_analytics(A)
        snapshots_after_second = len(self.scope_.item_metric_history(1000))
        self.assertEqual(first["views_total"], second["views_total"])
        self.assertEqual(snapshots_after_first, 1)
        self.assertEqual(snapshots_after_second, 1, "контрольная точка не должна писаться дважды за 15 минут")


class WalletCacheFreshnessTests(BaseAnalytics):
    class WalletClient(FakeClient):
        def __init__(self, fail=False):
            super().__init__()
            self.fail = fail

        async def list_transactions(self, cursor=None, first=24):
            if self.fail:
                from core.connections import ClientTransientError
                raise ClientTransientError("upstream 502")
            return {"items": [{"id": "tx-1", "direction": "IN", "value": "100", "fee": "2"}],
                    "has_next": False, "end_cursor": None, "total": 1}

    async def test_snapshot_is_stored_with_timestamp(self):
        self.client = self.WalletClient()
        await self.svc.miniapp_seller_transactions(A)
        cached = self.scope_.get_settings()["seller_transactions_cache"]
        self.assertEqual(cached["cached_at"], self.iso(self.now))
        self.assertFalse(cached["stale"])

    async def test_stale_snapshot_reports_its_age(self):
        self.client = self.WalletClient()
        await self.svc.miniapp_seller_transactions(A)
        self.repo.clock = lambda: self.now + timedelta(minutes=10)
        self.client = self.WalletClient(fail=True)
        result = await self.svc.miniapp_seller_transactions(A)
        self.assertTrue(result["stale"])
        self.assertEqual(result["cache_age_seconds"], 600)
        self.assertIn("10 мин назад", result["warning"])
        self.assertEqual(result["items"][0]["id"], "tx-1")

    async def test_snapshot_without_timestamp_reports_unknown_age(self):
        self.scope_.update_settings({"seller_transactions_cache": {
            "items": [{"id": "tx-old", "direction": "IN", "value": "5"}],
            "page_summary": {"inflow": "5", "outflow": "0", "fees": "0"},
        }})
        self.client = self.WalletClient(fail=True)
        result = await self.svc.miniapp_seller_transactions(A)
        self.assertTrue(result["stale"])
        self.assertIsNone(result["cache_age_seconds"], "неизвестный возраст — это не «0 секунд»")


class SellerIntelligenceFreshnessTests(BaseAnalytics):
    def setUp(self):
        super().setUp()
        self.connection_id = self.connect_test_account(A)
        self.scope_ = self.scope(A)
        self.svc.perms = self.perms

    async def test_metrics_age_is_reported_not_hidden(self):
        self.repo.clock = lambda: self.now - timedelta(hours=3)
        self.scope_.save_item_metric_snapshots([{
            "id": "item-1", "name": "Товар", "price": 100, "status": "APPROVED",
            "views_counter": 100, "deals_counter": 2,
        }])
        self.repo.clock = lambda: self.now
        result = await self.svc.miniapp_seller_intelligence(A, self.connection_id)
        analytics = result["analytics"]
        self.assertEqual(analytics["metrics_age_seconds"], 3 * 3600)
        self.assertFalse(analytics["metrics_stale"])
        self.assertEqual(analytics["metrics_collected_at"], self.iso(self.now - timedelta(hours=3)))

    async def test_old_metrics_are_flagged_as_stale(self):
        self.repo.clock = lambda: self.now - timedelta(hours=30)
        self.scope_.save_item_metric_snapshots([{
            "id": "item-1", "name": "Товар", "price": 100, "status": "APPROVED",
            "views_counter": 100, "deals_counter": 2,
        }])
        self.repo.clock = lambda: self.now
        result = await self.svc.miniapp_seller_intelligence(A, self.connection_id)
        self.assertTrue(result["analytics"]["metrics_stale"])

    async def test_summary_uses_latest_snapshot_not_the_sum_of_history(self):
        for views in (10, 20):
            self.scope_.save_item_metric_snapshots([{
                "id": "item-1", "name": "Товар", "price": 100, "status": "APPROVED",
                "views_counter": views, "deals_counter": 1,
            }])
            self.repo.clock = lambda: self.now + timedelta(minutes=1)
        result = await self.svc.miniapp_seller_intelligence(A, self.connection_id)
        self.assertEqual(result["analytics"]["views_total"], 20, "история снимков не суммируется")

    async def test_scenario_excludes_current_utc_day_and_pins_store(self):
        for n in range(3):
            self.scope_.record_deal(f"closed-{n}", "CONFIRMED", "Item", 100, success_at="2026-11-30T09:00:00Z", amount_basis="gross")
        self.scope_.record_deal("today", "CONFIRMED", "Item", 500, success_at="2026-12-01T09:00:00Z", amount_basis="gross")
        async def forbidden(*_args):
            raise AssertionError("local-only scenario must not open Playerok client")
        self.svc._api = forbidden
        data = await self.svc.miniapp_seller_intelligence(A, self.connection_id)
        self.assertEqual(data["connection_id"], self.connection_id)
        self.assertEqual(data["forecast"]["history_end"], "2026-11-30")
        self.assertEqual(data["forecast"]["sales_in_history"], 3)
        from core.permissions import AccessDenied
        with self.assertRaises(AccessDenied):
            await self.svc.miniapp_seller_intelligence(A, self.connection_id + 1000)
        self.scope_.update_settings({"stats_visible": False})
        with self.assertRaises(AccessDenied):
            await self.svc.miniapp_seller_intelligence(A, self.connection_id)

    async def test_forecast_rechecks_account_after_read(self):
        from unittest.mock import patch
        from core.permissions import AccessDenied
        klass = type(self.scope_)
        original = klass.sales_daily_series
        def replace_account(scope, start, end):
            rows = original(scope, start, end)
            self.scope_.set_connection_status(self.connection_id, "active", "different-account")
            return rows
        with patch.object(klass, "sales_daily_series", replace_account):
            with self.assertRaises(AccessDenied):
                await self.svc.miniapp_seller_intelligence(A, self.connection_id)


if __name__ == "__main__":
    unittest.main()

class ObservedCounterSemanticsTests(BaseAnalytics):
    async def test_negative_counter_is_unknown_and_reset_not_view_delta(self):
        self.seed_catalog(synced_ago=timedelta(hours=2),metrics_ago=timedelta(hours=2),
                          item_id="reset",views=90)
        self.client.items = [
            {"id":"reset","name":"Reset","status":"APPROVED","price":100,"views_counter":10,"deals_counter":2},
            {"id":"negative","name":"Negative","status":"APPROVED","price":100,"views_counter":-3,"deals_counter":0},
        ]
        r=await self.svc.miniapp_analytics(A)
        rows={row["id"]:row for row in r["top_items"]}
        self.assertIsNone(rows["reset"]["views_delta"])
        self.assertIsNone(rows["negative"]["views"])
        self.assertIsNone(rows["negative"]["conversion_percent"])
        self.assertEqual(r["views_known_count"],1)
        self.assertIsNone(r["conversion_percent"])
        self.assertEqual(r["conversion_sample"]["percent"],20)
