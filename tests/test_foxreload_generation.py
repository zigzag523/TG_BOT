"""Signed ordinary Mini App, credential revision races, synthetic provider transport only."""
import asyncio
import json
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from database.models import Plan
from modules.plugin_manager import PluginError, PluginManager
from tests.base import OWNER, A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data

FOX = "foxreload_rest"
OLD, NEW = "fox-old-test-key", "fox-new-test-key"
TREE = "foxreload/catalog?game=PUBG+Mobile&refresh=1"
PAGE = "foxreload/catalog/fox-pubg/products?refresh=1"


class FoxGeneration(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = dict(mock_mode=False, telegram_bot_token=TOKEN, rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(OWNER, Plan.ULTRA)
        self.connect_test_account(OWNER, "seller-A")
        self.scope_a = self.scope(OWNER)
        self.give(A, Plan.ULTRA)
        self.connect_test_account(A, "seller-B")
        self.scope_b = self.scope(A)
        self.svc.plugin_manager = PluginManager(self.repo, self.secrets)
        self.http = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.delay, self.fail = None, False
        self.fox_calls = []
        test = self

        async def wait(client, action):
            test.fox_calls.append(action)
            if client._api_key == OLD and test.delay == action:
                test.started.set()
                await asyncio.wait_for(test.release.wait(), 10)
                if test.fail:
                    raise PluginError("upstream_error")

        async def me(client):
            await wait(client, "me")
            return {"id": "fox-user", "isActive": True}

        async def categories(client, game):
            await wait(client, "tree")
            return [dict(id="fox-pubg", game=game, name="PUBG Mobile Global Auto", region="GLOBAL")]

        async def products(client, category_id, *, game, category_name):
            await wait(client, "products")
            test.assertEqual(category_id, "fox-pubg")
            return dict(currency="RUB", game=game, category=dict(id=category_id, name=category_name),
                        products=[dict(id="fox-60uc", name="PUBG Mobile 60 UC", currency="RUB",
                                       price="75.00" if client._api_key == OLD else "85.00",
                                       quantity=3, deliveryType="direct_topup", platform="mobile")], product_count=1)

        self.enterContext(patch("modules.plugin_manager.FoxReloadClient.me", me))
        self.enterContext(patch("modules.plugin_manager.FoxReloadClient.categories_for_game", categories))
        self.enterContext(patch("modules.plugin_manager.FoxReloadClient.products_for_selected_category", products))
        await self.connect(OLD)
        await self.request(TREE)
        await self.request(PAGE)

    async def request(self, path, body=None, expected=200, actor=OWNER):
        headers = {"Authorization": "tma " + signed_init_data(actor), "Origin": str(self.http.make_url("/").origin())}
        response = await self.http.request("GET" if body is None else "POST", "/api/plugins/" + path,
                                           headers=headers, **({} if body is None else {"json": body}))
        value = await response.text()
        for secret in (OLD, NEW, "_fox_revision", "secret_ref"):
            self.assertNotIn(secret, value)
        if expected is None:
            self.assertIn(response.status, (400, 409), value)
            self.assertNotIn("75.00", value)
        else:
            self.assertEqual(response.status, expected, value)
        return await response.json()

    async def connect(self, key):
        await self.request("foxreload/connect", {"api_key": key}, 201)
        return self.scope_a.get_plugin_connection(FOX)["secret_ref"]

    async def compare(self, price=None):
        result = await self.request("comparison?game=PUBG+Mobile")
        self.assertIs(result["stats"]["FoxReload"]["credential_verified"], price is not None)
        peers = [o for o in result["standalone_offers"] + [o for g in result["groups"] for o in g["offers"]]
                 if o["provider"] == "FoxReload"]
        self.assertEqual([o["price"] for o in peers], [price] if price else [])
        self.assertTrue(all(o.get("link_ref") for o in peers))
        if price is None:
            self.assertEqual(result["unmatched"]["FoxReload"], [])
            self.assertNotIn("75.00", json.dumps(result))

    async def test_rotate_disconnect_and_other_scope(self):
        await self.compare("75.00")
        other = await self.request("comparison?game=PUBG+Mobile", actor=A)
        self.assertFalse(other["stats"]["FoxReload"]["credential_verified"])
        old_ref = self.scope_a.get_plugin_connection(FOX)["secret_ref"]
        new_ref = await self.connect(NEW)
        self.assertNotEqual(old_ref, new_ref)
        self.assertIsNone(self.scope_a.get_provider_catalog_cache(FOX))
        await self.compare()
        await self.request(TREE)
        await self.request(PAGE)
        await self.compare("85.00")
        await self.request("foxreload/disconnect", {})
        await self.compare()
        self.assertIsNone(self.scope_a.get_provider_catalog_cache(FOX))
        self.assertIsNone(self.scope_b.get_plugin_connection(FOX))
        with self.assertRaises(ValueError):
            self.scope_a.save_provider_catalog_cache(FOX, {}, expected_ref=new_ref)

    async def _race(self, path, delay, fail=False, body=None):
        self.delay, self.fail = delay, fail
        slow = asyncio.create_task(self.request(path, body, expected=None))
        await asyncio.wait_for(self.started.wait(), 3)
        try:
            await self.connect(NEW)
            await self.request(TREE)
            await self.request(PAGE)
            current = self.scope_a.get_provider_catalog_cache(FOX)
        finally:
            self.release.set()
        await slow
        self.assertEqual(self.scope_a.get_provider_catalog_cache(FOX), current)
        await self.compare("85.00")

    async def test_late_profile_cannot_replace_new_key(self):
        await self._race("foxreload/connect", "me", body={"api_key": OLD})

    async def test_late_category(self):
        await self._race(TREE, "tree")

    async def test_late_products(self):
        await self._race(PAGE, "products")

    async def test_late_error(self):
        await self._race(PAGE, "products", True)

    async def test_unbound_snapshot_never_republished_by_tree_refresh(self):
        payload = self.scope_a.get_provider_catalog_cache(FOX)["payload"]
        with self.db.tx() as c:
            c.execute("UPDATE provider_catalog_cache SET payload_json=? WHERE provider_key=? AND user_id=?",
                      (json.dumps(payload), FOX, self.scope_a.user_id))
        await self.compare()
        await self.request(TREE)
        self.assertEqual(self.scope_a.get_provider_catalog_cache(FOX)["payload"]["products_by_category"], {})
        for ref in (None, "f" * 32):
            with self.assertRaises(ValueError):
                self.scope_a.save_provider_catalog_cache(FOX, payload, expected_ref=ref)
            with self.assertRaises(ValueError):
                self.scope_a.mark_provider_catalog_sync_error(FOX, "late", expected_ref=ref)


    async def test_delegated_roles_cannot_replace_or_delete_secret(self):
        old=self.scope_a.get_plugin_connection(FOX)
        cache=self.scope_a.get_provider_catalog_cache(FOX)
        self.fox_calls.clear()
        for actor,role in ((981234,"operator"),(981235,"analyst")):
            self.scope_a.team_member_add(actor,role)
            self.accept_team_invite(actor)
            await self.request("foxreload/connect",{"api_key":NEW},403,actor)
            await self.request("foxreload/disconnect",{},403,actor)
        self.assertEqual(self.fox_calls,[])
        self.assertEqual(self.scope_a.get_plugin_connection(FOX),old)
        self.assertEqual(self.scope_a.get_provider_catalog_cache(FOX),cache)
        self.assertEqual(self.secrets.get(old["secret_ref"],self.scope_a.user_id),OLD)

    async def test_subscription_revoked_while_proposed_key_profile_waits(self):
        await self.request("foxreload/connect",{"api_key":NEW},201,A)
        await self.request(TREE,actor=A)
        await self.request(PAGE,actor=A)
        old=self.scope_b.get_plugin_connection(FOX)
        cache=self.scope_b.get_provider_catalog_cache(FOX)
        self.delay="me"
        slow=asyncio.create_task(self.request("foxreload/connect",{"api_key":OLD},403,A))
        await asyncio.wait_for(self.started.wait(),3)
        try:
            self.repo.set_subscription_features(self.scope_b.user_id,[])
        finally:
            self.release.set()
        await slow
        self.assertEqual(self.scope_b.get_plugin_connection(FOX),old)
        self.assertEqual(self.scope_b.get_provider_catalog_cache(FOX),cache)
        self.assertEqual(self.secrets.get(old["secret_ref"],self.scope_b.user_id),NEW)
