"""Real signed Mini App route, temporary encrypted secrets, synthetic HTTP only."""
import unittest
from unittest.mock import patch

import httpx
from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from modules.plugin_manager import PluginManager
from tests.base import A, OWNER
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


PATH = "/api/admin/procurement/yupay/roblox-check"
BODY = {"action": "check_my_saved_yupay_roblox_catalog_only"}
KEY = "ypk_synthetic_owner_only"
BRAND = dict(name="Roblox", slug="roblox", region="br")
CARD = dict(name="Roblox Gift Cards", slug="roblox-gift-cards", region="us")
PLAYER = dict(key="player_id", required=True, type="number")
SKU = dict(sku_id="01a042ce-7bf4-7880-83bc-d9688237c93b", name="80 Robux",
           fields=[PLAYER], price_usd="0.70", in_stock=True, stock=None)
GIFT = dict(sku_id="01a042ce-7bf4-7880-83bc-d9688237c93c", name="10 USD",
            price_usd="9.77", in_stock=True, stock=3)
PROFILE = dict(status="active", title="private", merchant_id=1234, balance_usd="101.02")


class OwnerReadiness(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = dict(telegram_bot_token=TOKEN, rate_limit_requests=100)

    async def asyncSetUp(self):
        self.svc.plugin_manager = PluginManager(self.repo, self.secrets)
        self.http = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.calls = []
        self.responses = {}
        client = httpx.AsyncClient

        def offline(**kwargs):
            self.assertFalse(kwargs["trust_env"])
            self.assertFalse(kwargs["follow_redirects"])
            return client(transport=httpx.MockTransport(self.respond), **kwargs)

        self.enterContext(patch("modules.yupay_readiness.httpx.AsyncClient", side_effect=offline))
        self.save(A, "ypk_unrelated_seller")

    def save(self, actor=OWNER, key=KEY):
        scope = self.scope(actor)
        ref = self.secrets.put(scope.user_id, key)
        scope.save_plugin_connection("yupay_reseller", ref)
        return ref

    def respond(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.host, "api.yupay.uz")
        self.assertFalse(request.url.query or request.content)
        self.assertEqual(request.headers["authorization"], "Bearer " + KEY)
        self.calls.append(request.url.path)
        reply = self.responses[request.url.path]
        if callable(reply):
            reply = reply()
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    async def post(self, body=BODY, actor=OWNER, status=200, origin=None, path=PATH):
        headers = {"Origin": origin or str(self.http.make_url("/").origin()), "Content-Type": "application/json"}
        if actor:
            headers["Authorization"] = "tma " + signed_init_data(actor)
        response = await self.http.post(path, headers=headers, **(
            {"data": body} if isinstance(body, str) else {"json": body}))
        self.assertEqual(response.status, status, await response.text())
        self.assertIn("no-store", response.headers["Cache-Control"])
        for text in (KEY, "private", "merchant_id", "balance_usd", "101.02", "seller_secret"):
            self.assertNotIn(text, await response.text())
        return await response.json()

    async def test_owner_only_explicit(self):
        await self.post(actor=None, status=401)
        await self.post(actor=A, status=403)
        await self.post(origin="https://other.invalid", status=403)
        await self.post(path=PATH+"?seller_id=1", status=400)
        await self.post(body='{"action":"a","action":"b"}', status=400)
        for body in ({}, dict(BODY, player_id="1"), dict(BODY, api_key="x"), dict(BODY, seller_id=A)):
            await self.post(body, status=400)
        self.assertEqual((await self.post())["reason"], "owner_connection_missing")
        ref = self.save()
        self.secrets.delete(ref, self.scope(OWNER).user_id)
        self.assertEqual((await self.post())["reason"], "owner_secret_unavailable")
        self.assertFalse(self.calls)

    async def test_exact_evidence(self):
        self.save()
        self.responses = {
            "/merchant/v2/me": PROFILE,
            "/merchant/v2/topups": {"brands": [BRAND, dict(name="Other", slug="other")]},
            "/merchant/v2/vouchers": {"brands": [CARD]},
            "/merchant/v2/topups/roblox": dict(brand=BRAND, skus=[dict(SKU, secret=KEY)]),
            "/merchant/v2/vouchers/roblox-gift-cards": dict(brand=CARD, skus=[dict(GIFT, code="private")]),
        }
        result = await self.post()
        self.assertEqual(self.calls, list(self.responses))
        self.assertEqual(result["readiness"], "catalog_verified")
        topup, gift = result["items"]
        self.assertEqual((topup["robux"], topup["required_fields"], topup["price_usd"], topup["sku_id"]),
                         (80, ["player_id"], "0.70", SKU["sku_id"]))
        self.assertEqual((gift["face_value"], gift["face_currency"], gift["stock"], gift["region"],
                          gift["required_fields"], gift["price_usd"]), ("10", "USD", 3, "us", [], "9.77"))
        self.assertNotIn("robux", gift)

    async def test_voucher_explicit_robux_not_topup_or_currency(self):
        self.save()
        self.responses = {"/merchant/v2/me": PROFILE, "/merchant/v2/topups": {"brands": []},
                          "/merchant/v2/vouchers": {"brands": [CARD]},
                          "/merchant/v2/vouchers/roblox-gift-cards": {"brand": CARD, "skus": [dict(GIFT, name="50 Robux", fields=None, price_usd="0.7700")]}}
        result = await self.post()
        self.assertEqual(result["readiness"], "catalog_verified")
        item = result["items"][0]
        self.assertEqual((item["section"], item["robux"], item["price_usd"], item["required_fields"]), ("vouchers", 50, "0.7700", []))
        self.assertNotIn("face_currency", item)

    async def test_ambiguity(self):
        self.save()
        self.responses = {"/merchant/v2/me": PROFILE, "/merchant/v2/topups": {"brands": [BRAND]},
                          "/merchant/v2/vouchers": {"brands": []}}
        for rows in ([SKU, SKU], [GIFT], [dict(SKU, price_usd=0.7)], [dict(SKU, name="80+10 Robux")],
                     [dict(SKU, fields=[PLAYER, dict(PLAYER, key="password")])],
                     [dict(SKU, in_stock=False)], [dict(SKU, stock=0)], [dict(SKU, currency="RUB")]):
            self.responses["/merchant/v2/topups/roblox"] = dict(brand=BRAND, skus=rows)
            self.assertEqual((await self.post())["readiness"], "unknown")
        self.responses["/merchant/v2/topups"] = dict(brands=[dict(BRAND, slug="../orders")])
        self.calls.clear()
        self.assertEqual((await self.post())["reason"], "no_exact_sku")
        self.assertEqual(len(self.calls), 3)
        self.responses["/merchant/v2/topups"] = dict(brands=[dict(BRAND, slug=f"roblox-{i}") for i in range(7)])
        self.assertEqual((await self.post())["reason"], "brand_limit")

    async def test_no_retries_or_redirects(self):
        self.save()
        for reply, reason in [(httpx.Response(403, text=KEY), "access_denied"),
                              (httpx.Response(429), "rate_limited"),
                              (httpx.ReadTimeout(KEY), "timeout"),
                              (httpx.Response(302, headers={"Location": "https://other.invalid"}), "upstream_unavailable"),
                              (httpx.Response(200, content=b'{"status":"active","status":"active"}'), "invalid_response"),
                              (dict(PROFILE, status="frozen"), "account_unconfirmed")]:
            self.calls.clear()
            self.responses["/merchant/v2/me"] = reply
            self.assertEqual((await self.post())["reason"], reason)
            self.assertEqual(self.calls, ["/merchant/v2/me"])

    async def test_rotated_connection(self):
        self.save()

        def rotate():
            self.save(key="ypk_synthetic_rotated")
            return dict(status="frozen")
        self.responses["/merchant/v2/me"] = rotate
        self.assertEqual((await self.post())["reason"], "connection_changed")

    async def test_region_is_not_inferred_from_currency(self):
        card = dict(CARD, region=None)
        self.save()
        self.responses = {
            "/merchant/v2/me": PROFILE,
            "/merchant/v2/topups": {"brands": []},
            "/merchant/v2/vouchers": {"brands": [card]},
            "/merchant/v2/vouchers/roblox-gift-cards": dict(brand=card, skus=[GIFT]),
        }
        result = await self.post()
        self.assertEqual(result["readiness"], "unknown")
        self.assertIsNone(result["items"][0]["region"])
        self.assertEqual(result["items"][0]["face_currency"], "USD")
        self.responses["/merchant/v2/vouchers/roblox-gift-cards"] = dict(brand=CARD, skus=[GIFT])
        self.assertEqual((await self.post())["reason"], "catalog_mismatch")
