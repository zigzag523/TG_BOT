"""Shared partner cache/revision lifecycle; normal signed API, no real supplier traffic."""
import asyncio
import json
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from database.models import Plan
from modules import provider_comparison
from modules.partner_catalogs import _cache_key, _row, scoped_key
from modules.plugin_manager import PluginManager
from tests.base import OWNER, A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data

GAME, PROVIDER = "PUBG Mobile", "bulkepin"
OLD, NEW = "fixture-old-partner", "fixture-new-partner"


class PartnerGeneration(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = dict(mock_mode=False, telegram_bot_token=TOKEN, rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(OWNER, Plan.ULTRA)
        self.shop = self.connect_test_account(OWNER, "seller-A")
        self.give(A, Plan.ULTRA)
        self.other_shop = self.connect_test_account(A, "seller-B")
        self.seller = self.scope(OWNER)
        self.key = scoped_key(self.seller, PROVIDER)
        self.svc.plugin_manager = PluginManager(self.repo, self.secrets)
        self.http = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.delay = self.fail = False

        async def reader(client, game):
            old = client.headers["Authorization"] == "Bearer " + OLD
            if old and self.delay:
                self.started.set()
                await asyncio.wait_for(self.release.wait(), 10)
                if self.fail:
                    raise ValueError("upstream")
            return [_row("sku", game, "60 UC", "0.75" if old else "0.85", "USD", True,
                         "GLOBAL", "mobile", "direct_topup", preview=False)]

        self.enterContext(patch.dict("modules.partner_catalogs._READERS", {PROVIDER: reader}))
        await self.action("connect", token=OLD)
        await self.action("refresh")
        self.old = self.seller.get_plugin_connection(self.key)
        self.old_keys = [_cache_key(self.key, self.old, game) for game in (None, GAME)]
        # Existing exact current hash-keyed snapshots are still available.
        await self.compare("0.75")

    def headers(self, actor=OWNER):
        return {"Authorization": "tma " + signed_init_data(actor),
                "Origin": str(self.http.make_url("/").origin())}

    async def action(self, action, expected=200, actor=OWNER, shop=None, **extra):
        response = await self.http.post("/api/plugins/comparison/catalog", headers=self.headers(actor),
            json=dict(provider=PROVIDER, game=GAME, action=action, shop=str(self.shop if shop is None else shop), **extra))
        raw = await response.text()
        for secret in (OLD, NEW, "secret_ref"):
            self.assertNotIn(secret, raw)
        if expected is None:
            self.assertIn(response.status, (400, 409), raw)
        else:
            self.assertEqual(response.status, expected, raw)
        return await response.json()

    async def compare(self, price=None, actor=OWNER, status=200):
        response = await self.http.get("/api/plugins/comparison?game=PUBG+Mobile",headers=self.headers(actor))
        raw = await response.text()
        self.assertEqual(response.status,status,raw)
        for secret in (OLD, NEW, "secret_ref"):
            self.assertNotIn(secret, raw)
        if status!=200:
            self.assertNotIn("0.75",raw)
            return
        data = await response.json()
        self.assertEqual(data["stats"]["Bulk Epin"]["credential_verified"], price is not None)
        offers = [o for g in data["groups"] for o in g["offers"]] + data["standalone_offers"]
        offers = [o for o in offers if o["provider"] == "Bulk Epin"]
        self.assertEqual([o["price"] for o in offers], [price] if price else [])
        if price is None:
            self.assertNotIn("0.75",raw)

    def age(self):
        with self.db.tx() as c:
            c.execute("UPDATE provider_catalog_cache SET last_attempt_at='2020-01-01T00:00:00+00:00' "
                      "WHERE user_id=? AND provider_key=?", (self.seller.user_id,self.old_keys[0]))

    async def test_rotate_disconnect_and_exact_scope(self):
        # Seed another provider's row: the exact credential purge must not delete it.
        other_key=scoped_key(self.seller,"topix")
        self.seller.save_plugin_connection(other_key,"c"*32)
        marker=_cache_key(other_key,self.seller.get_plugin_connection(other_key))
        self.seller.save_provider_catalog_cache(marker, {"game":GAME,"rows":[]})
        other=self.scope(A)
        other_key=scoped_key(other,PROVIDER)
        other.save_plugin_connection(other_key,"d"*32)
        other_cache=_cache_key(other_key,other.get_plugin_connection(other_key),GAME)
        other.save_provider_catalog_cache(other_cache, {"game":GAME,"rows":[]})
        await self.action("connect",token=NEW)
        for key in self.old_keys:self.assertIsNone(self.seller.get_provider_catalog_cache(key))
        self.assertIsNotNone(self.seller.get_provider_catalog_cache(marker))
        self.assertIsNotNone(other.get_provider_catalog_cache(other_cache))
        await self.compare()
        await self.action("refresh")
        await self.compare("0.85")
        new=self.seller.get_plugin_connection(self.key)
        await self.action("disconnect")
        for game in (None,GAME):self.assertIsNone(self.seller.get_provider_catalog_cache(_cache_key(self.key,new,game)))
        await self.compare()

    async def race(self, fail=False, disconnect=False):
        self.delay=True;self.fail=fail;self.age()
        slow=asyncio.create_task(self.action("refresh",expected=None))
        await asyncio.wait_for(self.started.wait(),3)
        try:
            if disconnect:
                await self.action("disconnect")
            else:
                await self.action("connect",token=NEW)
                await self.action("refresh")
        finally:
            self.release.set()
        await slow
        for key in self.old_keys:self.assertIsNone(self.seller.get_provider_catalog_cache(key))
        await self.compare(None if disconnect else "0.85")

    async def test_late_success_after_rotation(self):
        await self.race()

    async def test_late_error_after_disconnect(self):
        await self.race(fail=True,disconnect=True)

    async def test_comparison_rotation_after_snapshot_never_serializes_old_price(self):
        original=provider_comparison._partner_offers
        def rotated(candidates,diag,provider,cache,game):
            original(candidates,diag,provider,cache,game)
            if provider=="Bulk Epin":
                self.seller.save_plugin_connection(self.key,"e"*32,expected_ref=self.old["secret_ref"],partner_games=(GAME,))
        with patch("modules.provider_comparison._partner_offers",rotated):
            await self.compare(status=400)
        await self.compare()

    async def test_cancel_after_disconnect_does_not_recreate_old_rows(self):
        self.delay=True;self.age()
        slow=asyncio.create_task(self.svc.miniapp_comparison_catalog(OWNER,
            dict(provider=PROVIDER,game=GAME,action="refresh",shop=str(self.shop))))
        await asyncio.wait_for(self.started.wait(),3)
        try:
            await self.action("disconnect")
        finally:
            slow.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await slow
        for key in self.old_keys:self.assertIsNone(self.seller.get_provider_catalog_cache(key))
        await self.compare()

    async def test_legacy_latest_only_failure_preserves_exact_game_prices(self):
        old=self.seller.get_provider_catalog_cache(self.old_keys[0])
        with self.db.tx() as c:
            c.execute("DELETE FROM provider_catalog_cache WHERE user_id=? AND provider_key=?",
                      (self.seller.user_id,self.old_keys[1]))
        self.age()
        async def fail(*args):
            raise ValueError("unavailable")
        with patch.dict("modules.partner_catalogs._READERS",{PROVIDER:fail}):
            await self.action("refresh",expected=502)
        retained=self.seller.get_provider_catalog_cache(self.old_keys[1])
        self.assertEqual(retained["payload"],old["payload"])
        self.assertEqual(retained["last_success_at"],old["last_success_at"])
        self.assertEqual(retained["sync_status"],"error")


    async def test_delegated_roles_cannot_mutate_partner_credentials(self):
        old=self.seller.get_plugin_connection(self.key)
        old_cache=self.seller.get_provider_catalog_cache(self.old_keys[0])
        with patch.object(self.secrets,"put",wraps=self.secrets.put) as put:
            for actor,role in ((981234,"operator"),(981235,"analyst")):
                self.seller.team_member_add(actor,role)
                self.accept_team_invite(actor)
                await self.action("connect",expected=403,actor=actor,token=NEW)
                await self.action("disconnect",expected=403,actor=actor)
            put.assert_not_called()
        self.assertEqual(self.seller.get_plugin_connection(self.key),old)
        self.assertEqual(self.seller.get_provider_catalog_cache(self.old_keys[0]),old_cache)
        self.assertEqual(self.secrets.get(old["secret_ref"],self.seller.user_id),OLD)

    async def test_grant_revoked_between_secret_storage_and_locked_cas(self):
        other=self.scope(A)
        key=scoped_key(other,PROVIDER)
        await self.action("connect",actor=A,shop=self.other_shop,token=OLD)
        await self.action("refresh",actor=A,shop=self.other_shop)
        old=other.get_plugin_connection(key)
        cache_key=_cache_key(key,old)
        previous_cache=other.get_provider_catalog_cache(cache_key)
        put=self.secrets.put
        def revoke(uid,value):
            ref=put(uid,value)
            self.repo.set_subscription_features(uid,[])
            return ref
        with patch.object(self.secrets,"put",side_effect=revoke):
            await self.action("connect",expected=403,actor=A,shop=self.other_shop,token=NEW)
        self.assertEqual(other.get_plugin_connection(key),old)
        self.assertEqual(other.get_provider_catalog_cache(cache_key),previous_cache)
        self.assertEqual(self.secrets.get(old["secret_ref"],other.user_id),OLD)
