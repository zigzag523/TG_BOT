import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import httpx

from bot.services.plugin_ops import PluginOpsMixin
from core.permissions import Feature
from modules.plugin_manager import G2BulkPublicProviderPlugin, PluginManager
from modules.provider_comparison import compare_cached_provider_catalogs
from tests.resellcodes_fixture import save_rsc
from tests.base import Base, OWNER


class G2BulkFieldsTests(Base):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.ctx = self.perms.authorize(OWNER, Feature.PLUGINS)
        self.posts = []
        self.count = 1
        self.region = "GLOBAL"
        self.platform = "mobile"
        self.game_meta = {}
        self.info = dict(fields=["userid", "serverid", "charname"], notes="", extra="hidden")
        self.failure = None

    def handler(self, req):
        self.assertEqual(req.url.host, "api.g2bulk.com")
        self.assertFalse(set(req.headers) & {"authorization", "x-api-key", "cookie"})
        if req.method == "POST":
            self.assertEqual(req.url.path, "/v1/games/fields")
            self.posts.append(json.loads(req.content))
            if self.failure == "timeout":
                raise httpx.ReadTimeout("no metadata")
            if self.failure:
                return httpx.Response(self.failure, headers={"location": "https://example.invalid"})
            return httpx.Response(200, json=dict(code="200", info=self.info))
        self.assertEqual(req.method, "GET")
        if req.url.path == "/v1/games":
            data = dict(games=[dict(code=f"pubgm{i}", name="PUBG Mobile") for i in range(self.count)])
        elif req.url.path == "/v1/category":
            data = dict(categories=[])
        elif req.url.path == "/v1/products":
            data = dict(products=[])
        else:
            data = dict(game=dict(code=req.url.path.split("/")[-2], name="PUBG Mobile", **self.game_meta),
                        catalogues=[dict(id=1, name="60 UC", amount=0.85, variant="Auto",
                                         stock=5, region=self.region, platform=self.platform)])
        return httpx.Response(200, json=dict(success=True, **data))

    def load(self):
        async def run():
            provider = G2BulkPublicProviderPlugin(fields_transport=httpx.MockTransport(self.handler))
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
                with patch("modules.plugin_manager._shared_http_client", return_value=client):
                    return await provider.execute(self.ctx, "catalog_read", {}, "read-only")
        catalog = asyncio.run(run())
        self.ctx.scope.save_provider_catalog_cache("g2bulk_public", catalog)
        return compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")

    def test_unmatched_and_budget(self):
        self.count = 8
        self.info["notes"] = "Not available for Indonesia users"
        result = self.load()
        self.assertEqual(self.posts, [{"game": f"pubgm{i}"} for i in range(5)])
        rows = result["unmatched"]["G2Bulk"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0]["topup_info"], dict(fields=self.info["fields"], notes=self.info["notes"]))
        self.assertIsNone(rows[-1]["topup_info"])
        self.assertTrue(all(row["region"] is None for row in rows))

    def test_identity_requires_unambiguous_region(self):
        save_rsc(self.ctx.scope, {
            "categories_by_game": {"topups:PUBG Mobile": {"categories": [
                dict(category_id="pubg", game="PUBG Mobile", name="PUBG Mobile Global Auto",
                     region="GLOBAL", variant="Auto", fulfillment_type="direct_topup")]}},
            "offers_by_category": {"topups:pubg": {"data": {"offers": [
                dict(offer_id="60_uc", name="60 UC", price_usd="0.9", stock=4, platform="mobile")]}}}})
        for region, note, expected in [("GLOBAL", "", True), (None, "GLOBAL", False),
                                       ("GLOBAL", "Not available for Indonesia users", False),
                                       ("GLOBAL", "Europe", False), ("unknown", "", False)]:
            self.region = region
            self.info["notes"] = note
            group, = self.load()["groups"]
            self.assertEqual(group["identity_confirmed"], expected)
            row, = [r for r in group["offers"] if r["provider"] == "G2Bulk"]
            self.assertEqual(row["topup_info"]["notes"], note)
            if not expected:
                self.assertNotIn("link_ref", row)
        # A matching region alone is not evidence of a compatible device.
        self.region, self.info["notes"], self.platform = "GLOBAL", "", None
        group, = self.load()["groups"]
        self.assertFalse(group["confirmed"])
        self.assertFalse(group["identity_confirmed"])
        self.assertTrue(any("платформа" in reason for reason in group["reasons"]))

    def test_game_region_conflict(self):
        self.game_meta["region"] = "Europe"
        row, = self.load()["unmatched"]["G2Bulk"]
        self.assertIsNone(row["region"])
        self.assertEqual(row["price"], "0.85")

    def test_metadata_failure_keeps_prices(self):
        for self.failure in ("timeout", 302, 429, 503, None):
            self.info["fields"] = ["userid", "password"]
            row, = self.load()["unmatched"]["G2Bulk"]
            self.assertEqual((row["price"], row["currency"]), ("0.85", "USD"))
            self.assertIsNone(row["topup_info"])
            self.assertIsNone(row["region"])

    def _service(self, handler):
        service = PluginOpsMixin()
        service.perms = self.perms
        service.plugin_manager = PluginManager(self.repo, Mock())
        service.plugin_manager.g2bulk_provider = G2BulkPublicProviderPlugin(
            fields_transport=httpx.MockTransport(handler))
        return service

    def test_refresh_preserves_prices_with_little_time_left(self):
        async def scenario():
            started = asyncio.Event()

            async def slow_fields(request):
                started.set()
                await asyncio.Event().wait()

            service = self._service(slow_fields)
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
                with patch("modules.plugin_manager._shared_http_client", return_value=client), \
                        patch("modules.comparison_refresh.SOURCE_SECONDS", 1.25):
                    result = await service.miniapp_refresh_prices(OWNER, {"game": "PUBG Mobile", "shop": "0"})
            self.assertTrue(started.is_set())
            self.assertEqual(next(r["status"] for r in result["results"] if r["provider"] == "G2Bulk"), "updated")
            cache = self.ctx.scope.get_provider_catalog_cache("g2bulk_public")
            self.assertEqual(cache["payload"]["games"][0]["catalogues"][0]["amount"], "0.85")
        asyncio.run(scenario())

    def test_refresh_skips_fields_inside_save_reserve(self):
        async def scenario():
            service = self._service(self.handler)
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
                with patch("modules.plugin_manager._shared_http_client", return_value=client), \
                        patch("modules.comparison_refresh.SOURCE_SECONDS", 0.8):
                    result = await service.miniapp_refresh_prices(OWNER, {"game": "PUBG Mobile", "shop": "0"})
            self.assertEqual(next(r["status"] for r in result["results"] if r["provider"] == "G2Bulk"), "updated")
            self.assertEqual(self.posts, [])
        asyncio.run(scenario())

    def test_external_cancellation_propagates(self):
        async def scenario():
            started = asyncio.Event()

            async def slow_fields(request):
                started.set()
                await asyncio.Event().wait()

            service = self._service(slow_fields)
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
                with patch("modules.plugin_manager._shared_http_client", return_value=client):
                    task = asyncio.create_task(service.miniapp_refresh_prices(
                        OWNER, {"game": "PUBG Mobile", "shop": "0"}))
                    await asyncio.wait_for(started.wait(), 2)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
        asyncio.run(scenario())
