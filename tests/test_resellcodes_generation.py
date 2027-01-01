"""Signed ordinary Mini App, real SQLite, only synthetic provider transports."""
import asyncio
import json
import subprocess
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from database.models import Plan
from modules.plugin_manager import PluginError
from tests import test_yupay_readiness as fixture
from tests.base import OWNER, A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import signed_init_data

RSC = "resellcodes_rest"
TREE = "resellcodes/catalog?game=Steam&family=gift_cards&refresh=1"
PAGE = "resellcodes/catalog/steam_us/offers?family=gift_cards&refresh=1"
OLD = "rsc_live_" + "a" * 48
NEW = "rsc_live_" + "b" * 48


class Generation(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = {**fixture.OwnerReadiness.config_overrides, "mock_mode": False}
    save = fixture.OwnerReadiness.save
    respond = fixture.OwnerReadiness.respond

    async def asyncSetUp(self):
        self.now = datetime.now(timezone.utc)
        await fixture.OwnerReadiness.asyncSetUp(self)
        self.give(OWNER, Plan.ULTRA)
        self.connect_test_account(OWNER, "seller-A")
        self.seller = self.scope(OWNER)
        self.save()
        brand = dict(name="Steam Wallet", slug="steam-wallet", region="us")
        self.responses = {"/merchant/v2/topups": {"brands": []},
                          "/merchant/v2/vouchers": {"brands": [brand]},
                          "/merchant/v2/vouchers/steam-wallet": {"brand": brand, "skus": [dict(fixture.GIFT, fields=[])]}}
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.delay = None
        self.fail = False
        self.rsc_calls = []
        test = self

        async def fake(client, path, *, params=None):
            test.rsc_calls.append(path)
            if client._api_key == OLD and path == test.delay:
                test.started.set()
                await asyncio.wait_for(test.release.wait(), 10)
                if test.fail:
                    raise PluginError("upstream_error")
            if path == "/me":
                return {"status": "ACTIVE"}
            if path == "/gift-cards/categories":
                return {"data": [dict(category_id="steam_us", name="Steam Wallet (US)")]}
            test.assertEqual(path, "/gift-cards/categories/steam_us/cards")
            return {"offers": [dict(card_id="code-A", name="10 USD", stock=3,
                                    price_usd="9.20" if client._api_key == OLD else "9.45")]}

        self.enterContext(patch("modules.plugin_manager.ReSellCodesClient._get", fake))
        await self.request("yupay/catalog?game=Steam")
        await self.connect(OLD)
        await self.request(TREE)
        await self.request(PAGE)

    async def request(self, path, body=None, expected=200, actor=OWNER):
        headers = {"Authorization": "tma " + signed_init_data(actor), "Origin": str(self.http.make_url("/").origin())}
        response = await self.http.request("GET" if body is None else "POST", "/api/plugins/" + path,
                                           headers=headers, **({} if body is None else {"json": body}))
        text = await response.text()
        for private in (OLD, NEW, "_rsc_revision", "secret_ref"):
            self.assertNotIn(private, text)
        if expected is None:
            self.assertIn(response.status, (400, 409))
            self.assertNotIn("9.20", text)
        else:
            self.assertEqual(response.status, expected, text)
        return await response.json()

    async def connect(self, key):
        await self.request("resellcodes/connect", {"api_key": key}, 201)
        return self.seller.get_plugin_connection(RSC)["secret_ref"]

    async def compare(self, price=None):
        result = await self.request("comparison?game=Steam")
        self.assertIs(result["stats"]["ReSellCodes"]["credential_verified"], price is not None)
        offers = result["standalone_offers"] + [o for g in result["groups"] for o in g["offers"]]
        peers = [o for o in offers if o["provider"] == "ReSellCodes"]
        self.assertEqual([o["price"] for o in peers], [price] if price else [])
        self.assertTrue(all(o.get("link_ref") for o in peers))
        if not price:
            self.assertEqual(result["unmatched"]["ReSellCodes"], [])
            self.assertNotIn("9.20", json.dumps(result))
        return result

    async def test_signed_rotation_disconnect_and_js_bridge(self):
        before = await self.compare("9.20")
        old_ref = self.seller.get_plugin_connection(RSC)["secret_ref"]
        new_ref = await self.connect(NEW)
        self.assertNotEqual(old_ref, new_ref)
        self.assertIsNone(self.seller.get_provider_catalog_cache(RSC))
        rotated = await self.compare()
        await self.request(TREE)
        await self.request(PAGE)
        fresh = await self.compare("9.45")
        await self.request("resellcodes/disconnect", {})
        disconnected = await self.compare()
        self.assertIsNone(self.seller.get_provider_catalog_cache(RSC))
        with self.assertRaises(ValueError):
            self.seller.save_provider_catalog_cache(RSC, {}, expected_ref=new_ref)
        program = """
          import assert from 'node:assert/strict';
          import {readFileSync} from 'node:fs';
          globalThis.document={getElementById:()=>null};
          globalThis.window={Telegram:{WebApp:{initData:'fixture'}}};
          const {catalogueAlternatives}=await import('./bot/miniapp/static/js/screens/catalogue_alternatives.js');
          const data=JSON.parse(readFileSync(0,'utf8'));
          const row={id:'01a042ce-7bf4-7880-83bc-d9688237c93c',status:'available',section:'vouchers',
            region:'us',price:'9.77',name:'10 USD',brand:'Steam Wallet',loadedAt:new Date().toISOString()};
          const dashboard={connections:[{id:data[0].shop,active:true,status:'active'}]};
          assert.deepEqual(data.map(d=>catalogueAlternatives(row,d,dashboard).offers.map(o=>o.price)),
            [['9.77','9.20'],['9.77'],['9.77','9.45'],['9.77']]);
        """
        run = subprocess.run(["node", "--input-type=module", "-e", program], timeout=15, capture_output=True,
                             text=True, input=json.dumps([before, rotated, fresh, disconnected]))
        self.assertEqual(run.returncode, 0, run.stderr)

    async def race(self, path, delay, fail=False, body=None):
        self.delay, self.fail = delay, fail
        slow = asyncio.create_task(self.request(path, body, expected=None))
        await asyncio.wait_for(self.started.wait(), 3)
        try:
            await self.connect(NEW)
            await self.request(TREE)
            await self.request(PAGE)
            current = self.seller.get_provider_catalog_cache(RSC)
        finally:
            self.release.set()
        await slow
        self.assertEqual(self.seller.get_provider_catalog_cache(RSC), current)
        await self.compare("9.45")

    async def test_late_profile_cannot_replace_new_key(self):
        await self.race("resellcodes/connect", "/me", body={"api_key": OLD})

    async def test_late_category(self):
        await self.race(TREE, "/gift-cards/categories")

    async def test_late_offers(self):
        await self.race(PAGE, "/gift-cards/categories/steam_us/cards")

    async def test_late_error(self):
        await self.race(PAGE, "/gift-cards/categories/steam_us/cards", True)

    async def test_legacy_snapshot_never_rebound_on_tree_refresh(self):
        payload = self.seller.get_provider_catalog_cache(RSC)["payload"]
        with self.db.tx() as c:
            c.execute("UPDATE provider_catalog_cache SET payload_json=? WHERE provider_key=? AND user_id=?",
                      (json.dumps(payload), RSC, self.seller.user_id))
        await self.compare()
        await self.request(TREE)
        self.assertEqual(self.seller.get_provider_catalog_cache(RSC)["payload"]["offers_by_category"], {})
        for ref in (None, "f" * 32):
            with self.assertRaises(ValueError):
                self.seller.save_provider_catalog_cache(RSC, payload, expected_ref=ref)
            with self.assertRaises(ValueError):
                self.seller.mark_provider_catalog_sync_error(RSC, "late", expected_ref=ref)


    async def test_delegated_roles_cannot_replace_or_delete_secret(self):
        old=self.seller.get_plugin_connection(RSC)
        cache=self.seller.get_provider_catalog_cache(RSC)
        self.rsc_calls.clear()
        for actor,role in ((981234,"operator"),(981235,"analyst")):
            self.seller.team_member_add(actor,role)
            self.accept_team_invite(actor)
            await self.request("resellcodes/connect",{"api_key":NEW},403,actor)
            await self.request("resellcodes/disconnect",{},403,actor)
        self.assertEqual(self.rsc_calls,[])
        self.assertEqual(self.seller.get_plugin_connection(RSC),old)
        self.assertEqual(self.seller.get_provider_catalog_cache(RSC),cache)
        self.assertEqual(self.secrets.get(old["secret_ref"],self.seller.user_id),OLD)

    async def test_subscription_revoked_while_proposed_key_profile_waits(self):
        self.give(A,Plan.ULTRA)
        self.connect_test_account(A,"other-seller")
        scope=self.scope(A)
        await self.request("resellcodes/connect",{"api_key":NEW},201,A)
        await self.request(TREE,actor=A)
        await self.request(PAGE,actor=A)
        old=scope.get_plugin_connection(RSC)
        cache=scope.get_provider_catalog_cache(RSC)
        self.delay="/me"
        slow=asyncio.create_task(self.request("resellcodes/connect",{"api_key":OLD},403,A))
        await asyncio.wait_for(self.started.wait(),3)
        try:
            self.repo.set_subscription_features(scope.user_id,[])
        finally:
            self.release.set()
        await slow
        self.assertEqual(scope.get_plugin_connection(RSC),old)
        self.assertEqual(scope.get_provider_catalog_cache(RSC),cache)
        self.assertEqual(self.secrets.get(old["secret_ref"],scope.user_id),NEW)
