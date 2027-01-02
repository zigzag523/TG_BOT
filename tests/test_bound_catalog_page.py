"""Offline exact-store read-only catalog page (#29 partial)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from bot.miniapp.server import create_app
from bot.service import BotService
from core.connections import ConnectionManager, ConnectionNotFound
from core.permissions import AccessDenied, Feature
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from playerok.client import PlayerokClient
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class FakeCatalog:
    def __init__(self, account_id):
        self.account_id = account_id
        self.verified = None
        self.reads = []
        self.whoami_count = 0
        self.closed = False
        self.entered = asyncio.Event()
        self.release = None

    async def whoami(self):
        self.whoami_count += 1
        self.verified = self.account_id
        return self.verified

    def verified_account_id(self):
        return None if self.closed else self.verified

    async def list_my_items(self, status, cursor, first):
        self.reads.append((status, cursor, first))
        self.entered.set()
        if self.release:
            await self.release.wait()
        return {"items": [{"id": "same-id", "name": self.account_id, "status": status or "APPROVED",
                           "description": "private", "price": 55, "owner_id": self.account_id}],
                "has_next": True, "end_cursor": "private-cursor", "total": 99}

    async def close(self):
        self.closed = True


class FakeFactory:
    def __init__(self):
        self.clients = []

    async def create(self, creds):
        client = FakeCatalog(creds.split(":")[0])
        self.clients.append(client)
        return client


class TestBoundCatalog(Base, IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.START)
        self.factory = FakeFactory()
        self.secret_store = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key().decode())
        self.manager = ConnectionManager(self.repo, self.secret_store, self.factory, self.config)
        self.svc = object.__new__(BotService)
        self.svc.perms = self.perms
        self.svc.connections = self.manager

    async def asyncSetUp(self):
        ctx_a = self.perms.authorize(A, Feature.ITEMS_LIST)
        ctx_b = self.perms.authorize(B, Feature.ITEMS_LIST)
        self.a1 = await self.manager.verify_and_save(ctx_a, "shop-a1:old", None)
        self.a2 = await self.manager.add_connection_async(ctx_a, "shop-a2:old")
        await self.manager.connect(ctx_a, self.a2)
        self.b1 = await self.manager.verify_and_save(ctx_b, "shop-b1:old", None)
        self.client1, self.client2, self.client_b = self.factory.clients
        self.addAsyncCleanup(self.manager.shutdown)
        self.scope(A).bind(self.a1).item_organization_save("same-id", "one", "", [], "private note", True)

    async def read(self, cid=None, actor=A, **kw):
        return await self.svc.miniapp_bound_catalog_page(actor, self.a1 if cid is None else cid, **kw)

    async def test_exact_store_and_favorite_scope_even_if_active_switches(self):
        self.scope(A).set_active_connection(self.a2)
        self.client1.release = asyncio.Event()
        read = asyncio.create_task(self.read(status="EXPIRED", favorites_only=True))
        async with asyncio.timeout(2):
            await self.client1.entered.wait()
            self.scope(A).set_active_connection(self.a1)
            self.scope(A).set_active_connection(self.a2)
            self.client1.release.set()
            result = await read
        self.assertEqual(result, {"version": 1, "connection_id": self.a1, "status": "EXPIRED",
            "favorites_only": True, "items": [{"name": "shop-a1", "status": "EXPIRED", "favorite": True}],
            "page": 1, "page_size": 24, "loaded_count": 1, "has_next": True,
            "coverage": "first_page_only", "read_only": True})
        self.assertEqual(self.scope(A).connection_id, self.a2)
        self.assertEqual(self.client1.reads, [("EXPIRED", None, 24)])
        self.assertEqual((await self.read(self.a2, favorites_only=True))["items"], [])
        self.assertEqual((await self.read(self.b1, actor=B))["items"][0]["name"], "shop-b1")
        self.assertEqual([client.whoami_count for client in self.factory.clients], [1, 1, 1])
        self.assertEqual(len(self.factory.clients), 3)

    async def test_denied_cold_foreign_inactive_and_unverified(self):
        for cid in (0, -1, True, "1", 2**63):
            with self.subTest(cid=cid), self.assertRaises(ValueError):
                await self.read(cid)
        with self.assertRaises(AccessDenied):
            await self.read(self.b1)
        with self.assertRaises(AccessDenied):
            await self.read(self.a1, actor=B)
        for state in ("pending", "auth_failed", "error", "disabled"):
            self.scope(A).set_connection_status(self.a1, state)
            with self.assertRaises(AccessDenied):
                await self.read()
        self.scope(A).set_connection_status(self.a1, "active")
        self.client1.verified = "another-account"
        with self.assertRaises(ConnectionNotFound):
            await self.read()
        self.client1.verified = "shop-a1"
        await self.manager._drop(self.a1)
        with self.assertRaises(ConnectionNotFound):
            await self.read()
        self.assertEqual(len(self.factory.clients), 3)
        self.assertEqual(self.client1.reads + self.client2.reads + self.client_b.reads, [])

    async def test_cached_credential_ref_mismatch_denied_before_upstream(self):
        with self.db.tx() as c:
            c.execute("UPDATE playerok_connections SET encrypted_credentials_reference='changed' WHERE id=?",
                      (self.a1,))
        with self.assertRaises(ConnectionNotFound):
            await self.read()
        self.assertEqual(self.client1.reads, [])

    async def test_rotation_and_revocation_during_read_drop_result(self):
        self.client1.release = asyncio.Event()
        read = asyncio.create_task(self.read())
        async with asyncio.timeout(2):
            await self.client1.entered.wait()
            ctx = self.perms.authorize(A, Feature.ITEMS_LIST)
            await self.manager.verify_and_save(ctx, "shop-a1:new", self.a1)
            self.client1.release.set()
            with self.assertRaises((AccessDenied, ConnectionNotFound)):
                await read
        current = self.factory.clients[-1]
        self.assertIsNot(current, self.client1)
        self.assertTrue(self.client1.closed)
        self.assertEqual((await self.read())["items"][0]["name"], "shop-a1")
        self.assertEqual(current.whoami_count, 1)
        current.entered.clear()
        current.release = asyncio.Event()
        read = asyncio.create_task(self.read())
        async with asyncio.timeout(2):
            await current.entered.wait()
            self.now += timedelta(days=40)
            current.release.set()
            with self.assertRaises(AccessDenied):
                await read

    async def test_disconnect_during_read_and_mismatched_client_fail_closed(self):
        self.manager._clients[self.a1] = (self.perms.authorize(A, Feature.ITEMS_LIST).user_id, self.client2)
        with self.assertRaises(ConnectionNotFound):
            await self.read()
        self.assertEqual(self.client2.reads, [])
        self.manager._clients[self.a1] = (self.perms.authorize(A, Feature.ITEMS_LIST).user_id, self.client1)
        self.client1.release = asyncio.Event()
        read = asyncio.create_task(self.read())
        async with asyncio.timeout(2):
            await self.client1.entered.wait()
            await self.manager.disconnect(self.perms.authorize(A, Feature.ITEMS_LIST), self.a1)
            self.client1.release.set()
            with self.assertRaises(AccessDenied):
                await read
        self.assertNotIn(self.a1, self.manager._verified_clients)

    async def test_team_denied_and_adapter_without_cached_identity(self):
        actor = 909090
        self.scope(A).team_member_add(actor, "analyst")
        self.accept_team_invite(actor)
        with self.assertRaises(AccessDenied):
            await self.read(actor=actor)
        self.client1.verified_account_id = None
        with self.assertRaises(ConnectionNotFound):
            await self.read()
        self.assertEqual(self.client1.reads, [])

    async def test_signed_http_no_action_ids_and_strict_query(self):
        cfg = replace(self.config, telegram_bot_token=TOKEN)
        async with TestClient(TestServer(create_app(cfg, self.svc))) as client:
            headers = {"Authorization": "tma " + signed_init_data(A)}
            path = f"/api/items/bound-page?connection_id={self.a1}"
            r = await client.get(path, headers=headers)
            self.assertEqual(r.status, 200)
            self.assertIn("no-store", r.headers["Cache-Control"])
            self.assertEqual(set((await r.json())["items"][0]), {"name", "status", "favorite"})
            self.assertEqual((await client.get(path)).status, 401)
            for query in ("&connection_id=2", "&page=2", "&cursor=abc", "&user_id=2",
                          "&favorites_only=1", "&status=unknown"):
                self.assertEqual((await client.get(path + query, headers=headers)).status, 400)
            self.assertEqual((await client.get(path, headers={
                "Authorization": "tma " + signed_init_data(B)})).status, 403)
            self.assertEqual(len(self.client1.reads), 1)

    async def test_real_adapter_accessor_is_cache_only(self):
        adapter = object.__new__(PlayerokClient)
        self.assertIsNone(adapter.verified_account_id())
        adapter._me_id = "known"
        self.assertEqual(adapter.verified_account_id(), "known")
