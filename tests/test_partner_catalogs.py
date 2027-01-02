import asyncio
import hashlib
import hmac
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from bot.services.plugin_ops import PluginOpsMixin
from modules.comparison_refresh import _source
from modules.partner_catalogs import _cache_key, _row, manage_catalog, scoped_key, snapshot
from modules.provider_comparison import compare_cached_provider_catalogs
from tests.resellcodes_fixture import save_rsc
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
        save_rsc(self.scope(OWNER), {
            "categories_by_game": {"pubg": {"categories": [
                {"category_id": "uc", "game": self.game, "region": "GLOBAL",
                 "fulfillment_type": "direct_topup"}]}},
            "offers_by_category": {"topups:uc": {"data": {"offers": [
                {"offer_id": "60", "name": "60 UC", "platform": "mobile", "stock": 2, "price_usd": "1"}
            ]}}}
        })

    def exercise(self, provider, name, responses, country_code=None, wallet=None):
        calls = []
        if provider == "gamesdrop":
            default_wallet = dict(shopId=70, isPostpaid=False, balanceProfile="MIXED",
                                  currency={"code": responses[1]["currency"]})
            responses = [default_wallet if wallet is None else wallet, responses[0],
                         *[dict(balanceProfile="MIXED", **quote) if "balanceProfile" not in quote
                           else quote for quote in responses[1:]]]
        nonces = set()
        secret = "https://store.example.org" if provider == "topix" else "fixture-secret"
        paired = provider in ("steamru", "topix", "digiflazz", "reloadly")
        store = self.service.plugin_manager.secrets


        def respond(request):
            calls.append((request.method, str(request.url), json.loads(request.content or b"{}")))
            auth = self.token if provider == "gamesdrop" else "Bearer " + self.token
            if provider == "topix":
                self.assertNotIn("authorization", request.headers)
                self.assertEqual(request.headers["origin"], secret)
            elif provider == "digiflazz" or request.url.host == "auth.reloadly.com":
                self.assertNotIn("authorization", request.headers)
            elif provider == "reloadly":
                self.assertEqual(request.headers["authorization"], "Bearer mock-access")
                self.assertEqual(request.headers["accept"], "application/com.reloadly.giftcards-v1+json")
            elif provider == "steamru":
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
            reply = responses[len(calls) - 1]
            return httpx.Response(503) if reply is False else httpx.Response(200, json=reply)

        def act(action):
            body = dict(provider=provider, game=self.game, action=action, shop="0")
            if action == "refresh" and country_code is not None:
                body["country_code"] = country_code
            if action == "connect":
                body["token"] = self.token
                if paired:
                    body["api_secret"] = secret
            return asyncio.run(self.service.miniapp_comparison_catalog(OWNER, body))

        client = httpx.AsyncClient
        with patch("modules.partner_catalogs.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            act("connect")
            store.get.return_value = store.put.call_args.args[1]
            self.assertFalse(calls)
            self.assertEqual(act("refresh"), {"count": 2 if provider in ("gtd", "topix") else 1})
            result = self.service.miniapp_plugin_provider_comparison(OWNER, self.game)
            self.assertNotIn(self.token, json.dumps(result))
            self.assertNotIn(secret, json.dumps(result))
            self.assertNotIn("a" * 32, json.dumps(result))
            self.assertTrue(result["stats"][name]["connected"])
            if provider == "topix":
                raw, = result["unmatched"][name]
                self.assertEqual((raw["title"], raw["price"], raw["currency"]), ("60", "0.5", "USD"))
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
            with self.assertRaisesRegex(ValueError, "минут"):
                act("refresh")
            act("disconnect")
            with self.assertRaisesRegex(ValueError, "подключите"):
                act("refresh")
            self.assertFalse(self.service.miniapp_plugin_provider_comparison(OWNER, self.game)["groups"])
        if provider == "reloadly":
            self.assertFalse(result["groups"])
            self.assertNotIn("mock-access", json.dumps(result))
            card, = result["unmatched"][name]
            return calls, None, card
        group, = result["groups"]
        return calls, group, next(row for row in group["offers"] if row["provider"] == name)

    def test_partner_snapshots_per_game_keep_shared_cooldown(self):
        scope = self.service._plugin_ctx(OWNER).scope
        provider = "ogpixelpay"
        key = scoped_key(scope, provider)
        scope.save_plugin_connection(key, "a" * 32)
        connection = scope.get_plugin_connection(key)
        latest_key = _cache_key(key, connection)
        first, second = self.game, "Mobile Legends"
        first_row = _row("uc60", first, "60 UC", "0.98", "USD", True, "GLOBAL", "mobile",
                         "direct_topup", preview=True)
        second_row = _row("dia86", second, "86 Diamonds", "1.2", "USD", True, "GLOBAL", "mobile",
                          "direct_topup", preview=True)
        # Start from a legacy single-game store; migrating must preserve its timestamp.
        first_payload = {"game": first, "rows": [first_row]}
        scope.save_provider_catalog_cache(latest_key, first_payload)

        def age_latest():
            with self.db.tx() as c:
                c.execute("UPDATE provider_catalog_cache SET last_attempt_at='2020-01-01T00:00:00+00:00' "
                          "WHERE provider_key=?", (latest_key,))

        def refresh(game):
            return asyncio.run(self.service.miniapp_comparison_catalog(OWNER, {
                "provider": provider, "game": game, "action": "refresh", "shop": "0",
            }))

        legacy = snapshot(scope, key, first)[1]
        self.assertEqual(legacy["payload"], first_payload)
        reader = AsyncMock(side_effect=[[second_row], ValueError("mock unavailable")])
        with patch.dict("modules.partner_catalogs._READERS", {provider: reader}):
            with self.assertRaisesRegex(ValueError, "минут"):
                refresh(second)
            reader.assert_not_awaited()
            age_latest()
            self.assertEqual(refresh(second), {"count": 1})
            before = snapshot(scope, key, first)[1]
            self.assertEqual(before["last_success_at"], legacy["last_success_at"])
            self.assertEqual(before["payload"], first_payload)
            for game in (second, first):
                result = self.service.miniapp_plugin_provider_comparison(OWNER, game)
                self.assertTrue(result["stats"]["OGPixelPay"]["loaded"])
                self.assertEqual(result["stats"]["OGPixelPay"]["snapshot_game"], game)
            self.assertEqual(reader.await_count, 1)
            ctx = self.service._plugin_ctx(OWNER)
            self.assertEqual(asyncio.run(_source(self.service, OWNER, ctx, provider,
                                                {"game": first}, {})), "cached")
            self.assertEqual(reader.await_count, 1)
            with self.assertRaisesRegex(ValueError, "минут"):
                refresh(first)
            age_latest()
            with self.assertRaisesRegex(ValueError, "Каталог недоступен"):
                refresh(second)
            self.assertEqual(snapshot(scope, key, first)[1], before)
            failed = snapshot(scope, key, second)[1]
            self.assertEqual(failed["sync_status"], "error")
            self.assertEqual(failed["payload"]["rows"], [second_row])
            self.assertEqual(reader.await_count, 2)

        ctx = self.service._plugin_ctx(OWNER).for_connection(99)
        other_key = scoped_key(ctx.scope, provider)
        ctx.scope.save_plugin_connection(other_key, "a" * 32)
        self.assertEqual(snapshot(ctx.scope, other_key, first)[1], {})
        scope.save_plugin_connection(key, "b" * 32)
        self.assertEqual(snapshot(scope, key, first)[1], {})
        self.assertEqual(snapshot(scope, key, second)[1], {})

    def test_gamesdrop_expired_quote_not_reported_cached(self):
        ctx = self.service._plugin_ctx(OWNER)
        provider = "gamesdrop"
        key = scoped_key(ctx.scope, provider)
        ctx.scope.save_plugin_connection(key, "a" * 32)
        cache_key = _cache_key(key, ctx.scope.get_plugin_connection(key))
        with patch("modules.comparison_refresh.manage_catalog", new_callable=AsyncMock) as reader:
            for expires, status in ((self.now - timedelta(seconds=1), "limited"),
                                    (self.now + timedelta(seconds=45), "cached")):
                ctx.scope.save_provider_catalog_cache(cache_key, {
                    "game": self.game, "rows": [{"expires": expires.isoformat(), "preview": False}],
                })
                self.assertEqual(asyncio.run(_source(self.service, OWNER, ctx, provider,
                                                    {"game": self.game}, {})), status)
            reader.assert_not_awaited()

    def test_gamesdrop_legacy_snapshot_without_wallet_proof_is_not_confirmed(self):
        ctx = self.service._plugin_ctx(OWNER)
        key = scoped_key(ctx.scope, "gamesdrop")
        ctx.scope.save_plugin_connection(key, "a" * 32)
        row = _row("101", self.game, "60 UC", "0.92", "USD", True, "GLOBAL", "mobile",
                   "direct_topup", observed=self.now.isoformat(),
                   expires=(self.now + timedelta(seconds=45)).isoformat(), preview=False)
        ctx.scope.save_provider_catalog_cache(_cache_key(key, ctx.scope.get_plugin_connection(key)),
                                              {"game": self.game, "rows": [row]})
        result = compare_cached_provider_catalogs(ctx, self.game)
        group, = result["groups"]
        self.assertFalse(group["confirmed"])
        self.assertTrue(any("баланса не подтверждены" in reason for reason in group["reasons"]))

    def test_gamesdrop_unmatched_cost_warning_survives_projection(self):
        ctx = self.service._plugin_ctx(OWNER)
        key = scoped_key(ctx.scope, "gamesdrop")
        ctx.scope.save_plugin_connection(key, "a" * 32)
        row = _row("901", self.game, "90 UC", "0.92", "USD", True, "GLOBAL", "mobile",
                   "direct_topup", observed=self.now.isoformat(),
                   expires=(self.now + timedelta(seconds=45)).isoformat(),
                   preview=True, gamesdrop_cost_status="wallet_fx")
        ctx.scope.save_provider_catalog_cache(_cache_key(key, ctx.scope.get_plugin_connection(key)),
                                              {"game": self.game, "rows": [row]})
        result = compare_cached_provider_catalogs(ctx, self.game)
        offer, = result["unmatched"]["GamesDrop"]
        self.assertIs(offer["preview"], True)
        self.assertIn("конвертации", offer["reason"])
        self.assertEqual(offer["source_id"], "901")
        self.assertEqual(offer["price"], "0.92")
        # Only the credential-bound fixture is eligible outside the unmatched list.
        self.assertEqual([row["provider"] for row in result["standalone_offers"]], ["ReSellCodes"])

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

    def test_shop2topup_empty_refresh(self):
        scope = self.scope(OWNER)
        key = scoped_key(scope, "shop2topup")
        scope.save_plugin_connection(key, "a" * 32)
        body = dict(provider="shop2topup", game=self.game, action="refresh", shop="0")
        product = dict(item_id=42, category_id=12, category_name=self.game, name="60 UC", product_type="topup")
        replies = {
            "subcategory/42/price": dict(item_id=42, item_name="60 UC", currency="USD", unit_price="0.95"),
            "categories": [dict(id=12, name=self.game, region_note=None)],
            "category/12/requirements": [],
        }

        def respond(request):
            self.assertEqual(request.method, "GET")
            return httpx.Response(200, json={"success": True, "data": replies[request.url.path.split("/catalog/")[1]]})

        def refresh(items):
            replies["subcategories"] = items
            with self.db.tx() as db:
                db.execute("UPDATE provider_catalog_cache SET last_attempt_at='2020-01-01T00:00:00+00:00'")
            return asyncio.run(self.service.miniapp_comparison_catalog(OWNER, body))

        client = httpx.AsyncClient
        with patch("modules.partner_catalogs.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            self.assertEqual(refresh([product]), {"count": 1})
            before = snapshot(scope, key, self.game)[1]
            for invalid in ([None], [{}], [dict(product, category_name=" ")], [dict(product, item_id=False)]):
                with self.assertRaises(ValueError):
                    refresh(invalid)
                stale = snapshot(scope, key, self.game)[1]
                self.assertEqual(stale["sync_status"], "error")
                self.assertEqual(stale["payload"], before["payload"])
                self.assertEqual(stale["last_success_at"], before["last_success_at"])
            for empty in ([], [dict(product, category_name="Free Fire", name="100 Diamonds")]):
                self.assertEqual(refresh([product]), {"count": 1})
                self.assertEqual(refresh(empty), {"count": 0})
                for game in (self.game, None):
                    fresh = snapshot(scope, key, game)[1]
                    self.assertEqual(fresh["sync_status"], "ok")
                    self.assertEqual(fresh["payload"], {"game": self.game, "rows": []})
                comparison = self.service.miniapp_plugin_provider_comparison(OWNER, self.game)
                self.assertFalse(comparison["groups"])
                self.assertFalse(comparison["unmatched"]["SHOP2TOPUP"])

    def test_shop2topup_category_refresh_and_partial_failure(self):
        scope = self.scope(OWNER)
        key = scoped_key(scope, "shop2topup")
        scope.save_plugin_connection(key, "a" * 32)
        body = dict(provider="shop2topup", game=self.game, action="refresh", shop="0")
        note = "Only packs with bonuses in CIS"
        product = dict(item_id=42, category_id=12, category_name=self.game, name="60 UC", product_type="topup")
        quote = dict(item_id=42, item_name="60 UC", currency="USD", unit_price="0.95", in_stock=True,
                     timestamp=self.now.isoformat())
        replies = {
            "subcategories": [product, dict(product, item_id=43, name="120 UC")],
            "subcategory/42/price": quote,
            "subcategory/43/price": dict(quote, item_id=43, item_name="120 UC"),
            "categories": [dict(id=12, name=self.game, region_note=note)],
            "category/12/requirements": [dict(field_name="player_id", data_type="text"),
                                         dict(field_name="server", data_type="single_select",
                                              select_options=["Asia", "Europe"])],
        }

        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.headers["authorization"], "Bearer " + self.token)
            value = replies[request.url.path.split("/catalog/")[1]]
            if value is None:
                return httpx.Response(503)
            return httpx.Response(200, json={"success": True, "data": value})

        client = httpx.AsyncClient
        with patch("modules.partner_catalogs.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            self.assertEqual(asyncio.run(self.service.miniapp_comparison_catalog(OWNER, body)), {"count": 2})
            result = self.service.miniapp_plugin_provider_comparison(OWNER, self.game)
            group, = result["groups"]
            self.assertFalse(group["confirmed"])
            offer = next(r for r in group["offers"] if r["provider"] == "SHOP2TOPUP")
            unmatched, = result["unmatched"]["SHOP2TOPUP"]
            for row in (offer, unmatched):
                self.assertTrue(row["preview"])
                self.assertEqual(row["category_id"], 12)
                self.assertEqual(row["region_note"], note)
                self.assertEqual(row["required_fields"], ["player_id", "server"])
                self.assertIn("сервер", row["reason"])
                self.assertIsNone(row["region"])
            self.assertNotIn("Europe", json.dumps(result))
            before = snapshot(scope, key, self.game)[1]
            quote["unit_price"] = "0.01"
            for path in ("category/12/requirements", "categories", "subcategory/43/price"):
                saved, replies[path] = replies[path], None
                with self.db.tx() as db:
                    db.execute("UPDATE provider_catalog_cache SET last_attempt_at='2020-01-01T00:00:00+00:00'")
                with self.assertRaisesRegex(ValueError, "Каталог недоступен"):
                    asyncio.run(self.service.miniapp_comparison_catalog(OWNER, body))
                failed = snapshot(scope, key, self.game)[1]
                self.assertEqual(failed["sync_status"], "error")
                self.assertEqual(failed["payload"], before["payload"])
                self.assertEqual(failed["last_success_at"], before["last_success_at"])
                replies[path] = saved
            self.service.plugin_manager.secrets.put.assert_not_called()

    def test_gamesdrop_exact_group_and_expiry(self):
        common = dict(offerGroupId=101, productName=self.game, regionCode="GLB", platformCode="mobile",
                      currency="USD", isRequiredGameUserId=True, isRequiredGameServerId=False,
                      regionalLimitations="REGION FREE", excludedCountryCodes=[])
        calls, group, offer = self.exercise("gamesdrop", "GamesDrop", [
            {"rows": [dict(common, offerGroupName="60 UC", productOfferId=987, price=1.2, inStock=True)]},
            dict(common, offerId=101, offerName="60 UC", quantity=1, price=0.92, unitPrice=0.92,
                 totalPrice=0.92, isReturnDataForCustomer=False, canFulfillQuantity=True,
                 isPriceFresh=True, isSettlementCompatible=True, quoteCheckedAt=self.now.isoformat(),
                 quoteExpiresAt=(self.now + timedelta(seconds=45)).isoformat())
        ])
        base = "https://partner.gamesdrop.io/api/v1/offers/"
        self.assertEqual(calls, [("GET", base + "balance", {}), ("POST", base + "sync", {"search": self.game, "page": 1, "limit": 100}),
                                 ("POST", base + "find-one", {"offerId": 101, "quantity": 1})])
        self.assertEqual((offer["source_id"], offer["price"]), ("101", "0.92"))
        self.assertTrue(group["confirmed"])

    def test_gamesdrop_wallet_cost_uncertainty_stays_reference(self):
        common = dict(offerGroupId=101, productName=self.game, regionCode="GLB", platformCode="mobile",
                      currency="USD", isRequiredGameUserId=True, isRequiredGameServerId=False,
                      regionalLimitations="REGION FREE", excludedCountryCodes=[])
        quote = dict(common, offerId=101, offerName="60 UC", quantity=1, price=0.92,
                     unitPrice=0.92, totalPrice=0.92, isReturnDataForCustomer=False,
                     canFulfillQuantity=True, isPriceFresh=True, isSettlementCompatible=True,
                     quoteCheckedAt=self.now.isoformat(),
                     quoteExpiresAt=(self.now + timedelta(seconds=45)).isoformat())
        wallet = dict(shopId=70, isPostpaid=False, balanceProfile="MIXED", currency={"code": "USD"})
        cases = [(dict(wallet, currency={"code": "RUB"}), "конвертации"),
                 (dict(wallet, balanceProfile="FIAT"), "Профиль"),
                 (dict(wallet, isPostpaid=True), "не подтверждены"),
                 ({}, "не подтверждены"), (False, "не подтверждены")]
        for index, (balance, reason) in enumerate(cases):
            with self.subTest(balance=balance):
                self.service.plugin_manager.secrets.put.return_value = f"{index:032x}"
                _, group, offer = self.exercise("gamesdrop", "GamesDrop", [
                    {"rows": [dict(common, offerGroupName="60 UC", inStock=True)]}, quote,
                ], wallet=balance)
                self.assertFalse(group["confirmed"])
                self.assertEqual(offer["price"], "0.92")
                self.assertIn(reason, offer["reason"])
                self.assertTrue(any(reason in value for value in group["reasons"]))

    def test_gamesdrop_wrong_variant_does_not_hide_other_offers(self):
        common = dict(productName=self.game, regionCode="GLB", platformCode="mobile",
                      currency="USD", isRequiredGameUserId=True, isRequiredGameServerId=False,
                      regionalLimitations="REGION FREE", excludedCountryCodes=[])
        quote = dict(common, quantity=1, unitPrice=0.92, totalPrice=0.92, price=0.92,
                     isReturnDataForCustomer=False, canFulfillQuantity=True,
                     isPriceFresh=True, isSettlementCompatible=True, quoteCheckedAt=self.now.isoformat(),
                     quoteExpiresAt=(self.now + timedelta(seconds=45)).isoformat())
        _, group, offer = self.exercise("gamesdrop", "GamesDrop", [
            {"rows": [dict(common, offerGroupId=101, offerGroupName="120 UC", inStock=True),
                      dict(common, offerGroupId=102, offerGroupName="60 UC", inStock=True)]},
            dict(quote, offerGroupId=101, offerId=101, offerName="60 UC"),
            dict(quote, offerGroupId=102, offerId=102, offerName="60 UC"),
        ])
        self.assertEqual(offer["source_id"], "102")
        self.assertTrue(group["confirmed"])

    def test_gamesdrop_incomplete_quote_reference_only(self):
        common = dict(offerGroupId=101, productName=self.game, regionCode="GLB", platformCode="mobile",
                      currency="USD", isRequiredGameUserId=True, isRequiredGameServerId=False,
                      regionalLimitations="REGION FREE", excludedCountryCodes=[])
        quote = dict(common, offerId=101, offerName="60 UC", quantity=1, price=0.92,
                     unitPrice=0.92, totalPrice=0.92, isReturnDataForCustomer=False,
                     canFulfillQuantity=True, isPriceFresh=True, isSettlementCompatible=True,
                     quoteCheckedAt=self.now.isoformat(),
                     quoteExpiresAt=(self.now + timedelta(seconds=45)).isoformat())
        for index, change in enumerate(({"quantity": None}, {"quantity": True}, {"quantity": 2},
                                        {"unitPrice": None}, {"totalPrice": 1.84},
                                        {"isRequiredGameServerId": True}, {"excludedCountryCodes": None},
                                        {"regionalLimitations": None})):
            with self.subTest(change=change):
                self.service.plugin_manager.secrets.put.return_value = f"{index:032x}"
                _, group, _ = self.exercise("gamesdrop", "GamesDrop", [
                    {"rows": [dict(common, offerGroupName="60 UC", inStock=True)]},
                    dict(quote, **change),
                ])
                self.assertFalse(group["confirmed"])

    def _gamesdrop_country_result(self, change, expected, confirmed):
        common = dict(offerGroupId=101, productName=self.game, regionCode="GLB", platformCode="mobile",
                      currency="USD", isRequiredGameUserId=True, isRequiredGameServerId=False,
                      regionalLimitations="REGION FREE", excludedCountryCodes=[], countryCompatibility="allowed")
        quote = dict(common, offerId=101, offerName="60 UC", quantity=1, price=0.92, unitPrice=0.92,
                     totalPrice=0.92, isReturnDataForCustomer=False, canFulfillQuantity=True,
                     isPriceFresh=True, isSettlementCompatible=True, quoteCheckedAt=self.now.isoformat(),
                     quoteExpiresAt=(self.now + timedelta(seconds=45)).isoformat())
        quote.update(change)
        calls, group, offer = self.exercise("gamesdrop", "GamesDrop", [
            {"rows": [dict(common, offerGroupName="60 UC", inStock=True)]}, quote,
        ], country_code="de")
        self.assertEqual([call[2]["countryCode"] for call in calls if call[0] == "POST"], ["DE", "DE"])
        self.assertEqual((offer["activation_country"], offer["country_compatibility"]), ("DE", expected))
        self.assertEqual(group["confirmed"], confirmed)

    def test_gamesdrop_explicit_country_allowed_on_both_reads(self):
        self._gamesdrop_country_result({}, "allowed", True)

    def test_gamesdrop_excluded_country_blocks_even_if_status_allowed(self):
        self._gamesdrop_country_result({"excludedCountryCodes": ["DE"]}, "blocked", False)

    def test_gamesdrop_country_missing_status_remains_reference(self):
        self._gamesdrop_country_result({"countryCompatibility": None}, "unverified", False)

    def test_gamesdrop_country_selection_is_scoped_and_reused(self):
        ctx = self.service._plugin_ctx(OWNER)
        scope = ctx.scope
        key = scoped_key(scope, "gamesdrop")
        scope.save_plugin_connection(key, "a" * 32)
        latest_key = _cache_key(key, scope.get_plugin_connection(key))
        reader = AsyncMock(return_value=[])

        def refresh(country=None):
            return asyncio.run(manage_catalog(ctx, self.service.plugin_manager.secrets, "gamesdrop",
                                              self.game, "refresh", country_code=country))

        def age_latest():
            with self.db.tx() as c:
                c.execute("UPDATE provider_catalog_cache SET last_attempt_at='2020-01-01T00:00:00+00:00' "
                          "WHERE provider_key=?", (latest_key,))

        with patch.dict("modules.partner_catalogs._READERS", {"gamesdrop": reader}):
            with self.assertRaisesRegex(ValueError, "код страны"):
                refresh("USA")
            with self.assertRaisesRegex(ValueError, "код страны"):
                asyncio.run(manage_catalog(replace(ctx, team_role="operator"), self.service.plugin_manager.secrets,
                                           "gamesdrop", self.game, "refresh", country_code="US"))
            reader.assert_not_awaited()
            refresh("us")
            self.assertEqual(reader.await_args.args[2:], ("US",))
            self.assertEqual(snapshot(scope, key, self.game)[1]["payload"]["activation_country"], "US")
            self.assertEqual(self.service.miniapp_plugin_provider_comparison(OWNER, self.game)
                             ["stats"]["GamesDrop"]["activation_country"], "US")
            age_latest()
            refresh()  # Combined or item-specific refresh reuses this choice.
            self.assertEqual(reader.await_args.args[2:], ("US",))
            age_latest()
            refresh("")
            self.assertEqual(reader.await_args.args[2:], ())
            self.assertIsNone(snapshot(scope, key, self.game)[1]["payload"]["activation_country"])
            scope.save_plugin_connection(key, "b" * 32)
            refresh()
            self.assertEqual(reader.await_args.args[2:], ())

    def test_gamesdrop_quotes_relevant_group_after_unrelated_catalogue_rows(self):
        common = dict(offerGroupId=101, productName=self.game, regionCode="GLB", platformCode="mobile",
                      currency="KZT", isRequiredGameUserId=True, isRequiredGameServerId=False,
                      regionalLimitations="REGION FREE", excludedCountryCodes=[])
        item = dict(common, offerGroupName="60 UC", price=470, inStock=True)
        wrong = [dict(item, offerGroupId=200 + index, productName="Free Fire") for index in range(15)]
        quote = dict(common, offerId=101, offerName="60 UC", quantity=1, price=450, unitPrice=450,
                     totalPrice=450, isReturnDataForCustomer=False, canFulfillQuantity=True,
                     isPriceFresh=True, isSettlementCompatible=True, quoteCheckedAt=self.now.isoformat(),
                     quoteExpiresAt=(self.now + timedelta(seconds=45)).isoformat())
        calls, group, offer = self.exercise("gamesdrop", "GamesDrop", [
            {"rows": wrong + [item, item, dict(item, offerGroupId=999)]}, quote,
        ])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1][2]["limit"], 100)
        self.assertEqual(calls[2][2]["offerId"], 101)
        self.assertEqual((offer["currency"], offer["price"]), ("KZT", "450"))
        self.assertTrue(group["confirmed"])

    def test_gamesdrop_bad_refresh_preserves_previous_snapshot_but_empty_clears(self):
        ctx = self.service._plugin_ctx(OWNER)
        scope = ctx.scope
        key = scoped_key(scope, "gamesdrop")
        scope.save_plugin_connection(key, "a" * 32)
        latest_key = _cache_key(key, scope.get_plugin_connection(key))
        common = dict(offerGroupId=101, productName=self.game, regionCode="GLB", platformCode="mobile",
                      currency="USD", isRequiredGameUserId=True, isRequiredGameServerId=False,
                      regionalLimitations="REGION FREE", excludedCountryCodes=[])
        item = dict(common, offerGroupName="60 UC", inStock=True)
        quote = dict(common, offerId=101, offerName="60 UC", quantity=1, price=0.92,
                     unitPrice=0.92, totalPrice=0.92, isReturnDataForCustomer=False,
                     canFulfillQuantity=True, isPriceFresh=True, isSettlementCompatible=True,
                     balanceProfile="MIXED", quoteCheckedAt=self.now.isoformat(),
                     quoteExpiresAt=(self.now + timedelta(seconds=45)).isoformat())
        wallet = dict(shopId=70, isPostpaid=False, balanceProfile="MIXED", currency={"code":"USD"})
        replies = {"balance": wallet, "sync": {"rows":[item]}, "find-one": quote}
        def respond(request):
            path = request.url.path.rsplit("/",1)[-1]
            result = replies[path]
            if path == "find-one" and isinstance(result, list):
                result = result[0 if json.loads(request.content)["offerId"] == 101 else 1]
            return httpx.Response(200, json=result)
        def refresh():
            return asyncio.run(manage_catalog(ctx, self.service.plugin_manager.secrets, "gamesdrop",
                                              self.game, "refresh"))
        def age():
            with self.db.tx() as db:
                db.execute("UPDATE provider_catalog_cache SET last_attempt_at='2020-01-01T00:00:00+00:00'"
                           " WHERE provider_key=?", (latest_key,))
        client = httpx.AsyncClient
        with patch("modules.partner_catalogs.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            self.assertEqual(refresh(), {"count":1})
            original = snapshot(scope, key, self.game)[1]
            for data, result in [
                ({"rows":[item]}, dict(quote, offerName="wrong")),
                ({"rows":[item, dict(item, offerGroupId=102, offerGroupName="120 UC")]},
                 [dict(quote, offerName="wrong"), dict(quote, offerId=102, offerGroupId=102, offerName="120 UC")]),
                ({"rows":[item, dict(item, offerGroupName="120 UC")]}, quote),
                ({"rows":[None]}, quote),
            ]:
                with self.subTest(data=data):
                    replies.update(sync=data, **{"find-one":result})
                    age()
                    with self.assertRaisesRegex(ValueError, "Каталог недоступен"):
                        refresh()
                    retained = snapshot(scope, key, self.game)[1]
                    self.assertEqual(retained["payload"], original["payload"])
                    self.assertEqual(retained["last_success_at"], original["last_success_at"])
                    self.assertEqual(retained["sync_status"], "error")
            replies["sync"] = {"rows":[]}
            age()
            self.assertEqual(refresh(), {"count":0})
            self.assertEqual(snapshot(scope, key, self.game)[1]["payload"]["rows"], [])
            self.assertEqual(snapshot(scope, key, self.game)[1]["sync_status"], "ok")

    def test_gamesdrop_quotes_at_most_ten_distinct_groups(self):
        from modules.partner_catalogs import _gamesdrop

        common = dict(productName=self.game, regionCode="GLB", platformCode="mobile", currency="EUR",
                      isRequiredGameUserId=True, isRequiredGameServerId=False, offerGroupName="60 UC", inStock=True)
        requested = []

        def respond(request):
            if request.url.path.endswith("/balance"):
                return httpx.Response(503)
            body = json.loads(request.content)
            if request.url.path.endswith("/sync"):
                return httpx.Response(200, json={"rows": [dict(common, offerGroupId=index) for index in range(1, 101)]})
            identifier = body["offerId"]
            requested.append(identifier)
            # Invalid quotes still count toward the request budget.
            return httpx.Response(200, json=dict(common, offerId=identifier, offerGroupId=identifier, offerName="wrong"))

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                return await _gamesdrop(client, self.game)
        with self.assertRaisesRegex(ValueError, "gamesdrop_quote_mismatch"):
            asyncio.run(run())
        self.assertEqual(requested, list(range(1, 11)))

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

    def test_topix_keeps_numeric_denomination_separate(self):
        calls, group, offer = self.exercise("topix", "Topix", [
            {"code": "200", "info": {"pubgm": "PUBG Mobile|image", "other": "PUBG PC|image"}},
            {"60": 0.5, "60 UC": 0.92},
        ])
        base = "https://api.topix.one/"
        self.assertEqual(calls, [
            ("POST", base + "topix_games_data", {"api_key": self.token}),
            ("POST", base + "topix_api_denominations", {"api_key": self.token, "currency": "USD", "game": "pubgm"}),
        ])
        self.assertEqual((offer["price"], offer["source_id"], offer["delivery"]), ("0.92", "pubgm:60 UC", None))
        self.assertFalse(group["confirmed"])

    def test_digiflazz_prepaid_signature_and_disabled_seller(self):
        calls, group, offer = self.exercise("digiflazz", "Digiflazz", [
            {"data": [{"brand": "Other"}, {"brand": self.game, "product_name": "PUBG Mobile 60 UC",
                       "type": "Umum", "buyer_sku_code": "PUBG60", "price": 14500,
                       "buyer_product_status": True, "seller_product_status": False, "unlimited_stock": True}]}
        ])
        self.assertEqual(calls, [("POST", "https://api.digiflazz.com/v1/price-list", {
            "cmd": "prepaid", "brand": self.game, "username": self.token,
            "sign": hashlib.md5(b"fixture-tokenfixture-secretpricelist").hexdigest(),
        })])
        self.assertEqual((offer["currency"], offer["price"], offer["supplier_type"]), ("IDR", "14500", "Umum"))
        self.assertTrue(offer["stock_known"])
        self.assertFalse(offer["available"])
        self.assertFalse(group["confirmed"])

    def test_reloadly_maps_exact_face_to_sender_amount(self):
        self.game = "Roblox"
        calls, _, card = self.exercise("reloadly", "Reloadly", [
            {"access_token": "mock-access"},
            [{"denominationType": "RANGE"}, {"productId": 42, "productName": "Roblox UK", "global": False,
              "country": {"isoName": "GB"}, "denominationType": "FIXED", "status": "ACTIVE",
              "recipientCurrencyCode": "GBP", "senderCurrencyCode": "NGN", "senderFee": 100,
              "discountPercentage": 10, "fixedRecipientDenominations": [10, 20],
              "fixedRecipientToSenderDenominationsMap": [{"25.00": 999}, {"10.00": 17500}]}],
        ])
        self.assertEqual(calls, [
            ("POST", "https://auth.reloadly.com/oauth/token", {"client_id": self.token,
             "client_secret": "fixture-secret", "audience": "https://giftcards.reloadly.com",
             "grant_type": "client_credentials"}),
            ("GET", "https://giftcards.reloadly.com/products?productName=Roblox&includeRange=false&includeFixed=true&size=10&page=1", {}),
        ])
        self.assertEqual((card["title"], card["region"], card["delivery"]), ("10 GBP", "GB", "gift_card_code"))
        self.assertEqual((card["price"], card["currency"]), ("17500", "NGN"))

    def test_reloadly_steam_wallet_is_reference_only(self):
        self.game = "Steam"
        item = {"denominationType": "FIXED", "productId": 42, "productName": "Steam Wallet US",
                "global": False, "country": {"isoName": "US"}, "status": "ACTIVE",
                "recipientCurrencyCode": "USD", "senderCurrencyCode": "EUR", "senderFee": 0.3,
                "fixedRecipientDenominations": [10], "fixedRecipientToSenderDenominationsMap": [{"10.00": 9.4}]}
        calls, _, card = self.exercise("reloadly", "Reloadly", [
            {"access_token": "mock-access"},
            [dict(item, productId=41, productName="Steam Game Key"), item],
        ])
        self.assertIn("productName=Steam", calls[1][1])
        self.assertEqual((card["title"], card["region"], card["price"], card["currency"]),
                         ("10 USD", "US", "9.4", "EUR"))
        self.assertFalse(card["stock_known"])
        self.assertEqual(card["product_type"], "gift_card")
        ctx = self.service._plugin_ctx(OWNER)
        operator = replace(ctx, team_role="operator")
        self.assertFalse(compare_cached_provider_catalogs(operator, self.game)["partners"])
        with self.assertRaisesRegex(ValueError, "Недопустимая"):
            asyncio.run(manage_catalog(operator, self.service.plugin_manager.secrets,
                                      "reloadly", self.game, "refresh"))

    def test_reloadly_psn_aliases_deduplicate_and_exclude_subscription(self):
        self.game = "PSN"
        item = {"denominationType": "FIXED", "productId": 42, "productName": "PlayStation Store UK",
                "global": False, "country": {"isoName": "GB"}, "status": "ACTIVE",
                "recipientCurrencyCode": "GBP", "senderCurrencyCode": "USD",
                "fixedRecipientDenominations": [10], "fixedRecipientToSenderDenominationsMap": [{"10.00": 12.8}]}
        calls, _, card = self.exercise("reloadly", "Reloadly", [
            {"access_token": "mock-access"},
            [dict(item, productId=41, productName="PlayStation Plus"), item],
            {"content": [item]},
        ])
        self.assertIn("productName=PSN", calls[1][1])
        self.assertIn("productName=PlayStation", calls[2][1])
        self.assertEqual((card["title"], card["region"], card["price"], card["currency"]),
                         ("10 GBP", "GB", "12.8", "USD"))

    def test_reloadly_global_voucher_cannot_become_us_offer(self):
        self.game = "Steam"
        item = {"denominationType": "FIXED", "productId": 42, "productName": "Steam Wallet US",
                "global": True, "country": {"isoName": "US"}, "status": "ACTIVE",
                "recipientCurrencyCode": "USD", "senderCurrencyCode": "USD",
                "fixedRecipientDenominations": [10], "fixedRecipientToSenderDenominationsMap": [{"10.00": 9.8}]}
        _, _, card = self.exercise("reloadly", "Reloadly", [{"access_token": "mock-access"}, [item]])
        self.assertIsNone(card["region"])
