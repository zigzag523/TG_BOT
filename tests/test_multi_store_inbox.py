"""Offline one-transport-page and exact selected-store inbox tests."""
import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet
from bot.miniapp.server import create_app
from bot.service import BotService
from core.connections import ClientRateLimited, ConnectionManager
from core.permissions import AccessDenied, Feature
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from playerok.client import PlayerokClientFactory
from tests.base import A,B,Base
from tests.test_connect_flow import KEY
from tests.test_miniapp_server import TOKEN,signed_init_data


def uuid(n):return f"00000000-0000-0000-0000-{n:012d}"


class TestSdkObservation(IsolatedAsyncioTestCase):
    async def test_single_raw_page_no_text_or_more_calls_even_short(self):
        client=await PlayerokClientFactory().create(KEY)
        self.addAsyncCleanup(client.close)
        client._me_id="seller"
        calls=[]
        def node(n,**kw):return {"id":uuid(n),"participants":[{"id":"seller"},{"id":"buyer-private"}],**kw}
        rows=[node(1,unreadMessagesCounter=0,lastMessage={"createdAt":"2026-12-30T18:00:00+06:00","text":"secret"},
                   deals=[{"id":uuid(91),"status":"PAID","direction":"OUT"},{"id":uuid(92),"status":"SENT","direction":"IN"}]),
              node(2,lastMessage={"createdAt":"2026-12-30T12:00:00"}),
              node(3,participants=[{"id":"other-seller"}],unreadMessagesCounter=3),
              node(4,unreadMessagesCounter=1),node(4,unreadMessagesCounter=2),
              node(5,unreadMessagesCounter=True,lastMessage={"createdAt":"bad"})]
        async def send(request,**kw):
            payload=json.loads(request.content);calls.append(payload)
            return httpx.Response(200,request=request,json={"data":{"chats":{"edges":[{"node":r} for r in rows],
                  "pageInfo":{"hasNextPage":True}}}})
        with patch.object(client._account.http.client,"send",send):
            result=await client.list_chat_observation_page()
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0]["operationName"],"Chats")
        self.assertEqual(calls[0]["variables"]["pagination"],{"first":20})
        self.assertNotIn("text",calls[0]["query"])
        self.assertNotIn("username",calls[0]["query"])
        self.assertNotIn("deals",calls[0]["query"],"unbounded nested deal list must not be fetched")
        self.assertEqual(result["loaded_count"],6)
        self.assertEqual(result["excluded_count"],3)
        self.assertTrue(result["has_next"])
        self.assertEqual(result["items"],[{"id":uuid(1),"unread":0,"last_message_at":"2026-12-30T12:00:00Z"},
                   {"id":uuid(2),"unread":None,"last_message_at":None},
                   {"id":uuid(5),"unread":None,"last_message_at":None}])
        for private in ("buyer-private","secret",uuid(91),uuid(92),"seller"):
            self.assertNotIn(private,repr(result))

    async def test_unknown_cached_identity_and_429_no_retry(self):
        client=await PlayerokClientFactory().create(KEY);self.addAsyncCleanup(client.close)
        calls=[]
        async def send(request,**kw):
            calls.append(1)
            return httpx.Response(429,request=request,json={"error":"rate"})
        from core.connections import ClientAuthError
        with patch.object(client._account.http.client,"send",send):
            with self.assertRaises(ClientAuthError):await client.list_chat_observation_page()
            self.assertEqual(calls,[])
            client._me_id="seller"
            with self.assertRaises(ClientRateLimited):await client.list_chat_observation_page()
            self.assertEqual(calls,[1])


class FakeInbox:
    def __init__(self,account):
        self.account=account;self.verified=None;self.closed=False;self.calls=[]
        self.error=None;self.entered=asyncio.Event();self.release=None
    async def whoami(self):self.verified=self.account;return self.account
    def verified_account_id(self):return None if self.closed else self.verified
    async def list_chat_observation_page(self,first=20):
        self.calls.append(first);self.entered.set()
        if self.release:await self.release.wait()
        if self.error:raise self.error
        return {"items":[{"id":uuid(1),"unread":3 if self.account=="a1" else None,
                         "last_message_at":"2026-12-01T11:00:00Z","observed_deal_statuses":["PAID"],
                         "unexpected":"secret mocked"}],"loaded_count":1,"excluded_count":0,
                "has_next":True,"coverage":"first_page_only"}
    async def close(self):self.closed=True


class Factory:
    def __init__(self):self.clients=[]
    async def create(self,creds):
        client=FakeInbox(creds.split(":")[0]);self.clients.append(client);return client


