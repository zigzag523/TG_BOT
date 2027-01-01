"""Pure/local repository estimate contract, using synthetic cached products only."""
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict
from datetime import timedelta
from unittest.mock import patch

from core.permissions import Feature
from database.models import Plan
from modules.catalogue_estimate import estimate_catalogue_product
from modules.catalogue_selection import select_catalogue_sku, revalidate_catalogue_selection
from modules.yupay_catalog import game_cache_key
from tests.base import A, B, Base

SKU = "01a042ce-7bf4-7880-83bc-d9688237c93b"


class CatalogueEstimateTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        cid = self.connect_test_account(A, "owned-shop")
        self.ctx = self.perms.authorize(A, Feature.PLUGINS)
        self.scope_a = self.ctx.scope
        self.scope_a.save_plugin_connection("yupay_reseller", "a" * 32)
        stamp = self.now.isoformat()
        self.key = game_cache_key("catalogue")
        self.payload = dict(catalog_schema_version=2, priority_game="catalogue", partial=True, brands=[
            dict(name="Robux", slug="robux", region="br", section="topups", category_slug="top-ups",
                 loaded_at=stamp, products=[dict(category_slug="top-ups", fulfillment_type="direct_topup",
                     skus=[dict(sku_id=SKU, sku_code=SKU, name="80 Robux", kind="fixed", price_usd="0.70",
                                currency="USD", stock=None, in_stock=True, available=True)])])
        ])
        self.body = dict(shop=str(cid), sku_id=SKU, section="topups", observed_at=stamp, usd_rub="100",
                         supplier_fee_rub="2", supplier_fee_percent="0", funding_fee_rub="0",
                         funding_in_fx=True, markup_rub="3", markup_percent="0", planned_sale_rub="150",
                         commission_percent="10", withdrawal_percent="4")
        self.save(self.payload)

    def save(self, payload):
        self.scope_a.save_provider_catalog_cache(self.key, payload, expected_ref="a" * 32)

    def estimate(self, body=None, ctx=None):
        return estimate_catalogue_product(ctx or self.ctx, self.body if body is None else body, now=self.now)

    def test_exact_cached_price_and_hypothetical_margin(self):
        result = self.estimate()
        self.assertEqual(result["status"], "estimate")
        self.assertTrue(result["estimate_only"])
        self.assertFalse(result["can_submit"])
        self.assertEqual((result["base_minor"], result["fee_minor"], result["markup_minor"], result["total_minor"]),
                         (7000, 200, 300, 7500))
        self.assertEqual((result["planned_sale_minor"], result["commission_minor"], result["withdrawal_minor"],
                          result["net_minor"], result["profit_minor"]), (15000, 1500, 540, 12960, 5460))
        self.assertNotIn("secret_ref", result)
        with self.assertRaises(ValueError):
            self.estimate({**self.body, "price_usd": "0.01"})

    def test_unknown_assumptions_wrong_shop_and_foreign_seller(self):
        bodies = [dict(usd_rub="NaN"), dict(supplier_fee_rub=""), dict(planned_sale_rub="0"),
                  dict(funding_fee_rub="2"), dict(commission_percent="100"), dict(markup_percent="101")]
        for changes in bodies:
            with self.subTest(changes=changes):
                self.assertEqual(self.estimate({**self.body, **changes})["reason"], "invalid_assumptions")
        self.assertEqual(self.estimate({**self.body, "shop": "0"})["reason"], "no_scope")
        other_shop = self.connect_test_account(B, "foreign-shop")
        other = self.perms.authorize(B, Feature.PLUGINS)
        self.assertEqual(self.estimate({**self.body, "shop": self.body["shop"]}, ctx=other)["reason"], "no_scope")
        self.assertEqual(self.estimate({**self.body, "shop": str(other_shop)}, ctx=other)["reason"], "connection_missing")

    def test_missing_duplicate_changed_stale_and_unavailable_sku(self):
        self.assertEqual(self.estimate({**self.body, "section": "vouchers"})["reason"], "snapshot_changed")
        self.assertEqual(self.estimate({**self.body, "observed_at": (self.now - timedelta(seconds=1)).isoformat()})["reason"],
                         "snapshot_changed")
        for changes, reason in [
            (dict(in_stock=False), "availability_unknown"),
            (dict(stock=0), "availability_unknown"),
            (dict(available=False), "availability_unknown"),
            (dict(price_usd="unknown"), "invalid_assumptions"),
        ]:
            with self.subTest(changes=changes):
                payload = deepcopy(self.payload)
                payload["brands"][0]["products"][0]["skus"][0].update(changes)
                self.save(payload)
                result = self.estimate()
                self.assertEqual(result["reason"], reason)
                self.assertIsNone(result["total_minor"])
                self.assertFalse(result["can_submit"])
        payload = deepcopy(self.payload)
        payload["brands"].append(deepcopy(payload["brands"][0]))
        self.save(payload)
        self.assertEqual(self.estimate()["reason"], "sku_unknown")
        payload = deepcopy(self.payload)
        payload["brands"][0]["last_refresh_failed"] = True
        self.save(payload)
        self.assertEqual(self.estimate()["reason"], "price_stale")
        self.save(self.payload)
        self.now += timedelta(minutes=10)
        self.assertEqual(self.estimate()["reason"], "snapshot_unavailable")

    def test_internal_selector_is_immutable_reference_and_strict_fence(self):
        def select(ctx=None):
            return select_catalogue_sku(ctx or self.ctx, shop=self.body["shop"], sku_id=SKU,
                                        section=self.body["section"], observed_at=self.body["observed_at"], now=self.now)

        selected, reason = select()
        self.assertIsNone(reason)
        self.assertEqual((selected.brand_slug, selected.region, selected.sku_id, selected.price_usd),
                         ("robux", "br", SKU, "0.70"))
        self.assertEqual(selected.sku_name, "80 Robux")
        # Text "80 Robux" is not structured denomination evidence.
        self.assertIsNone(selected.denomination)
        self.assertIsNone(selected.unit)
        self.assertIsNone(selected.required_fields)
        self.assertIsNone(selected.stock)
        self.assertTrue(selected.in_stock)
        with self.assertRaises(FrozenInstanceError):
            selected.price_usd = "0.01"
        self.assertNotIn("a" * 32, str(asdict(selected)))
        self.assertNotIn("owned-shop", str(asdict(selected)))
        self.assertIsNone(revalidate_catalogue_selection(self.ctx, selected, now=self.now))
        self.assertEqual(revalidate_catalogue_selection(self.ctx, selected, now=self.now + timedelta(minutes=10)),
                         "snapshot_unavailable")
        self.connect_test_account(B, "foreign-store")
        other = self.perms.authorize(B, Feature.PLUGINS)
        self.assertEqual(select(other)[1], "no_scope")
        self.assertEqual(revalidate_catalogue_selection(other, selected, now=self.now), "connection_changed")
        modified = deepcopy(self.payload)
        modified["brands"][0]["products"][0]["skus"][0]["price_usd"] = "0.90"
        self.save(modified)
        self.assertEqual(revalidate_catalogue_selection(self.ctx, selected, now=self.now), "snapshot_changed")
        modified["brands"][0]["products"][0]["skus"][0]["name"] = "   "
        self.save(modified)
        no_label, reason = select()
        self.assertIsNone(reason)
        self.assertIsNone(no_label.sku_name)
        self.save(self.payload)
        self.scope_a.save_plugin_connection("yupay_reseller", "b" * 32)
        self.assertEqual(revalidate_catalogue_selection(self.ctx, selected, now=self.now), "connection_changed")

    def test_key_rotation_after_read_cannot_return_old_price(self):
        original = type(self.scope_a).get_provider_catalog_cache

        def rotated(scope, key):
            cache = original(scope, key)
            scope.save_plugin_connection("yupay_reseller", "b" * 32)
            return cache

        with patch.object(type(self.scope_a), "get_provider_catalog_cache", rotated):
            result = self.estimate()
        self.assertEqual(result["reason"], "connection_changed")
        self.assertIsNone(result["profit_minor"])


