"""Dormant G2Bulk connection scope and preview; only synthetic MockTransport."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import patch
import httpx
from cryptography.fernet import Fernet

from core.permissions import AccessDenied,PermissionService
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from modules.g2bulk_account import G2BulkAccount
from modules.plugin_manager import PluginError
from tests.base import A,B,Base

KEY="fixture-g2bulk-key-one"
NEW="fixture-g2bulk-key-two"
UID="USR2604117F2N9QK4WD8M"


class G2BulkAccountTests(Base):
    config_overrides=dict(mock_mode=False)

    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.name=f"g2bulk_account_{self.cid}"
        self.secrets=EncryptedFileSecretStore(Path(self.tmp.name)/"g2bulk-secrets",Fernet.generate_key().decode())
        self.calls=[]
        self.profile=dict(success=True,user_uid=UID,user_id=1,balance=10,email="private@example.invalid")
        self.product=dict(id=7,type="variable",value_currency="EUR",min_value=5,max_value=20,value_step=5,max_cards=1,stock=-1)
        self.quote=dict(type="variable",product_id=7,quantity=1,card_value=10,currency="USD",value_currency="EUR",price=8.5,unit_price=8.5)
        self.rotate_on=None
        self.service=G2BulkAccount(self.config,self.perms,self.secrets,client_factory=self.factory)

    def factory(self,**kw):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.respond),**kw)

    def rotate(self):
        ref=self.secrets.put(self.scope(A).user_id,NEW)
        row=self.scope(A).get_plugin_connection(self.name)
        self.scope(A).save_plugin_connection(self.name,ref,row["config_json"],expected_ref=row["secret_ref"])

    async def respond(self,request):
        self.assertEqual(request.method,"GET");self.assertEqual(request.url.host,"api.g2bulk.com")
        path=request.url.path;self.calls.append((path,request.headers.get("X-API-Key")))
        if self.rotate_on==path:
            await asyncio.sleep(0)
            self.rotate_on=None
            self.rotate()
        if path=="/v1/getMe":
            self.assertIn(request.headers.get("X-API-Key"),(KEY,NEW))
            return httpx.Response(200,json=self.profile)
        self.assertNotIn("X-API-Key",request.headers)
        if path=="/v1/products/7":return httpx.Response(200,json=dict(success=True,product=self.product))
        self.assertEqual(path,"/v1/products/7/quote")
        self.assertEqual(dict(request.url.params),dict(card_value="10",quantity="1"))
        return httpx.Response(200,json=dict(success=True,quote=self.quote))

    def connect(self,token=KEY,**kwargs):
        return asyncio.run(self.service.connect(kwargs.get("actor",A),kwargs.get("shop",str(self.cid)),token))

    def preview(self,**kwargs):
        args=dict(product_id=7,card_value="10",value_currency="EUR",quantity=1)|kwargs
        return asyncio.run(self.service.variable_preview(A,str(self.cid),**args))

    def test_connection_cas_and_public_quote_only(self):
        result=self.connect()
        self.assertTrue(result["connected"]);self.assertFalse(result["can_submit"])
        self.assertNotIn("private@example",str(result));self.assertNotIn(KEY,str(result))
        row=self.scope(A).get_plugin_connection(self.name)
        self.assertEqual(self.secrets.get(row["secret_ref"],self.scope(A).user_id),KEY)
        self.assertIsNone(self.scope(A).get_plugin_connection("g2bulk_public"))
        self.assertNotIn(KEY,row["config_json"])
        result=self.preview()
        self.assertEqual(result["total_usd"],"8.5")
        self.assertEqual(result["value_currency"],"EUR")
        self.assertFalse(result["can_submit"]);self.assertFalse(result["quote_reserved"])
        self.assertEqual(self.calls,[("/v1/getMe",KEY),("/v1/getMe",KEY),("/v1/products/7",None),("/v1/products/7/quote",None)])
        self.connect(NEW)
        self.assertNotEqual(self.scope(A).get_plugin_connection(self.name)["secret_ref"],row["secret_ref"])

    def test_wrong_scope_staff_mock_and_unconnected_zero_io(self):
        with self.assertRaises(AccessDenied):self.connect(actor=B)
        with self.assertRaises(AccessDenied):self.connect(shop=str(self.other))
        self.scope(A).team_member_add(771234,"operator");self.accept_team_invite(771234)
        with self.assertRaises(AccessDenied):self.connect(actor=771234)
        mock=replace(self.config,mock_mode=True)
        for cfg,perms in ((mock,PermissionService(self.repo,mock)),(self.config,PermissionService(self.repo,mock))):
            service=G2BulkAccount(cfg,perms,self.secrets,client_factory=self.factory)
            with patch.object(self.secrets,"get",side_effect=AssertionError("no key")),patch.object(self.secrets,"put",side_effect=AssertionError("no key")):
                with self.assertRaises(AccessDenied):asyncio.run(service.connect(A,str(self.cid),KEY))
                with self.assertRaises(AccessDenied):asyncio.run(service.profile(A,str(self.cid)))
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(self.calls,[])

    def test_account_substitution_and_failed_probe_preserve_key(self):
        self.connect()
        row=self.scope(A).get_plugin_connection(self.name)
        self.profile["user_uid"]="USR2604117F2N9QK4WD8N"
        with self.assertRaises(AccessDenied):self.connect(NEW)
        self.assertEqual(self.scope(A).get_plugin_connection(self.name),row)
        self.profile["success"]=False
        with self.assertRaises(PluginError):self.connect(NEW)
        self.assertEqual(self.scope(A).get_plugin_connection(self.name),row)

    def test_rotation_during_profile_or_product_stops_next_read(self):
        self.connect();self.calls.clear()
        self.rotate_on="/v1/getMe"
        with self.assertRaises(AccessDenied):self.preview()
        self.assertEqual(self.calls,[("/v1/getMe",KEY)])
        self.calls.clear();self.rotate_on="/v1/products/7"
        with self.assertRaises(AccessDenied):self.preview()
        self.assertEqual(self.calls,[("/v1/getMe",NEW),("/v1/products/7",None)])

    def test_rotation_during_connection_probe_prevents_stale_publish(self):
        self.connect()
        self.rotate_on="/v1/getMe"
        with self.assertRaises(AccessDenied):self.connect()
        row=self.scope(A).get_plugin_connection(self.name)
        self.assertEqual(self.secrets.get(row["secret_ref"],self.scope(A).user_id),NEW)

    def test_fixed_wrong_step_wrong_echo_and_balance(self):
        self.connect()
        self.product["type"]="fixed"
        with self.assertRaises(ValueError):self.preview()
        self.product["type"]="variable"
        with self.assertRaises(ValueError):self.preview(card_value="11")
        self.quote["value_currency"]="USD"
        with self.assertRaises(ValueError):self.preview()
        self.quote["value_currency"]="EUR"
        self.profile["balance"]=0
        self.assertFalse(self.preview()["supplier_balance_sufficient"])

    def test_rotation_during_client_admission_sends_zero_old_key_requests(self):
        self.connect();self.calls.clear()
        outer=self
        class DelayedClient(httpx.AsyncClient):
            async def __aenter__(self):
                result=await super().__aenter__()
                await asyncio.sleep(0)
                outer.rotate()
                return result
        self.service.client_factory=lambda **kw:DelayedClient(transport=httpx.MockTransport(self.respond),**kw)
        with self.assertRaises(AccessDenied):self.preview()
        self.assertEqual(self.calls,[])

    def test_permission_revoke_between_secret_storage_and_cas_preserves_previous(self):
        self.connect()
        row=self.scope(A).get_plugin_connection(self.name)
        original=self.secrets.put
        def revoke(owner,secret):
            ref=original(owner,secret)
            self.repo.set_subscription_features(self.scope(A).user_id,[])
            return ref
        with patch.object(self.secrets,"put",side_effect=revoke):
            with self.assertRaises(AccessDenied):self.connect(NEW)
        self.assertEqual(self.scope(A).get_plugin_connection(self.name),row)
        self.assertEqual(self.secrets.get(row["secret_ref"],self.scope(A).user_id),KEY)
