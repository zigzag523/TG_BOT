"""Signed normal-mode reads. Ledger fixtures exist only in a temporary database."""
import sqlite3
import unittest
from dataclasses import replace

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from tests.base import A, B, OWNER
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data

PATH = "/api/procurement/balance"


class ProcurementBalance(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = {"telegram_bot_token": TOKEN, "mock_mode": False, "rate_limit_requests": 100}

    async def asyncSetUp(self):
        self.first = self.connect_test_account(A, "shop-a")
        self.other = self.connect_test_account(B, "shop-b")
        self.uid = self.scope(A).user_id
        self.http = await self.client(self.config)

    async def client(self, config):
        client = TestClient(TestServer(create_app(config, self.make(config))))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def read(self, actor=A, status=200, params=None, method="GET", client=None):
        headers = {"Authorization": "tma " + signed_init_data(actor)} if actor else {}
        response = await (client or self.http).request(method, PATH, headers=headers, params=params)
        self.assertEqual(response.status, status, await response.text())
        if status == 200:
            self.assertIn("no-store", response.headers["Cache-Control"])
            return await response.json()

    def configure(self):
        with self.db.tx() as c:
            c.execute("INSERT INTO procurement_accounts VALUES (?, 'RUB', 'test-confirmation')", (self.uid,))

    def entry(self, kind, amount, evidence, reservation=None, currency="RUB"):
        with self.db.tx() as c:
            c.execute("INSERT INTO procurement_entries(user_id,currency,kind,amount_minor,evidence_ref,reservation) "
                      "VALUES(?,?,?,?,?,?)", (self.uid, currency, kind, amount, evidence, reservation))

    async def test_empty_is_not_zero_and_read_does_not_initialize(self):
        with self.db.tx() as c:
            c.execute("DROP TABLE mock_procurement_journal")
        empty = dict(status="not_configured", currency=None, available_minor=None, reserved_minor=None,
                     spent_minor=None, history=[], has_more=False)
        self.assertEqual(await self.read(), empty)
        self.configure()
        self.assertEqual(await self.read(), dict(empty, status="unfunded", currency="RUB"))
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_entries").fetchone()[0], 0)

    async def test_seller_not_store_and_private_history(self):
        self.configure()
        self.entry("credit", 1000, "private-ref")
        self.entry("hold", 300, "h1", "one")
        self.entry("capture", 300, "c1", "one")
        self.entry("hold", 400, "h2", "two")
        self.entry("release", 400, "r2", "two")
        self.entry("hold", 100, "h3", "three")
        data = await self.read(params={"connection_id": self.first})
        self.assertEqual((data["status"], data["available_minor"], data["reserved_minor"], data["spent_minor"]),
                         ("ready", 600, 100, 300))
        self.assertEqual([r["kind"] for r in data["history"]], ["hold", "release", "hold", "capture", "hold", "credit"])
        self.assertEqual(set(data["history"][0]), {"kind", "amount_minor", "recorded_at"})
        self.assertEqual((await self.read(B))["history"], [])
        await self.read(B, 403, {"connection_id": self.first})
        await self.read(A, 403, {"connection_id": self.other})
        second = self.connect_test_account(A, "shop-a2")
        self.assertTrue(self.scope(A).set_active_connection(second))
        self.assertEqual(await self.read(), data)
        await self.read(A, 403, {"connection_id": self.first})

    async def test_permissions_and_read_only(self):
        await self.read(None, 401)
        self.assertEqual((await self.read(OWNER))["status"], "not_configured")
        await self.read(OWNER, 403, {"connection_id": "None"})
        self.connect_test_account(OWNER, "own")
        self.assertEqual((await self.read(OWNER))["status"], "not_configured")
        await self.read(A, 400, {"user_id": self.uid})
        await self.read(A, 400, [("connection_id", self.first)] * 2)
        await self.read(A, 405, method="POST")
        await self.read(A, 404, client=await self.client(replace(self.config, mock_mode=True)))
        for actor, role in enumerate(("operator", "analyst"), 771000):
            self.scope(A).team_member_add(actor, role)
            self.accept_team_invite(actor)
            await self.read(actor, 403)
        self.configure()
        self.entry("credit", 12345, "fixture")
        self.scope(A).set_connection_status(self.first, "auth_failed")
        self.assertEqual((await self.read(A))["available_minor"], 12345)
        self.scope(A).disable_connection_and_take_credentials_ref(self.first)
        self.assertEqual((await self.read(A))["available_minor"], 12345)
        self.assertEqual((await self.read(B))["status"], "not_configured")
        self.users.set_blocked(OWNER, self.scope(B).user_id, True)
        await self.read(B, 403)

    async def test_unproven_partial_capture_is_not_a_valid_balance(self):
        self.configure()
        self.entry("credit",1000,"credit")
        self.entry("hold",700,"hold","one")
        self.entry("capture",500,"capture","one")
        self.assertEqual((await self.read())["status"],"unknown")

    async def test_mismatch_unknown_and_duplicate_or_wrong_currency_rejected(self):
        self.configure()
        self.entry("credit", 500, "receipt")
        with self.assertRaises(sqlite3.IntegrityError):
            self.entry("credit", 500, "receipt")
        with self.assertRaises(sqlite3.IntegrityError):
            self.entry("credit", 100, "other", currency="USD")
        self.entry("hold", 200, "hold", "a")
        self.entry("capture", 200, "capture", "b")
        data = await self.read()
        self.assertEqual(data["status"], "unknown")
        for key in ("currency", "history", "available_minor", "reserved_minor", "spent_minor"):
            self.assertIsNone(data[key])

    async def test_full_ledger_bounded_history_and_confirmed_zero(self):
        self.configure()
        for i in range(51):
            self.entry("credit", 1, str(i))
        self.entry("hold", 51, "reserve", "all")
        data = await self.read()
        self.assertEqual(data["available_minor"], 0)
        self.assertEqual(data["reserved_minor"], 51)
        self.assertTrue(data["has_more"])
        self.assertEqual(len(data["history"]), 50)