class TestMultiStoreInbox(Base,IsolatedAsyncioTestCase):
    def setUp(self):
        Base.setUp(self);self.give(A,Plan.ULTRA);self.give(B,Plan.PRO)
        self.factory=Factory()
        self.manager=ConnectionManager(self.repo,EncryptedFileSecretStore(Path(self.tmp.name)/"secrets",Fernet.generate_key().decode()),self.factory,self.config)
        self.svc=object.__new__(BotService);self.svc.repo=self.repo;self.svc.perms=self.perms;self.svc.config=self.config;self.svc.connections=self.manager

    async def asyncSetUp(self):
        ca=self.perms.authorize(A,Feature.NEW_MESSAGES);cb=self.perms.authorize(B,Feature.NEW_MESSAGES)
        self.a1=await self.manager.verify_and_save(ca,"a1:dummy",None)
        self.a2=await self.manager.add_connection_async(ca,"a2:dummy");await self.manager.connect(ca,self.a2)
        self.b1=await self.manager.verify_and_save(cb,"b1:dummy",None)
        self.c1,self.c2,self.cb=self.factory.clients
        self.addAsyncCleanup(self.manager.shutdown)

    async def read(self, ids=None, actor=A):
        return await self.svc.miniapp_multi_store_inbox(actor,[self.a1,self.a2] if ids is None else ids)

    async def test_explicit_stores_same_chat_id_separated_no_active_switch(self):
        self.scope(A).set_active_connection(self.a2)
        result=await self.read()
        self.assertEqual(result["selected_connection_ids"],[self.a1,self.a2])
        self.assertEqual([row["status"] for row in result["stores"]],["observed","observed"])
        self.assertEqual([row["items"][0]["id"] for row in result["stores"]],[uuid(1),uuid(1)])
        self.assertEqual([row["items"][0]["unread"] for row in result["stores"]],[3,None])
        self.assertEqual(self.scope(A).connection_id,self.a2)
        self.assertNotIn("secret mocked",repr(result))
        self.assertNotIn("observed_deal_statuses",repr(result))
        self.assertEqual([self.c1.calls,self.c2.calls,self.cb.calls],[[20],[20],[]])

    async def test_foreign_duplicate_bad_selector_and_staff_no_reads(self):
        for ids in ([self.a1,self.b1],[self.a1,self.a1],[self.a1],[self.a1,True]):
            with self.assertRaises((AccessDenied,ValueError)):await self.read(ids)
        actor=977224;self.scope(A).team_member_add(actor,"operator");self.accept_team_invite(actor)
        with self.assertRaises(AccessDenied):await self.read(actor=actor)
        self.assertEqual([self.c1.calls,self.c2.calls,self.cb.calls],[[],[],[]])

    async def test_partial_upstream_error_and_cold_no_recovery(self):
        self.c2.error=TimeoutError()
        result=await self.read()
        self.assertEqual([r["status"] for r in result["stores"]],["observed","timeout"])
        self.assertIsNone(result["stores"][1]["loaded_count"])
        await self.manager._drop(self.a2)
        result=await self.read()
        self.assertEqual([r["status"] for r in result["stores"]],["observed","unavailable"])
        self.assertEqual(len(self.factory.clients),3)
        self.assertEqual(self.c2.calls,[20])

    async def test_rekey_during_read_denies_all_projection(self):
        self.c1.release=asyncio.Event()
        pending=asyncio.create_task(self.read())
        async with asyncio.timeout(3):
            await self.c1.entered.wait()
            scoped=self.scope(A).bind(self.a1);row=scoped.get_connection(self.a1)
            scoped.replace_connection_credentials_ref(self.a1,row.credentials_ref,"changed-ref",verified_id=row.playerok_account_id)
            self.c1.release.set()
            with self.assertRaises(AccessDenied):await pending

    async def test_connection_generation_change_same_account_ref_denies_result(self):
        self.c1.release=asyncio.Event()
        pending=asyncio.create_task(self.read())
        async with asyncio.timeout(3):
            await self.c1.entered.wait()
            self.now+=timedelta(seconds=2)
            scoped=self.scope(A).bind(self.a1)
            self.assertTrue(scoped.set_connection_status(self.a1,"active","a1"))
            self.c1.release.set()
            with self.assertRaises(AccessDenied):await pending

    async def test_revoked_entitlement_during_read_denies_result(self):
        self.c1.release=asyncio.Event();pending=asyncio.create_task(self.read())
        async with asyncio.timeout(3):
            await self.c1.entered.wait();self.now+=timedelta(days=31);self.c1.release.set()
            with self.assertRaises(AccessDenied):await pending

    async def test_signed_route_and_no_store(self):
        cfg=replace(self.config,telegram_bot_token=TOKEN,mini_app_auth_max_age_seconds=3600)
        async with TestClient(TestServer(create_app(cfg,self.svc))) as client:
            path=f"/api/chats/store-preview?connection_id={self.a1}&connection_id={self.a2}"
            headers={"Authorization":"tma "+signed_init_data(A)}
            result=await client.get(path,headers=headers)
            self.assertEqual(result.status,200);self.assertIn("no-store",result.headers["Cache-Control"])
            self.assertTrue((await result.json())["read_only"])
            self.assertEqual((await client.get(path,headers={"Authorization":"tma "+signed_init_data(B)})).status,403)
            self.assertEqual((await client.get(path+"&connection_id=1&connection_id=2",headers=headers)).status,400)
            self.assertGreaterEqual((await client.get(path)).status,400)
