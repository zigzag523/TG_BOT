import asyncio
import hashlib
import hmac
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
        nonces = set()
        secret = "fixture-secret"
        if provider == "steamru":
            self.service.plugin_manager.secrets.get.return_value = json.dumps([self.token, secret])

        def respond(request):
            calls.append((request.method, str(request.url), json.loads(request.content or b"{}")))
            auth = self.token if provider == "gamesdrop" else "Bearer " + self.token
            if provider == "steamru":
                self.assertNotIn("authorization", request.headers)
                self.assertEqual(request.headers["x-reseller-key"], self.token)
                nonce = request.headers["x-reseller-nonce"]
                self.assertNotIn(nonce, nonces)
                nonces.add(nonce)
                signed = "\n".join(("GET", request.url.raw_path.decode(), request.headers["x-reseller-timestamp"],
                                    nonce, hashlib.sha256(b"").hexdigest()))
                self.assertEqual(request.headers["x-reseller-signature"],
                                 hmac.digest(secret.encode(), signed.encode(), "sha256").hex())
            else:
                self.assertEqual(request.headers["authorization"], auth)
            return httpx.Response(200, json=responses[len(calls) - 1])

        def act(action):
            body = dict(provider=provider, game=self.game, action=action, shop="0")
            if action == "connect":
                body["token"] = self.token
                if provider == "steamru":
                    body["api_secret"] = secret
            return asyncio.run(self.service.miniapp_comparison_catalog(OWNER, body))

        client = httpx.AsyncClient
        with patch("modules.partner_catalogs.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            act("connect")
            self.assertFalse(calls)
            self.assertEqual(act("refresh"), {"count": 2 if provider == "gtd" else 1})
            result = self.service.miniapp_plugin_provider_comparison(OWNER, self.game)
            self.assertNotIn(self.token, json.dumps(result))
            self.assertNotIn(secret, json.dumps(result))
            self.assertNotIn("a" * 32, json.dumps(result))
            self.assertTrue(result["stats"][name]["connected"])
            if provider == "gtd":
                variant, = result["unmatched"][name]
                self.assertEqual((variant["basis"], variant["price"], variant["currency"]),
                                 ("variant", "1.5", "USDT"))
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

    def test_bulkepin_exact_category_without_stock(self):
        calls, group, offer = self.exercise("bulkepin", "Bulk Epin", [
            {"ok": True, "kind": "topups", "items": [
                {"category_id": "other", "name": "Free Fire"},
                {"category_id": "pubg", "name": self.game}]},
            {"ok": True, "kind": "topups", "offers": [
                {"offer_id": "empty", "name": "60 UC", "price_usd": None},
                {"offer_id": "uc60", "name": "60 UC", "price_usd": 0.88, "region": "GLOBAL"}]}
        ])
        base = "https://bulkepin.com/api/public/v1/"
        self.assertEqual(calls, [("GET", base + "products?kind=topups&search=PUBG+Mobile&limit=10", {}),
                                 ("GET", base + "offers?kind=topups&id=pubg", {})])
        self.assertEqual((offer["source_id"], offer["price"], offer["currency"]), ("pubg:uc60", "0.88", "USD"))
        self.assertFalse(offer["stock_known"])
        self.assertFalse(group["confirmed"])

    def test_gtd_variant_and_fieldless_quote_remain_usdt(self):
        product = {"id": "pubg", "type": "services", "title": self.game, "available": True}
        variant = {"id": "60", "title": "60 UC", "region": "Global", "currency": "USDT", "price": "1.5",
                   "available": True, "fields": []}
        expiry = (self.now + timedelta(minutes=3)).isoformat()
        calls, group, offer = self.exercise("gtd", "Game TopUp Distribution", [
            {"success": True, "data": {"products": [dict(product, from_price="0.001")]}},
            {"success": True, "data": dict(product, variants=[
                dict(variant, id="120", title="120 UC", fields=[{"key": "player_id", "required": True}]),
                variant])},
            {"success": True, "data": {"product": self.game, "variant": "60 UC", "currency": "USDT",
                                       "total": "0.97", "quote": "private-quote", "expires_at": expiry}}
        ])
        base = "https://api.gametopupdistribution.com/api/v1/"
        self.assertRegex(calls[2][2].pop("client_ref"), r"^[0-9a-f]{32}$")
        self.assertEqual(calls, [
            ("POST", base + "catalogue", {"type": "services", "q": self.game, "page": 1, "per_page": 10}),
            ("POST", base + "product", {"product": "pubg"}),
            ("POST", base + "quote", {"product": "pubg", "variant": "60", "fields": {}})])
        self.assertEqual((offer["basis"], offer["currency"], offer["price"], offer["expires_at"]),
                         ("quote", "USDT", "0.97", expiry))
        self.assertNotIn("private-quote", json.dumps(group))
        self.assertFalse(group["identity_confirmed"])

    def test_steamru_signed_fixed_pack_skips_per_unit_rate(self):
        service = {"id": "pubg", "name": self.game, "type": "topup"}
        calls, group, offer = self.exercise("steamru", "Steam.ru", [
            {"ok": True, "data": {"services": [service]}},
            {"ok": True, "data": {"service": "pubg", "service_name": self.game, "type": "topup",
                                  "products": [
                {"product_id": 3, "name": "60 UC", "min_count": 1, "max_count": 500, "price_usd": 0.01},
                {"product_id": 4, "name": "60 UC", "min_count": 1, "max_count": 1, "price_usd": 0.95}]}}
        ])
        base = "https://api.steam.ru/api/reseller/v1/catalog/services"
        self.assertEqual(calls, [("GET", base + "?search=PUBG+Mobile&per_page=10", {}),
                                 ("GET", base + "/pubg/products", {})])
        self.assertEqual((offer["source_id"], offer["price"], offer["delivery"]), ("pubg:4", "0.95", "direct_topup"))
        self.assertIsNone(offer["region"])
        self.assertFalse(group["confirmed"])
