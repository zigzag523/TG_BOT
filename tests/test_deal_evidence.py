"""Read-only local deal evidence starter; never assert external delivery."""
import asyncio
from dataclasses import replace
from unittest.mock import patch
from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied
from database.models import Plan
from modules.deal_evidence import local_deal_evidence
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class TestDealEvidence(Base):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.START)
        self.give(B,Plan.START)
        self.one=self.connect_test_account(A,"one")
        self.two=self.connect_test_account(A,"two")
        self.foreign=self.connect_test_account(B,"foreign")
        for actor,cid,deal in ((A,self.one,"deal-one"),(A,self.two,"deal-two"),(B,self.foreign,"foreign-deal")):
            self.scope(actor).bind(cid).record_deal(deal,"SENT",item_name="secret-name",
                                                    buyer_id="private-buyer",price=47123)
        self.scope(A).set_active_connection(self.one)
        self.service=object.__new__(BotService)
        self.service.perms=self.perms
        self.service.repo=self.repo

    def read(self, actor=A, cid=None, deal="deal-one"):
        return asyncio.run(self.service.miniapp_deal_evidence(actor,self.one if cid is None else cid,deal))

    def test_copy_observations_without_buyer_or_amount_or_delivery_assertion(self):
        before=self.scope(A).get_settings()
        data=self.read()
        self.assertEqual(data["connection_id"],self.one)
        self.assertTrue(data["read_only"])
        self.assertEqual(data["observed_status"], "SENT")
        self.assertIn("ID сделки: deal-one",data["text"])
        self.assertIn("Сохранённый статус: SENT",data["text"])
        self.assertIn("не подтверждены этим снимком",data["text"])
        for secret in ("private-buyer","secret-name","47123","test-secret-ref"):
            self.assertNotIn(secret,data["text"])
        self.assertEqual(before,self.scope(A).get_settings())
        pure=local_deal_evidence("d",{"status":"private-buyer","created_at":"/private/path","updated_at":"not-date"},self.now)
        self.assertNotIn("private-buyer",pure)
        self.assertNotIn("/private/path",pure)
        self.assertIn("UNKNOWN",pure)

    def test_foreign_wrong_selected_and_analyst_denied(self):
        for actor,cid,deal in ((A,self.one,"deal-two"),(A,self.two,"deal-two"),(A,self.foreign,"foreign-deal"),(B,self.one,"deal-one")):
            with self.subTest(actor=actor,cid=cid),self.assertRaises(AccessDenied):
                self.read(actor,cid,deal)
        member=946123
        self.scope(A).team_member_add(member,"operator")
        self.accept_team_invite(member)
        with self.assertRaises(AccessDenied): self.read(member)
        with self.assertRaises(ValueError): self.read(deal="wrong&scope")
        with self.assertRaises(PermissionError): self.scope(A).bind(None).observed_deal_evidence("deal-one")

    def test_switch_during_read_denied(self):
        cls=type(self.scope(A))
        original=cls.observed_deal_evidence
        def switched(scope,deal_id):
            row=original(scope,deal_id)
            self.scope(A).set_active_connection(self.two)
            return row
        with patch.object(cls,"observed_deal_evidence",switched):
            with self.assertRaises(AccessDenied): self.read()

    def test_allowlisted_observed_status_and_exact_same_deal_in_two_stores(self):
        self.scope(A).bind(self.two).record_deal("deal-one", "PAID", item_name="other")
        self.assertEqual(self.read()["observed_status"], "SENT")
        with self.assertRaises(AccessDenied):
            self.read(cid=self.two)
        self.scope(A).set_active_connection(self.two)
        self.assertEqual(self.read(cid=self.two)["observed_status"], "PAID")
        self.scope(A).bind(self.two).record_deal("deal-one", "CONFIRMED")
        self.assertEqual(self.read(cid=self.two)["observed_status"], "CONFIRMED")
        with self.db.tx() as c:
            c.execute("UPDATE deals SET status='unknown-private' WHERE user_id=? AND connection_id=? "
                      "AND playerok_deal_id='deal-one'", (self.scope(A).user_id,self.two))
        self.assertEqual(self.read(cid=self.two)["observed_status"], "UNKNOWN")

    def test_unverified_ref_and_rotation_denied(self):
        cls=type(self.scope(A))
        original=cls.observed_deal_evidence
        def rotated(scope,deal_id):
            row=original(scope,deal_id)
            old=scope.get_connection(self.one).credentials_ref
            self.assertTrue(scope.replace_connection_credentials_ref(self.one,old,"new-synthetic-ref",verified_id="one"))
            return row
        with patch.object(cls,"observed_deal_evidence",rotated):
            with self.assertRaises(AccessDenied): self.read()
        self.scope(A).set_connection_status(self.one,"active",clear_credentials_ref=True)
        with self.assertRaises(AccessDenied): self.read()

    def test_authenticated_route_only(self):
        async def run():
            config=replace(self.config,telegram_bot_token=TOKEN,mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config,self.service))) as client:
                path=f"/api/seller-tools/deal-evidence?connection_id={self.one}&deal_id=deal-one"
                headers={"Authorization":"tma "+signed_init_data(A)}
                result=await client.get(path,headers=headers)
                self.assertEqual(result.status,200)
                self.assertEqual((await result.json())["deal_id"],"deal-one")
                self.assertEqual((await client.get(path+"&deal_id=deal-two",headers=headers)).status,400)
                self.assertEqual((await client.get(path,headers={"Authorization":"tma "+signed_init_data(B)})).status,403)
                self.assertGreaterEqual((await client.get(path)).status,400)
        asyncio.run(run())
