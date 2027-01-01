"""Signed Mini App YuPay lifecycle tests; all provider calls simulated."""
import asyncio
import unittest
from unittest.mock import patch
from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from database.models import Plan
from core.secret_store import SecretStoreError
from modules.plugin_manager import PluginManager, PluginError
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class YuPayCredentialCAS(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = dict(telegram_bot_token=TOKEN, rate_limit_requests=100)
    async def asyncSetUp(self):
        self.svc.plugin_manager = PluginManager(self.repo, self.secrets)
        self.http = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.give(A, Plan.ULTRA)
        self.connect_test_account(A)
        self.seller = self.scope(A)
        self.initial = self.secrets.put(self.seller.user_id, "ypk_initial_test")
        self.seller.save_plugin_connection("yupay_reseller", self.initial)
        self.seller.save_provider_catalog_cache("yupay_reseller", {"brands": [{"name": "initial", "products": []}]})
        self.calls = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.fail = False
        self.delay_key = None
        self.block = False
        test = self
        async def fake_me(client):
            test.calls.append(("me", client._api_key))
            return {"status": "active"}
        async def fake_catalog(client):
            test.calls.append(("catalog", client._api_key))
            if client._api_key == test.delay_key:
                test.started.set()
                await test.release.wait()
            if test.block:
                test.repo.set_user_status(test.seller.user_id, "blocked")
            if test.fail:
                raise PluginError("upstream_error")
            return {"brands":[{"name":client._api_key.replace("ypk_", ""),"products":[]}]}
        self.enterContext(patch("modules.plugin_manager.YuPayClient.me", fake_me))
        self.enterContext(patch("modules.plugin_manager.YuPayClient.catalog", fake_catalog))

    async def request(self, method, path, actor=A, body=None):
        headers={"Authorization":"tma "+signed_init_data(actor),"Origin":str(self.http.make_url("/").origin())}
        r=await self.http.request(method, "/api/plugins/yupay/"+path, headers=headers,
                                  **({"json": body} if body is not None else {}))
        return r.status, await r.json()

    def active(self):
        row=self.seller.get_plugin_connection("yupay_reseller")
        return row["secret_ref"] if row else None

    def cached(self):
        return self.seller.get_provider_catalog_cache("yupay_reseller")["payload"]["brands"][0]["name"]

    async def test_operator_cannot_rotate_or_disconnect_no_io(self):
        for actor, role in [(981234,"operator"),(981235,"analyst")]:
            self.seller.team_member_add(actor, role); self.accept_team_invite(actor)
            self.assertEqual((await self.request("POST","connect",actor,{"api_key":"ypk_new_test"}))[0],403)
            self.assertEqual((await self.request("POST","disconnect",actor,{}))[0],403)
            self.assertEqual((await self.request("GET","me",actor))[0],403)
        self.assertEqual(self.calls,[])
        self.assertEqual(self.active(),self.initial)
        self.assertEqual(self.cached(),"initial")
        self.assertEqual(self.secrets.get(self.initial,self.seller.user_id),"ypk_initial_test")

    async def test_concurrent_rotation_and_legacy_refresh_leave_exact_new_cache(self):
        self.delay_key="ypk_slow_test"
        slow=asyncio.create_task(self.request("POST","connect",body={"api_key":self.delay_key}))
        await asyncio.wait_for(self.started.wait(),2)
        status,_=await self.request("POST","connect",body={"api_key":"ypk_fast_test"})
        self.assertEqual(status,201)
        new_ref=self.active()
        self.release.set()
        self.assertEqual((await slow)[0],409)
        self.assertEqual(self.active(),new_ref)
        self.assertEqual(self.cached(),"fast_test")
        self.assertEqual(self.secrets.get(new_ref,self.seller.user_id),"ypk_fast_test")
        with self.assertRaises(SecretStoreError):
            self.secrets.get(self.initial,self.seller.user_id)
        self.delay_key="ypk_fast_test"; self.started.clear(); self.release.clear()
        read=asyncio.create_task(self.request("GET","catalog?refresh=1"))
        await asyncio.wait_for(self.started.wait(),2)
        self.assertEqual((await self.request("POST","connect",body={"api_key":"ypk_latest_test"}))[0],201)
        self.release.set()
        self.assertNotEqual((await read)[0],200)
        self.assertEqual(self.cached(),"latest_test")
        self.assertTrue(self.seller.get_provider_catalog_cache("yupay_reseller")["payload"]["credential_bound"])
        self.assertEqual(self.secrets.get(self.active(),self.seller.user_id),"ypk_latest_test")

    async def test_failed_and_revoked_rotation_preserve_previous(self):
        self.fail=True
        self.assertEqual((await self.request("POST","connect",body={"api_key":"ypk_failed_test"}))[0],502)
        self.assertEqual(self.active(),self.initial)
        self.assertEqual(self.cached(),"initial")
        self.fail=False; self.block=True
        self.assertEqual((await self.request("POST","connect",body={"api_key":"ypk_revoked_test"}))[0],403)
        self.assertEqual(self.active(),self.initial)
        self.assertEqual(self.cached(),"initial")
        self.assertEqual(self.secrets.get(self.initial,self.seller.user_id),"ypk_initial_test")

    async def test_owner_disconnect_invalidates_all_catalogues(self):
        from modules.yupay_catalog import game_cache_key
        self.seller.save_provider_catalog_cache(game_cache_key("Roblox"),{"brands":[]},expected_ref=self.initial)
        self.assertEqual((await self.request("POST","disconnect",body={}))[0],200)
        self.assertIsNone(self.active())
        self.assertIsNone(self.seller.get_provider_catalog_cache("yupay_reseller"))
        self.assertIsNone(self.seller.get_provider_catalog_cache(game_cache_key("Roblox")))
        self.assertNotEqual((await self.request("GET","catalog"))[0],200)

    async def test_unbound_legacy_snapshot_is_refreshed_not_returned_on_failure(self):
        self.fail=True
        self.assertNotEqual((await self.request("GET","catalog"))[0],200)
        self.assertEqual(self.cached(),"initial")
        self.fail=False
        status,data=await self.request("GET","catalog")
        self.assertEqual(status,200)
        self.assertEqual(data["brands"][0]["name"],"initial_test")
        self.assertTrue(data["credential_bound"])
