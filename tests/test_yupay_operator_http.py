"""Use real signed Mini App authorization and synthetic provider GET only."""
from dataclasses import asdict, replace
import unittest
from unittest.mock import patch

import httpx
from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from modules.yupay_operator_funding import FundingAttestation, OperatorFunding
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from tests.base import A, OWNER
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


PREFIX = "/api/admin/procurement/yupay/"
PROFILE = {"action": "read_my_saved_yupay_operator_profile"}


class OperatorHTTP(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = dict(telegram_bot_token=TOKEN, rate_limit_requests=100)

    async def client(self, **changes):
        config = replace(self.config, **changes)
        http = TestClient(TestServer(create_app(config, self.make(config))))
        await http.start_server()
        self.addAsyncCleanup(http.close)
        return http

    async def asyncSetUp(self):
        ref = self.secrets.put(self.scope(OWNER).user_id, "ypk_fixture_only")
        self.scope(OWNER).save_plugin_connection("yupay_reseller", ref)
        self.calls = []
        self.balance = "6"
        self.http = await self.client()
        self.terms = asdict(FundingAttestation("TEST-RECEIPT", "6", 60000, 0, 0, 0, 0,
            int(self.now.timestamp()) + 3600, "external_funding_received_and_checked_full_deposit"))
        self.patcher = patch("bot.miniapp.procurement_operator.OperatorFunding",
            side_effect=lambda perms, secrets: OperatorFunding(perms, secrets,
                transport_factory=lambda key: YuPayMerchantTransport(key,
                    transport=httpx.MockTransport(self.provider))))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def provider(self, request):
        self.calls.append((request.method, request.url.path))
        self.assertEqual(self.calls[-1], ("GET", "/merchant/v2/me"))
        return httpx.Response(200, json={"merchant_id":"test-merchant", "status":"active","balance_usd":self.balance})

    async def post(self, route, data, *, actor=OWNER, origin=None, status=200, client=None):
        http = client or self.http
        headers = {"Origin": origin or str(http.make_url("/").origin()),"Content-Type":"application/json"}
        if actor is not None:
            headers["Authorization"] = "tma " + signed_init_data(actor)
        kwargs = {"data":data} if isinstance(data,str) else {"json":data}
        resp = await http.post(PREFIX+route, headers=headers, **kwargs)
        self.assertEqual(resp.status, status, await resp.text())
        self.assertIn("no-store", resp.headers["Cache-Control"])
        return await resp.json()

    async def test_explicit_owner_and_no_mock_access(self):
        for route, data in (("operator-profile",PROFILE),("funding-attest",self.terms)):
            await self.post(route,data,actor=None,status=401)
            await self.post(route,data,actor=A,status=403)
            await self.post(route,data,origin="https://elsewhere.invalid",status=403)
            await self.post(route+"?owner=1",data,status=400)
            await self.post(route,dict(data,owner_id=1),status=400)
        await self.post("operator-profile",PROFILE,client=await self.client(mock_mode=True),status=404)
        self.assertEqual(self.calls,[])

    async def test_funding_no_seller_credit_or_order(self):
        profile = await self.post("operator-profile",PROFILE)
        self.assertEqual((profile["merchant_id"],profile["balance_usd"],profile["can_submit"]),("test-merchant","6",False))
        terms = dict(self.terms, profile_observed_at=profile["observed_at"],
                     profile_revision=profile["profile_revision"])
        await self.post("funding-attest",self.terms,status=400)
        self.balance = "5"
        await self.post("funding-attest",terms,status=400)
        self.balance = "6"
        data = await self.post("funding-attest",terms)
        self.assertFalse(data["can_submit"])
        current=await self.post("operator-profile",PROFILE)
        self.assertEqual(current["funding_status"],"owner_attested")
        self.assertEqual(current["funding_policy"]["fx_rub_per_usd"],"100.0000000000")
        self.balance="5"
        mismatch=await self.post("operator-profile",PROFILE)
        self.assertEqual((mismatch["funding_status"],mismatch["funding_policy"]),("balance_unreconciled",None))
        self.balance="6"
        self.assertEqual(data["fx_rub_per_usd"],"100.0000000000")
        self.assertEqual(await self.post("funding-attest",terms),data)
        await self.post("funding-attest",dict(terms,paid_rub_minor=True),status=400)
        await self.post("funding-attest",dict(terms,attestation=False),status=400)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM yupay_operator_funding_policies").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_entries").fetchone()[0],0)
        self.assertTrue(all(method == "GET" for method,_ in self.calls))
