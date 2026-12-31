"""Offline scoped cost export and preview, no apply or external API."""
import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied
from database.models import Plan
from modules.cost_package import build_cost_package, parse_cost_package, preview_cost_package
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data

def item(n):
    return f"00000000-0000-0000-0000-{n:012d}"


class TestCostPackage(Base):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.PRO)
        self.give(B,Plan.PRO)
        self.a1=self.connect_test_account(A,"a-one")
        self.a2=self.connect_test_account(A,"a-two")
        self.b1=self.connect_test_account(B,"b-one")
        self.scope(A).set_active_connection(self.a1)
        self.s1=self.scope(A).bind(self.a1)
        self.s2=self.scope(A).bind(self.a2)
        self.sb=self.scope(B).bind(self.b1)
        self.svc=object.__new__(BotService)
        self.svc.repo=self.repo;self.svc.perms=self.perms;self.svc.config=self.config
        self.s1.set_catalog_item_cost_default(item(1),12.2,12.2,"RUB")
        self.s1.set_catalog_item_cost_default(item(2),20.1,0.2,"USDT",100.5)
        self.s1.set_catalog_item_cost_default(item(3),1.005,1.005,"RUB")
        self.s1.set_catalog_item_cost_default("arbitrary-private-label",1,1,"RUB")
        self.s1.set_catalog_item_cost_default(item(4),0,0,"RUB")
        self.s2.set_catalog_item_cost_default(item(1),999,999,"RUB")
        self.sb.set_catalog_item_cost_default(item(1),888,888,"RUB")
        self.now+=timedelta(seconds=1)
        self.s1.items_cache_upsert([{"id":item(n),"name":"private name","status":"APPROVED"} for n in (1,2,4,5)])

    def read(self,actor=A,cid=None,text=None):
        return asyncio.run(self.svc.miniapp_cost_package(actor,self.a1 if cid is None else cid,text))

    def package(self,items):
        return {"schema":"playerok-assistant-cost-defaults","version":1,"currency":"RUB",
                "captured_at":self.repo.now_iso(),"items":items}

    def test_bounded_allowlisted_export_and_scope(self):
        result=self.read()
        self.assertEqual(result["exported"],2)
        self.assertEqual(result["omitted"],3)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["package"]["items"],[{"item_id":item(1),"cost_rub":"12.20"},
                                                     {"item_id":item(4),"cost_rub":"0.00"}])
        for secret in ("arbitrary-private-label","private name","a-one","test-secret-ref","999","888","USDT"):
            self.assertNotIn(secret,repr(result))
        for actor,cid in ((A,self.a2),(A,self.b1),(B,self.a1)):
            with self.assertRaises(AccessDenied):self.read(actor,cid)
        self.scope(A).set_active_connection(self.a2)
        self.assertEqual(self.read(A,self.a2)["package"]["items"][0]["cost_rub"],"999.00")

    def test_dry_run_exact_cached_only_and_no_write(self):
        source=self.package([{"item_id":item(n),"cost_rub":v} for n,v in
                             ((1,"13.00"),(2,"1.00"),(4,"0.00"),(5,"5.00"),(6,"10.00"))])
        with self.db.tx(write=False) as c:
            before=c.execute("SELECT COUNT(*) FROM item_cost_versions").fetchone()[0]
        result=self.read(text=json.dumps(source))
        self.assertTrue(result["read_only"])
        self.assertEqual([row["status"] for row in result["items"]],
                         ["different","unknown_cost","same","no_local_default","not_in_cache"])
        self.assertEqual(result["items"][0]["current_cost_rub"],"12.20")
        self.assertIsNone(result["items"][1]["current_cost_rub"])
        self.assertEqual(self.s1.catalog_item_cost(item(1))["cost_price_rub"],12.2)
        self.assertIsNone(self.s1.catalog_item_cost(item(5)))
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM item_cost_versions").fetchone()[0],before)

    def test_bad_packages_rejected_and_export_truncated(self):
        valid={"item_id":item(1),"cost_rub":"0.00"}
        for package in (
          self.package([valid,valid]),self.package([{"item_id":"secret-string","cost_rub":"1.00"}]),
          self.package([{"item_id":item(1),"cost_rub":"1.001"}]),
          self.package([{"item_id":item(1),"cost_rub":"=1+1"}]),
          self.package([{"item_id":item(1),"cost_rub":"01.00"}]),
          self.package([{"item_id":item(1),"cost_rub":"1000000000000.00"}]),
          self.package([{"item_id":item(1),"cost_rub":"1.00","token":"bad"}]),
          {**self.package([valid]),"version":True},
          self.package([{"item_id":item(i),"cost_rub":"1.00"} for i in range(201)])):
            with self.assertRaises(ValueError):parse_cost_package(json.dumps(package))
        with self.assertRaises(ValueError):parse_cost_package('{"version":1,"version":1}')
        with self.assertRaises(ValueError):parse_cost_package("x"*32769)
        rows=[{"item_id":item(i),"cost_price_rub":1.0,"source_amount":1.0,"source_currency":"RUB","fx_rate":None,"provenance_verified":1} for i in range(201)]
        result=build_cost_package(rows,self.repo.now_iso())
        self.assertTrue(result["truncated"]);self.assertEqual(result["exported"],200)
        self.assertEqual(len(parse_cost_package(json.dumps(result["package"]))),200)

    def test_prior_account_defaults_and_legacy_without_version_are_not_exported(self):
        self.assertEqual(self.read()["exported"],2)
        with self.db.tx() as c:
            c.execute("DELETE FROM item_cost_versions WHERE user_id=? AND connection_id=? AND item_id=?",
                      (self.s1.user_id,self.a1,item(4)))
        result=self.read()
        self.assertEqual(result["package"]["items"],[{"item_id":item(1),"cost_rub":"12.20"}])
        self.assertEqual(result["omitted"],4)
        self.now+=timedelta(seconds=1)
        self.s1.set_connection_status(self.a1,"active","different-account")
        result=self.read();self.assertEqual(result["exported"],0);self.assertEqual(result["omitted"],5)
        proposed=json.dumps(self.package([{"item_id":item(1),"cost_rub":"13.00"}]))
        dry=self.read(text=proposed)["items"][0]
        self.assertEqual(dry["status"],"not_in_cache");self.assertIsNone(dry["current_cost_rub"])
        # Same-second sync still cannot establish account provenance.
        self.s1.items_cache_upsert([{"id":item(1),"name":"new","status":"APPROVED"}])
        self.assertEqual(self.read(text=proposed)["items"][0]["status"],"not_in_cache")
        self.now+=timedelta(seconds=1)
        self.s1.items_cache_upsert([{"id":item(1),"name":"new","status":"APPROVED"}])
        dry=self.read(text=proposed)["items"][0]
        self.assertEqual(dry["status"],"unknown_cost");self.assertIsNone(dry["current_cost_rub"])
        self.s1.set_catalog_item_cost_default(item(1),13,13,"RUB")
        self.assertEqual(self.read()["package"]["items"],[{"item_id":item(1),"cost_rub":"13.00"}])
        self.assertEqual(self.read(text=proposed)["items"][0]["status"],"same")
        # An older version for the current account cannot override a later
        # version for another account (or a cleared version).
        with self.db.tx() as c:
            c.execute("INSERT INTO item_cost_versions(user_id,connection_id,account_id,item_id,effective_at,cost_price_rub,is_general) VALUES(?,?,?,?,?,?,0)",
                      (self.s1.user_id,self.a1,"different-prior",item(1),self.repo.now_iso(),13))
        self.assertEqual(self.read()["exported"],0)
        self.assertEqual(self.read(text=proposed)["items"][0]["status"],"unknown_cost")
        self.s1.set_catalog_item_cost_default(item(1),13,13,"RUB")
        with self.db.tx() as c:
            c.execute("UPDATE playerok_item_cost_defaults SET cost_price_rub=14,source_amount=14 WHERE user_id=? AND connection_id=? AND item_id=?",
                      (self.s1.user_id,self.a1,item(1)))
        self.assertEqual(self.read()["exported"],0)
        self.s1.set_catalog_item_cost_default(item(1),13,13,"RUB")
        with self.db.tx() as c:
            c.execute("INSERT INTO item_cost_versions(user_id,connection_id,account_id,item_id,effective_at,cost_price_rub,is_general) VALUES(?,?,?,?,?,NULL,0)",
                      (self.s1.user_id,self.a1,"different-account",item(1),self.repo.now_iso()))
        self.assertEqual(self.read()["exported"],0)

    def test_stale_or_ambiguous_selection_and_malformed_identity_denied(self):
        for selected in (None,99999,True):
            self.scope(A).update_settings({"active_connection_id":selected})
            with self.assertRaises(AccessDenied):self.read()
        self.scope(A).set_active_connection(self.a1)
        self.assertEqual(self.read()["exported"],2)
        row=self.s1.get_connection(self.a1)
        for account,ref in ((" a-one ",row.credentials_ref),("a-one"," ")):
            with self.db.tx() as c:
                c.execute("UPDATE playerok_connections SET playerok_account_id=?,encrypted_credentials_reference=? WHERE id=?",
                          (account,ref,self.a1))
            with self.assertRaises(AccessDenied):self.read()

    def test_no_team_expired_or_identity_change(self):
        actor=977012
        self.scope(A).team_member_add(actor,"operator")
        self.accept_team_invite(actor)
        with self.assertRaises(AccessDenied):self.read(actor)
        cls=type(self.s1);original=cls.cost_package_rows
        def rotate(scope,*args,**kw):
            result=original(scope,*args,**kw)
            row=scope.get_connection(self.a1)
            scope.replace_connection_credentials_ref(self.a1,row.credentials_ref,"new-ref",verified_id=row.playerok_account_id)
            return result
        with patch.object(cls,"cost_package_rows",rotate), self.assertRaises(AccessDenied):self.read()
        self.now+=timedelta(days=31)
        with self.assertRaises(AccessDenied):self.read()

    def test_signed_route_scope_origin_and_no_store(self):
        async def run():
            config=replace(self.config,telegram_bot_token=TOKEN,mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config,self.svc))) as client:
                path=f"/api/items/cost-package?connection_id={self.a1}"
                headers={"Authorization":"tma "+signed_init_data(A),"Origin":str(client.make_url("/").origin())}
                response=await client.get(path,headers=headers)
                self.assertEqual(response.status,200)
                self.assertIn("no-store",response.headers["Cache-Control"])
                body={"package_text":json.dumps((await response.json())["package"])}
                self.assertEqual((await client.post(path,headers={**headers,"Origin":"https://foreign.invalid"},json=body)).status,403)
                ok=await client.post(path,headers=headers,json=body);self.assertEqual(ok.status,200)
                self.assertTrue((await ok.json())["read_only"])
                self.assertEqual((await client.get(path,headers={"Authorization":"tma "+signed_init_data(B)})).status,403)
                self.assertEqual((await client.get(path+"&connection_id=1",headers=headers)).status,400)
                self.assertGreaterEqual((await client.get(path)).status,400)
        asyncio.run(run())
