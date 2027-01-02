"""Signed admin requests against a fresh temporary SQLite database per test."""
import asyncio
import json
from dataclasses import replace
import sqlite3
import unittest

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from config import Config
from database.models import Plan
from modules.plugin_manager import PluginManager
from tests.base import A, B, OWNER
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


PATH = "/api/admin/procurement/credit"
DATA = dict(seller_telegram_id=A, amount_minor=12345, currency="RUB", payment_id="BANK-0001",
            attestation="external_payment_received_and_checked")


class ManualCredit(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = dict(telegram_bot_token=TOKEN, manual_procurement_credit=True, rate_limit_requests=100)

    async def client(self, *, gtd=False, **changes):
        config = replace(self.config, **changes)
        service = self.make(config)
        if gtd:
            service.plugin_manager = PluginManager(self.repo, self.secrets)
        http = TestClient(TestServer(create_app(config, service)))
        await http.start_server()
        self.addAsyncCleanup(http.close)
        return http

    async def asyncSetUp(self):
        self.cid = self.connect_test_account(A, "a")
        self.connect_test_account(B, "b")
        self.http = await self.client()

    async def post(self, data=DATA, actor=OWNER, status=200, client=None, origin=None, path=PATH):
        http = client or self.http
        headers = {"Origin": origin or str(http.make_url("/").origin()), "Content-Type": "application/json"}
        if actor:
            headers["Authorization"] = "tma " + signed_init_data(actor)
        kwargs = {"data": data} if isinstance(data, str) else {"json": data}
        result = await http.post(path, headers=headers, **kwargs)
        self.assertEqual(result.status, status, await result.text())
        self.assertIn("no-store", result.headers["Cache-Control"])
        return await result.json()

    async def test_signed_bootstrap_capabilities(self):
        async def check(client, actor, credit, probe, gtd=False):
            response = await client.get(
                f"/api/bootstrap?telegram_id={OWNER}",
                headers={"Authorization": "tma " + signed_init_data(actor)},
            )
            self.assertEqual(response.status, 200, await response.text())
            user = (await response.json())["user"]
            self.assertIs(user["can_manual_procurement_credit"], credit)
            self.assertIs(user["can_check_yupay_roblox_catalog"], probe)
            self.assertIs(user["can_read_gtd_giftcards"], gtd)
            self.assertIs(user["can_read_bulkepin_giftcards"], gtd)
            self.assertIs(user["can_read_resellcodes_giftcards"], gtd)
            self.assertIs(user["can_read_topix_games"], gtd)
            self.assertIs(user["can_read_foxreload_products"], gtd)
            self.assertIs(user["can_read_g2bulk_account"], gtd)
            self.assertEqual(set(user), {
                "first_name", "last_name", "username", "language_code",
                "can_manual_procurement_credit", "can_check_yupay_roblox_catalog", "can_check_procurement_payment", "can_read_procurement_orders", "can_request_procurement_mapping", "can_read_gtd_giftcards", "can_read_bulkepin_giftcards", "can_read_resellcodes_giftcards", "can_read_topix_games", "can_read_foxreload_products", "can_read_g2bulk_account",
            })

        default = Config.from_env(dict(OWNER_TELEGRAM_ID=str(OWNER), LICENSE_PEPPER="x"*32))
        await check(await self.client(manual_procurement_credit=default.manual_procurement_credit), OWNER, False, True)
        await check(await self.client(mock_mode=True), OWNER, False, False)
        await check(self.http, OWNER, True, True)
        await check(self.http, A, False, False)
        self.give(A, Plan.ULTRA)
        await check(await self.client(gtd=True, mock_mode=False), A, False, False, True)
        await check(await self.client(gtd=True, mock_mode=True), A, False, False, False)
        for member, role in enumerate(("operator", "analyst"), 771000):
            self.scope(A).team_member_add(member, role)
            self.accept_team_invite(member)
            await check(self.http, member, False, False)
        with self.db.tx() as c:
            c.execute("UPDATE users SET status='blocked' WHERE telegram_id=?", (OWNER,))
        denied = await self.http.get("/api/bootstrap", headers={"Authorization": "tma " + signed_init_data(OWNER)})
        self.assertEqual(denied.status, 403)
        self.assertNotIn("user", await denied.json())

    async def test_opt_in_only(self):
        env = dict(OWNER_TELEGRAM_ID="1", LICENSE_PEPPER="x"*32)
        self.assertFalse(Config.from_env(env).manual_procurement_credit)
        self.assertTrue(Config.from_env(dict(env, PA_MANUAL_PROCUREMENT_CREDIT="true")).manual_procurement_credit)
        await self.post(client=await self.client(manual_procurement_credit=False), status=404)
        await self.post(client=await self.client(mock_mode=True), status=404)
        self.assertEqual(self.scope(A).procurement_balance()["status"], "not_configured")

    async def test_admin_only(self):
        await self.post(actor=None, status=401)
        await self.post(actor=A, status=403)
        await self.post(origin="https://other.invalid", status=403)
        for member, role in enumerate(("operator", "analyst"), 771000):
            self.scope(A).team_member_add(member, role)
            self.accept_team_invite(member)
            await self.post(actor=member, status=403)
            await self.post(dict(DATA, seller_telegram_id=member), status=400)
        with self.db.tx() as c:
            c.execute("UPDATE users SET status='blocked' WHERE telegram_id=?", (OWNER,))
        await self.post(status=403)
        self.assertEqual(self.scope(A).procurement_balance()["status"], "not_configured")

    async def test_strict_receipt_and_target(self):
        for key, values in dict(amount_minor=[True, 0, -1, 1.1, "1", 2**53], currency=["USD", "rub"],
                                seller_telegram_id=[True, 0, 999999, str(A)], attestation=[False, True, ""],
                                payment_id=["", " ", "BANK-0001 ", "bank-0001", 123, "A"*97]).items():
            for value in values:
                with self.subTest(key=key, value=value):
                    await self.post(dict(DATA, **{key: value}), status=400)
        for key in DATA:
            await self.post({k: v for k, v in DATA.items() if k != key}, status=400)
        await self.post(dict(DATA, user_id=1), status=400)
        await self.post(path=PATH+"?seller_telegram_id=1", status=400)
        await self.post('{"seller_telegram_id":1002,' + json.dumps(DATA)[1:], status=400)
        self.users.set_blocked(OWNER, self.scope(B).user_id, True)
        await self.post(dict(DATA, seller_telegram_id=B), status=400)
        self.scope(A).set_connection_status(self.cid, "auth_failed")
        await self.post(status=400)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_accounts").fetchone()[0], 0)

    async def test_signed_credit_rechecks_current_owner_and_opt_in_at_durable_write(self):
        from unittest.mock import patch
        from database.procurement_credit import record_manual_credit
        for number,change in enumerate(({"owner_telegram_id":B},{"manual_procurement_credit":False},{"mock_mode":True}),1):
            with self.subTest(change=change):
                def credit_with_revoked_config(perms,actor,data):
                    original=perms.require_owner
                    config=perms.config
                    def owner_then_revoke(telegram_id):
                        user=original(telegram_id)
                        perms.config=replace(config,**change)
                        return user
                    try:
                        with patch.object(perms,"require_owner",owner_then_revoke):
                            return record_manual_credit(perms,actor,data)
                    finally:
                        perms.config=config
                with patch("bot.miniapp.procurement_credit.record_manual_credit",side_effect=credit_with_revoked_config):
                    await self.post(dict(DATA,payment_id=f"REVOKED-{number}"),status=403)
                with self.db.tx(write=False) as c:
                    self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)
                    self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_accounts").fetchone()[0],0)
        result=await self.post()
        self.assertEqual(result["status"],"recorded")
        self.assertEqual(await self.post(),dict(status="already_recorded",entry_id=result["entry_id"]))

    async def test_atomic_replay_cross_tenant_and_restart(self):
        responses = await asyncio.gather(*(self.post() for _ in range(6)))
        self.assertEqual(sum(r["status"] == "recorded" for r in responses), 1)
        self.assertEqual(len({r["entry_id"] for r in responses}), 1)
        again = await self.post(client=await self.client())
        self.assertEqual(again, dict(status="already_recorded", entry_id=responses[0]["entry_id"]))
        for change in (dict(amount_minor=5), dict(seller_telegram_id=B)):
            self.assertEqual(await self.post(dict(DATA, **change), status=409), {"error": "credit_conflict"})
        self.assertEqual(self.scope(B).procurement_balance()["status"], "not_configured")
        response = await self.http.get("/api/procurement/balance",
                                       headers={"Authorization": "tma " + signed_init_data(A)})
        view = await response.json()
        self.assertEqual((view["currency"], view["available_minor"]), ("RUB", 12345))
        self.assertEqual(len(view["history"]), 1)
        self.assertEqual(set(view["history"][0]), {"kind", "amount_minor", "recorded_at"})
        await self.post(dict(DATA, payment_id="BANK-0002"))
        self.assertEqual(self.scope(A).procurement_balance()["available_minor"], 24690)

    async def test_ack_retry_after_connection_failure_uses_same_credit(self):
        first = await self.post()
        self.scope(A).set_connection_status(self.cid, "auth_failed")
        self.assertEqual(await self.post(), dict(status="already_recorded", entry_id=first["entry_id"]))
        self.assertEqual(await self.post(dict(DATA, amount_minor=1), status=409), {"error": "credit_conflict"})
        await self.post(dict(DATA, payment_id="BANK-0003"), status=400)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*),sum(amount_minor) FROM procurement_entries").fetchone()[:], (1,12345))

    async def test_immutable_audit(self):
        await self.post()
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM procurement_entries").fetchone()
        self.assertEqual((row["admin_telegram_id"], row["seller_telegram_id"], row["user_id"]),
                         (OWNER, A, self.scope(A).user_id))
        self.assertEqual((row["attestation"], row["evidence_ref"]), (DATA["attestation"], "manual:BANK-0001"))
        self.assertTrue(row["recorded_at"].endswith("Z"))
        for sql in ("UPDATE procurement_entries SET amount_minor=10", "DELETE FROM procurement_entries",
                    "INSERT OR REPLACE INTO procurement_entries SELECT * FROM procurement_entries"):
            with self.assertRaises(sqlite3.IntegrityError), self.db.tx() as c:
                c.execute(sql)

    async def test_overflow_and_rollback(self):
        with self.db.tx() as c:
            c.execute("CREATE TRIGGER fail_insert BEFORE INSERT ON procurement_entries BEGIN "
                      "SELECT RAISE(ABORT,'synthetic failure'); END")
        await self.post(status=502)
        self.assertEqual(self.scope(A).procurement_balance()["status"], "not_configured")
        with self.db.tx() as c:
            c.execute("DROP TRIGGER fail_insert")
        await self.post(dict(DATA, amount_minor=2**53-1))
        await self.post(dict(DATA, payment_id="BANK-0002"), status=409)
        self.assertEqual(len(self.scope(A).procurement_balance()["history"]), 1)

    async def test_different_sellers_race_for_same_payment(self):
        async def submit(seller):
            headers = {"Origin": str(self.http.make_url("/").origin()),
                       "Authorization": "tma " + signed_init_data(OWNER)}
            response = await self.http.post(PATH, json=dict(DATA, seller_telegram_id=seller), headers=headers)
            return response.status

        outcomes = await asyncio.gather(submit(A), submit(B))
        self.assertEqual(sorted(outcomes), [200, 409])
        for seller, code in zip((A, B), outcomes):
            view = self.scope(seller).procurement_balance()
            self.assertEqual(view["available_minor"], DATA["amount_minor"] if code == 200 else None)
