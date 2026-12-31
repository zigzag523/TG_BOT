import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from bot.services.plugin_ops import PluginOpsMixin
from modules.provider_comparison import compare_cached_provider_catalogs
from tests.base import Base, OWNER


class PartnerCatalogTests(Base):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.service = PluginOpsMixin()
        self.service.perms = self.perms
        self.token = "fixture-token"
        store = Mock()
        store.put.return_value = "a" * 32
        store.get.return_value = self.token
        self.service.plugin_manager = SimpleNamespace(secrets=store)
        self.game = "PUBG Mobile"
        self.scope(OWNER).save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"pubg": {"categories": [
                {"category_id": "uc", "game": self.game, "region": "GLOBAL",
                 "fulfillment_type": "direct_topup"}]}},
            "offers_by_category": {"topups:uc": {"data": {"offers": [
                {"offer_id": "60", "name": "60 UC", "platform": "mobile", "stock": 2, "price_usd": "1"}
            ]}}}
        })

    def exercise(self, provider, name, responses):
        calls = []
        def respond(request):
            calls.append((request.method, str(request.url), json.loads(request.content or b"{}")))
            auth = self.token if provider == "gamesdrop" else "Bearer " + self.token
            self.assertEqual(request.headers["authorization"], auth)
            return httpx.Response(200, json=responses[len(calls) - 1])

        def act(action):
            body = dict(provider=provider, game=self.game, action=action, shop="0")
            if action == "connect":
                body["token"] = self.token
            return asyncio.run(self.service.miniapp_comparison_catalog(OWNER, body))

        client = httpx.AsyncClient
        with patch("modules.partner_catalogs.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            act("connect")
            self.assertFalse(calls)
            self.assertEqual(act("refresh"), {"count": 1})
            result = self.service.miniapp_plugin_provider_comparison(OWNER, self.game)
            self.assertNotIn(self.token, json.dumps(result))
            self.assertNotIn("a" * 32, json.dumps(result))
            self.assertTrue(result["stats"][name]["connected"])
            if name == "GamesDrop":
                with patch("modules.provider_comparison.datetime", wraps=datetime) as clock:
                    clock.now.return_value = self.now + timedelta(minutes=1)
                    expired = self.service.miniapp_plugin_provider_comparison(OWNER, self.game)
                    self.assertFalse(expired["groups"][0]["confirmed"])
            ctx = self.service._plugin_ctx(OWNER).for_connection(45)
            self.assertFalse(compare_cached_provider_catalogs(ctx, self.game)["stats"][name]["loaded"])
            with self.assertRaisesRegex(ValueError, "минуту"):
                act("refresh")
            act("disconnect")
            with self.assertRaisesRegex(ValueError, "подключите"):
                act("refresh")
            self.assertFalse(self.service.miniapp_plugin_provider_comparison(OWNER, self.game)["groups"])
        group, = result["groups"]
        return calls, group, next(row for row in group["offers"] if row["provider"] == name)

    def test_ogpixelpay_debit_without_delivery_is_preview(self):
        calls, group, offer = self.exercise("ogpixelpay", "OGPixelPay", [
            {"mode": "live", "balance": 123, "items": [
                {"name": self.game, "slug": "pubg-mobile", "pkgId": "uc60", "title": "60 UC",
                 "priceRub": 73, "priceUsd": 0.01, "inStock": True, "region": "GLOBAL", "platform": "mobile"}]}
        ])
        self.assertEqual(calls, [("GET", "https://ogpixelpay.com/api/v1/wholesale/catalog?q=PUBG%20Mobile&limit=1000", {})])
        self.assertEqual((offer["price"], offer["currency"], offer["delivery"]), ("73", "RUB", None))
        self.assertFalse(group["identity_confirmed"])

    def test_shop2topup_uses_discounted_quote_once_without_assuming_region(self):
        calls, group, offer = self.exercise("shop2topup", "SHOP2TOPUP", [
            {"success": True, "data": [{"item_id": 42, "category_name": self.game, "name": "60 UC",
                                        "product_type": "topup", "price": 1.5}]},
            {"success": True, "data": {"item_id": 42, "item_name": "60 UC", "unit_price": "0.95",
                                       "discount_applied": 0.55, "currency": "USD", "in_stock": True,
                                       "timestamp": self.now.isoformat()}}
        ])
        base = "https://shop2topup.com/api/endpoints/v1/catalog/"
        self.assertEqual(calls, [("GET", base + "subcategories", {}), ("GET", base + "subcategory/42/price", {})])
        self.assertEqual((offer["price"], offer["delivery"], offer["region"]), ("0.95", "direct_topup", None))
        self.assertFalse(group["confirmed"])

    def test_gamesdrop_exact_group_and_expiry(self):
        common = dict(offerGroupId=101, productName=self.game, regionCode="GLB", platformCode="mobile",
                      currency="USD", isRequiredGameUserId=True)
        calls, group, offer = self.exercise("gamesdrop", "GamesDrop", [
            {"rows": [dict(common, offerGroupName="60 UC", productOfferId=987, price=1.2, inStock=True)]},
            dict(common, offerId=101, price=0.92, isReturnDataForCustomer=False, canFulfillQuantity=True,
                 isPriceFresh=True, isSettlementCompatible=True, quoteCheckedAt=self.now.isoformat(),
                 quoteExpiresAt=(self.now + timedelta(seconds=45)).isoformat())
        ])
        base = "https://partner.gamesdrop.io/api/v1/offers/"
        self.assertEqual(calls, [("POST", base + "sync", {"search": self.game, "page": 1, "limit": 10}),
                                 ("POST", base + "find-one", {"offerId": 101, "quantity": 1})])
        self.assertEqual((offer["source_id"], offer["price"]), ("101", "0.92"))
        self.assertTrue(group["confirmed"])
