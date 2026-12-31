"""Observed stock counts are local positions, not order quantity or a forecast."""
import asyncio
from datetime import timedelta
from unittest.mock import patch

from bot.service import BotService
from database.models import Plan
from tests.base import A, B
from tests.test_stock_history import StockFixture


class StockObservedTests(StockFixture):
    def setUp(self):
        super().setUp()
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo

    def read(self, actor=A, cid=None):
        return asyncio.run(self.service.miniapp_stock_observed(actor, cid or self.cid))

    def send(self, deal, status="sent"):
        row, _ = self.reserve(deal)
        self.assertTrue(self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid))
        self.assertTrue(self.repo.finish_customer_delivery(row, self.uid, status,
                                                          connection_id=self.cid, expected_attempt=1))

    def test_verified_current_and_sent_window_no_secret_or_forecast(self):
        self.give(A, Plan.ULTRA, 60)
        self.add("old-position", "sent-position", "unknown-position", "reserved-position", "available-position")
        self.send("old")
        self.now += timedelta(days=31)
        self.send("current")
        self.send("unknown", "unknown")
        self.reserve("reserved")
        with patch.object(self.store, "get", side_effect=AssertionError("secret access")), patch.object(
            self.service, "_api", side_effect=AssertionError("remote access")
        ):
            result = self.read()
        self.assertEqual(result["pools"], [{"item_id": "*", "available": 1, "observed_sent": 1}])
        self.assertEqual(result["coverage"], "partial")
        self.assertIsNone(result["automatic_runway"])
        self.assertNotIn("position", repr(result))
        self.assertNotIn("secret_ref", repr(result))
        self.assertEqual(result["unverified"], 0)

    def test_unmatched_delivery_not_observed_and_zero_is_not_demand(self):
        self.add("sent-position")
        self.send("current")
        with self.db.tx() as c:
            c.execute("UPDATE customer_deliveries SET sent_at='bad'")
        result = self.read()
        self.assertEqual(result["pools"][0]["observed_sent"], 0)
        self.assertIsNone(result["automatic_runway"])

    def test_exact_store_and_owner_only(self):
        self.add("seller-a")
        other = self.connect_test_account(A, "other")
        self.give(B, Plan.ULTRA)
        foreign_cid = self.connect_test_account(B, "foreign")
        with self.assertRaises(PermissionError):
            self.read(cid=foreign_cid)
        with self.assertRaises(PermissionError):
            self.read(cid=other)
        with self.assertRaises(PermissionError):
            self.read(actor=B)
        self.ctx.scope.update_settings({"active_connection_id": other})
        with self.assertRaises(PermissionError):
            self.read()
        self.assertEqual(self.read(cid=other)["pools"], [])

    def test_store_switch_during_snapshot_denies(self):
        other = self.connect_test_account(A, "other")
        original = type(self.ctx.scope).customer_delivery_stock_observed
        def changed(scope, *args):
            data = original(scope, *args)
            scope.update_settings({"active_connection_id": other})
            return data
        with patch.object(type(self.ctx.scope), "customer_delivery_stock_observed", changed):
            with self.assertRaises(PermissionError):
                self.read()

    def test_signed_get_only_exact_shop_and_no_remote_access(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from aiohttp.test_utils import TestClient, TestServer
        from bot.miniapp.server import create_app
        from tests.test_miniapp_server import TOKEN, signed_init_data

        self.add("synthetic-private")
        config = replace(self.config, telegram_bot_token=TOKEN)
        connections = Mock()
        service = BotService(self.repo, self.perms, self.users, self.lic, connections, config,
                             customer_delivery=self.delivery)

        async def scenario():
            async with TestClient(TestServer(create_app(config, service))) as client:
                headers = {"Authorization": "tma " + signed_init_data(A)}
                route = "/api/delivery/stock/observed"
                for suffix in ("", "?connection_id=bad", f"?connection_id={self.cid+100}"):
                    self.assertGreaterEqual((await client.get(route+suffix, headers=headers)).status, 400)
                self.assertGreaterEqual((await client.get(route+f"?connection_id={self.cid}")).status, 400)
                response = await client.get(route+f"?connection_id={self.cid}", headers=headers)
                self.assertEqual(response.status, 200)
                body = await response.json()
                self.assertEqual(body["pools"], [{"item_id": "*", "available": 1, "observed_sent": 0}])
                self.assertNotIn("synthetic-private", repr(body))
                self.assertNotIn("secret_ref", repr(body))
        asyncio.run(scenario())
        self.assertFalse(connections.mock_calls)

    def test_unverified_history_retained_is_reported_not_counted(self):
        self.add("dummy-known")
        with self.db.tx() as c:
            # Synthetic pre-migration record: migration 060 preserves missing history.
            c.execute("DROP TRIGGER stock_require_history")
            c.execute("INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,"
                      "secret_ref,status,created_at,updated_at) VALUES (?,?,'*','legacy-ref','available',?,?)",
                      (self.uid, self.cid, self.repo.now_iso(), self.repo.now_iso()))
        result = self.read()
        self.assertEqual(result["unverified"], 1)
        self.assertEqual(result["pools"], [{"item_id": "*", "available": 1, "observed_sent": 0}])
        self.assertIsNone(result["automatic_runway"])

    def test_active_but_unverified_connection_does_not_label_counts_verified(self):
        self.add("dummy-verified")
        with self.db.tx() as c:
            c.execute("UPDATE playerok_connections SET encrypted_credentials_reference=NULL "
                      "WHERE user_id=? AND id=?", (self.uid, self.cid))
        with self.assertRaises(PermissionError):
            self.read()
        for account in (" ", " dummy-shop", "dummy-shop "):
            with self.db.tx() as c:
                c.execute("UPDATE playerok_connections SET encrypted_credentials_reference='synthetic-ref', "
                          "playerok_account_id=? WHERE user_id=? AND id=?", (account, self.uid, self.cid))
            with self.assertRaises(PermissionError):
                self.read()

    def test_credential_rotation_during_snapshot_denies_stale_counts(self):
        self.add("dummy-verified")
        original = type(self.ctx.scope).customer_delivery_stock_observed
        def changed(scope, *args):
            data = original(scope, *args)
            old = scope.get_connection(self.cid).credentials_ref
            self.assertTrue(scope.replace_connection_credentials_ref(
                self.cid, old, "new-synthetic-ref", verified_id="dummy-shop"))
            return data
        with patch.object(type(self.ctx.scope), "customer_delivery_stock_observed", changed):
            with self.assertRaises(PermissionError):
                self.read()