import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from modules.plugin_manager import PluginManager
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class CatalogueEstimateHTTP(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = {"mock_mode": False, "telegram_bot_token": TOKEN, "rate_limit_requests": 100}

    async def asyncSetUp(self):
        self.now = datetime.now(timezone.utc)
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        cid = self.connect_test_account(A, "seller-shop")
        scope = self.scope(A)
        scope.save_plugin_connection("yupay_reseller", "a" * 32)
        stamp = self.now.isoformat()
        scope.save_provider_catalog_cache(game_cache_key("catalogue"), dict(
            catalog_schema_version=2, priority_game="catalogue", partial=True, brands=[
                dict(section="topups", category_slug="top-ups", loaded_at=stamp, products=[
                    dict(category_slug="top-ups", fulfillment_type="direct_topup", skus=[
                        dict(sku_id=SKU, sku_code=SKU, kind="fixed", currency="USD",
                             price_usd="1.005", in_stock=True, available=True, stock=None)])])]),
            expected_ref="a" * 32)
        self.body = dict(shop=str(cid), sku_id=SKU, section="topups", observed_at=stamp, usd_rub="1",
                         supplier_fee_rub="0", supplier_fee_percent="0", funding_fee_rub="0",
                         funding_in_fx=True, markup_rub="0", markup_percent="0", planned_sale_rub="2",
                         commission_percent="10", withdrawal_percent="4")
        self.svc.plugin_manager = PluginManager(self.repo, self.secrets)
        self.svc.plugin_manager.yupay_catalog = AsyncMock(side_effect=AssertionError("network not permitted"))
        self.http = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    async def post(self, body=None, actor=A, status=200, origin=None):
        headers = {"Origin": origin or str(self.http.make_url("/").origin())}
        if actor is not None:
            headers["Authorization"] = "tma " + signed_init_data(actor)
        response = await self.http.post("/api/plugins/yupay/catalog/estimate",
            headers=headers, json=self.body if body is None else body)
        self.assertEqual(response.status, status, await response.text())
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertNotIn("a" * 32, await response.text())
        return await response.json()

    async def test_signed_estimate_and_scope_denies(self):
        result = await self.post()
        self.assertEqual(result["status"], "estimate")
        self.assertEqual((result["base_minor"], result["fee_minor"], result["markup_minor"],
                          result["total_minor"], result["profit_minor"]), (101, 0, 0, 101, 71))
        self.assertTrue(result["estimate_only"])
        self.assertFalse(result["can_submit"])
        await self.post(actor=None, status=401)
        await self.post(origin="https://not-this-origin.invalid", status=403)
        await self.post({**self.body, "price_usd": "0.01"}, status=400)
        other = await self.post(actor=B)
        self.assertEqual(other["reason"], "no_scope")
        self.assertIsNone(other["total_minor"])
        self.svc.plugin_manager.yupay_catalog.assert_not_awaited()

    async def test_signed_estimate_rejects_same_key_same_timestamp_refresh(self):
        from modules import catalogue_estimate

        scope = self.scope(A)
        cache_key = game_cache_key("catalogue")
        original = scope.get_provider_catalog_cache(cache_key)
        original_assess = catalogue_estimate.assess_quote

        for changes in ({"price_usd": "1.50"}, {"in_stock": False}, {"available": 1}):
            with self.subTest(changes=changes):
                # Restore the exact original observation; the test repository clock
                # is fixed, so the refresh changes neither key revision nor timestamp.
                scope.save_provider_catalog_cache(cache_key, original["payload"], expected_ref="a" * 32)

                def refresh_during_estimate(*args, **kwargs):
                    cost = original_assess(*args, **kwargs)
                    payload = deepcopy(original["payload"])
                    payload["brands"][0]["products"][0]["skus"][0].update(changes)
                    scope.save_provider_catalog_cache(cache_key, payload, expected_ref="a" * 32)
                    changed = scope.get_provider_catalog_cache(cache_key)
                    self.assertEqual(changed["last_success_at"], original["last_success_at"])
                    self.assertEqual(changed["payload"]["brands"][0]["loaded_at"], self.body["observed_at"])
                    return cost

                with patch.object(catalogue_estimate, "assess_quote", refresh_during_estimate):
                    result = await self.post()
                self.assertEqual(result["reason"], "snapshot_changed")
                self.assertEqual(result["status"], "unknown")
                self.assertTrue(result["estimate_only"])
                self.assertFalse(result["can_submit"])
                self.assertIsNone(result["total_minor"])
                self.assertIsNone(result["profit_minor"])
        self.svc.plugin_manager.yupay_catalog.assert_not_awaited()
