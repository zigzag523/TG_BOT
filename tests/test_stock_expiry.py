"""Offline expiry checks from signed seller import through both fake send paths."""
import asyncio
import sqlite3
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import Feature, PermissionService
from core.stock_identity import StockImportError, StockLot
from database.engine import Database
from database.models import Plan
from database.repository import DeliveryStockEmpty, Repository, iso
from modules.customer_delivery import CustomerDelivery
from tests.base import A, B
from tests.test_miniapp_server import TOKEN, signed_init_data
from tests.test_stock_history import StockFixture


class ExpiryTests(StockFixture):
    def setUp(self):
        super().setUp()
        self.ctx.scope.set_customer_delivery_item("item", self.ref)
        self.client = AsyncMock()
        self.cache_delivery_client(self.delivery.manager, self.ctx, self.client)
        self.deal = dict(id="order", direction="OUT", status="PAID", item_id="item",
                         item_name="Dummy", chat_id="chat")
        self.client.get_deal.return_value = self.deal
        self.deadline = iso(self.now + timedelta(minutes=15))

    def publish(self, value="one", kind="utc", stamp=None, item="item"):
        lot = StockLot(100, kind, (stamp or self.deadline) if kind == "utc" else None)
        return asyncio.run(self.delivery.add_stock(self.ctx, item, [value], require_selected=True, lot=lot))

    def begin(self, deal="order", item="item"):
        return self.repo.begin_customer_delivery(self.uid, deal, item, "chat", self.ref, "item", self.cid)[0]

    def restart(self):
        repo = Repository(Database(self.db.path), clock=lambda: self.now)
        ctx = replace(self.ctx, scope=repo.scope(self.uid, self.cid))
        manager = self.delivery_manager(repo)
        self.cache_delivery_client(manager, ctx, self.client)
        delivery = CustomerDelivery(self.store, repo, perms=PermissionService(repo, self.config), manager=manager)
        return asyncio.run(delivery.recover(ctx, self.client))

    def test_signed_import_fefo_and_coverage(self):
        config = replace(self.config, telegram_bot_token=TOKEN)
        connections = Mock()
        service = BotService(self.repo, self.perms, self.users, self.lic, connections, config,
                             customer_delivery=self.delivery)
        self.add("legacy", template="item")

        async def scenario():
            async with TestClient(TestServer(create_app(config, service))) as client:
                headers = {"Authorization": "tma " + signed_init_data(A),
                           "Origin": str(client.make_url("/").origin())}
                for value, kind, stamp in [("forever", "never", None), ("hold", "unknown", None),
                                           ("later", "utc", iso(self.now + timedelta(days=7))),
                                           ("first", "utc", self.deadline), ("second", "utc", self.deadline)]:
                    body = dict(connection_id=self.cid, item_id="item", entries="private-" + value,
                                lot=dict(version=2, currency="RUB", unit_cost="1", enable_expiry=True,
                                         expiry_kind=kind, expires_at=stamp))
                    response = await client.post("/api/delivery/stock/import", headers=headers, json=body)
                    self.assertEqual(response.status, 201, await response.text())
                response = await client.get(f"/api/delivery/stock/observed?connection_id={self.cid}", headers=headers)
                return await response.json()

        report = asyncio.run(scenario())
        self.assertFalse(connections.mock_calls)
        self.assertEqual(report["expiry"], [dict(item_id="item", expired=0, day=2, week=3, month=3,
                                                  never=1, unknown=2, held=2)])
        self.assertEqual(report["pools"][0]["available"], 4)
        self.assertNotIn("private-", repr(report))
        self.assertNotIn(self.ref, repr(report))
        for tag, ref in self.rows("SELECT fingerprint,secret_ref FROM customer_stock_history"):
            self.assertNotIn(tag.hex(), repr(report))
            self.assertNotIn(ref, repr(report))
        with self.assertRaises(DeliveryStockEmpty):
            self.begin(item="another")
        for value in ("first", "second", "later", "forever"):
            self.begin(value)
            ref = self.repo.get_customer_delivery(self.uid, value, self.cid)["secret_ref"]
            self.assertEqual(self.store.get(ref, self.uid), "private-" + value)
        with self.assertRaises(DeliveryStockEmpty):
            self.begin()

    def test_boundary_availability_and_claim(self):
        self.publish()
        self.publish("two")
        row = self.begin()
        self.now += timedelta(minutes=15)
        self.assertIsNone(self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid))
        with self.assertRaises(DeliveryStockEmpty):
            self.begin("again")
        scope = self.ctx.scope
        self.assertEqual(scope.delivery_stock_preview(), {})
        self.assertEqual(scope.customer_delivery_stock_available_ids("item"), [])
        self.assertEqual(scope.customer_delivery_stock_summary()[0]["quarantined"], 1)
        report = scope.customer_delivery_stock_observed("a", iso(self.now), "dummy-shop")
        self.assertEqual(report["pools"][0]["available"], 0)
        self.assertEqual(report["expiry"][0]["expired"], 1)
        self.assertEqual(self.restart()["sent"], 0)
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items ORDER BY id"),
                         [("reserved",), ("available",)])
        self.client.send_message.assert_not_awaited()

    def test_expiry_after_last_database_await(self):
        self.publish()
        original = self.repo.customer_delivery_claim_current
        checks = []

        def advance(*args, **kwargs):
            checks.append(original(*args, **kwargs))
            if len(checks) == 2:
                self.now += timedelta(minutes=15)
            return checks[-1]

        with patch.object(self.repo, "customer_delivery_claim_current", side_effect=advance):
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
        self.assertEqual(checks, [True, True])
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items"), [("unknown",)])
        self.now += timedelta(hours=1)
        self.assertEqual(self.restart()["sent"], 0)

    def test_expiry_during_recovery_lookup(self):
        self.publish()
        self.begin()
        self.now += timedelta(minutes=11)

        async def lookup(*args):
            self.now += timedelta(minutes=4)
            return self.deal

        self.client.get_deal.side_effect = lookup
        self.assertEqual(self.restart()["sent"], 0)
        self.client.get_deal.assert_awaited_once()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items"), [("unknown",)])

    def test_old_writer_cannot_reserve_claim_or_retry_while_valid(self):
        self.publish()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "expiry_writer_required"), self.db.tx() as c:
            c.execute("UPDATE customer_delivery_stock_items SET status='reserved',deal_id='order',updated_at='t' "
                      "WHERE status='available'")
        row = self.begin()
        for attempt in (0, 1):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "expiry_writer_required"), self.db.tx() as c:
                c.execute("UPDATE customer_deliveries AS d SET status='sending',attempts=attempts+1,updated_at='t' "
                          "WHERE d.id=?", (row,))
            if not attempt:
                self.assertTrue(self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid))
                self.repo.finish_customer_delivery(row, self.uid, "failed", "get_deal_failed",
                                                   connection_id=self.cid, expected_attempt=1)
        self.assertEqual(self.restart()["sent"], 1)
        self.client.send_message.assert_awaited_once_with("chat", "one")

    def test_permanent_policy_denies_fallback_even_after_template_delete_or_static_recreate(self):
        self.publish()
        scope = self.ctx.scope
        scope.delete_customer_delivery_item("item")
        fallback_ref = self.store.put(self.uid, "synthetic-fallback")
        scope.set_customer_delivery_item("*", fallback_ref)
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "no_stock")
        self.client.send_message.assert_not_awaited()
        self.assertIsNone(self.repo.get_customer_delivery(self.uid, "order", self.cid))
        # A pre-067 writer sees the wildcard template and would insert a static
        # pending queue row. The database itself must reject it, not merely UI.
        for ref in (fallback_ref, self.ref):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "expiry_writer_required"), self.db.tx() as c:
                c.execute("INSERT INTO customer_deliveries(user_id,connection_id,playerok_deal_id,item_id,"
                          "chat_id,secret_ref,created_at,updated_at) VALUES (?,?,?,'item','chat',?,?,?)",
                          (self.uid, self.cid, "old-fallback", ref, iso(self.now), iso(self.now)))
        scope.set_customer_delivery_item("item", self.store.put(self.uid, "synthetic-static"))
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "no_stock")
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items"), [("available",)])
        # An independent unguarded item can still resolve the general template.
        other = {**self.deal, "id": "other-order", "item_id": "unguarded"}
        self.client.get_deal.return_value = other
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, other)), "sent")
        self.client.send_message.assert_awaited_once_with("chat", "synthetic-fallback")

    def test_invalid_or_busy_opt_in_never_changes_prior_stock(self):
        for stamp in ("2030-01-01", "2030-02-29T00:00:00Z", "2030-01-01T00:00:00+00:00", iso(self.now)):
            with self.assertRaises(StockImportError):
                self.publish(stamp=stamp)
        for kind, stamp in (("never", self.deadline), ("unknown", self.deadline), ("utc", None), ("bad", None)):
            with self.assertRaises(StockImportError):
                StockLot(None, kind, stamp)
        with self.assertRaises(StockImportError):
            self.publish(item="*")
        self.add("one", template="item")
        with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
            self.publish()
        row = self.begin()
        for state in ("reserved", "unknown"):
            if state == "unknown":
                self.repo.finish_customer_delivery(row, self.uid, "unknown", connection_id=self.cid)
            with self.assertRaisesRegex(StockImportError, "stock_expiry_busy"):
                self.publish("new")
        self.assertEqual(self.rows("SELECT * FROM customer_stock_expiry_policy"), [])

    def test_reconnect_replacement_and_other_owner(self):
        self.publish()
        self.give(B, Plan.ULTRA)
        self.connect_test_account(B, "foreign")
        other = self.perms.authorize(B, Feature.AUTO_DELIVERY)
        other.scope.set_customer_delivery_item("item", self.store.put(other.user_id, "other"))
        self.assertEqual(self.add("one", template="item", ctx=other)["available"], 1)
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        self.cid = self.connect_test_account(A, "dummy-shop")
        self.ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)
        with self.assertRaisesRegex(StockImportError, "stock_expiry_required"):
            self.add("unmarked", template="item")
        row = self.begin()
        self.ctx.scope.set_customer_delivery_item("item", self.store.put(self.uid, "replacement"))
        self.assertIsNone(self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid))
        with self.db.tx() as c:
            c.execute("UPDATE playerok_connections SET playerok_account_id='replacement' WHERE id=?", (self.cid,))
        self.assertIsNone(self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid))

    def test_auto_pause_waits_for_last_guarded_send_and_clear_preserves_holds(self):
        self.publish("hold", "unknown")
        self.publish("unused", "never")
        self.assertEqual(asyncio.run(self.delivery.clear_stock(self.ctx, "item")), 1)
        self.publish("last")
        self.ctx.scope.update_settings({"stock_auto_pause": True})
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "sent")
        self.client.send_message.assert_awaited_once_with("chat", "last")
        self.assertFalse(self.ctx.scope.get_customer_delivery_item("item")["enabled"])
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items ORDER BY id"),
                         [("available",), ("sent",)])

    def test_concurrent_reserve_only_one_valid_unit(self):
        from concurrent.futures import ThreadPoolExecutor

        self.publish("unknown", "unknown")
        self.publish("valid")

        def attempt(deal):
            try:
                self.begin(deal)
                return True
            except DeliveryStockEmpty:
                return False

        with ThreadPoolExecutor(2) as workers:
            self.assertCountEqual(workers.map(attempt, ("first", "second")), [False, True])
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items ORDER BY id"),
                         [("available",), ("reserved",)])

    def test_active_account_reassigned_before_reserve_and_pool_change_blocked(self):
        self.publish()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "expiry_pool_immutable"), self.db.tx() as c:
            c.execute("UPDATE customer_delivery_stock_items SET template_item_id='*'")
        with self.db.tx() as c:
            c.execute("UPDATE playerok_connections SET playerok_account_id='other' WHERE id=?", (self.cid,))
        with self.assertRaises(DeliveryStockEmpty):
            self.begin()
        self.assertEqual(self.ctx.scope.customer_delivery_stock_summary()[0]["available"], 0)
