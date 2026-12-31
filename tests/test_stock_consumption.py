"""Exact local successful-send cost receipts; synthetic storage and transport."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock

from core.stock_identity import StockLot
from core.permissions import Feature
from database.repository import iso
from database.models import Plan
from tests.test_stock_history import StockFixture
from tests.base import A, B


class ConsumptionTests(StockFixture):
    def publish(self, value, minor=None):
        return asyncio.run(self.delivery.add_stock(
            self.ctx, "*", [value], require_selected=True, lot=StockLot(minor)))

    def finish(self, deal, state="sent", expected=True):
        row, _ = self.reserve(deal)
        claim = self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid)
        self.assertIsNotNone(claim)
        outcome = self.repo.finish_customer_delivery(row, self.uid, state, connection_id=self.cid,
                                                    expected_attempt=claim["attempts"] if expected else None)
        self.assertTrue(outcome)
        return row, claim["attempts"]

    def report(self):
        return self.ctx.scope.customer_delivery_stock_observed("2026-01-01T00:00:00Z",
                                                               iso(self.now), "dummy-shop")["stock_consumption"]

    def test_known_free_unknown_and_no_unproven_receipt(self):
        self.publish("known", 3001)
        self.publish("free", 0)
        self.publish("uncosted")
        self.publish("uncertain", 9000)
        self.publish("legacy", 8888)
        delivery, attempt = self.finish("one")
        self.finish("two")
        self.finish("three")
        self.finish("four", "unknown")
        self.finish("five", expected=False)
        self.assertFalse(self.repo.finish_customer_delivery(delivery, self.uid, "sent", connection_id=self.cid,
                                                           expected_attempt=attempt))
        self.assertEqual(self.rows("SELECT playerok_deal_id,unit_cost_minor FROM customer_stock_consumption_receipts ORDER BY history_id"),
                         [("one", 3001), ("two", 0), ("three", None)])
        self.assertEqual(self.report(), [dict(item_id="item", receipts=3, known=2, unknown=1, known_minor="3001", currency="RUB")])
        text = repr(self.report())
        self.assertNotIn(self.ref, text)
        self.assertNotIn("one", text)
        self.ctx.scope.record_deal("one", "ROLLED_BACK", item_id="item", price=10)
        self.assertEqual(self.report()[0]["known_minor"], "3001")

    def test_receipt_survives_queue_cleanup_and_reused_row_id(self):
        self.publish("one", 110)
        first, _ = self.finish("first")
        with self.db.tx() as c:
            c.execute("DELETE FROM customer_deliveries WHERE id=? AND user_id=?", (first, self.uid))
        self.assertEqual(self.report()[0]["known_minor"], "110")
        self.publish("two", 220)
        second, _ = self.finish("second")
        self.assertEqual(second, first)  # SQLite may reuse a deleted INTEGER PRIMARY KEY.
        self.assertEqual(self.report()[0]["known_minor"], "330")
        for statement in ("UPDATE customer_stock_consumption_receipts SET unit_cost_minor=0",
                          "DELETE FROM customer_stock_consumption_receipts"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "stock_consumption_immutable"), self.db.tx() as c:
                c.execute(statement)

    def test_known_unsent_retry_records_one_receipt_only_on_second_success(self):
        self.publish("retry", 123)
        row, _ = self.reserve("retry-order")
        first = self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid)
        self.assertTrue(self.repo.finish_customer_delivery(row, self.uid, "failed", "get_deal_failed",
                            connection_id=self.cid, expected_attempt=first["attempts"]))
        self.assertEqual(self.report(), [])
        second = self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid)
        self.assertEqual(second["attempts"], 2)
        self.assertTrue(self.repo.finish_customer_delivery(row, self.uid, "sent",
                            connection_id=self.cid, expected_attempt=second["attempts"]))
        self.assertEqual(self.rows("SELECT attempt,unit_cost_minor FROM customer_stock_consumption_receipts"), [(2, 123)])

    def test_reconnect_preserves_original_account_receipt_and_owner_deletion_cascades(self):
        self.publish("reconnect", 1234)
        self.finish("original")
        old = self.cid
        self.ctx.scope.disable_connection_and_take_credentials_ref(old)
        self.cid = self.connect_test_account(A, "dummy-shop")
        self.ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)
        self.assertNotEqual(self.cid, old)
        self.assertEqual(self.report()[0]["known_minor"], "1234")
        self.assertEqual(self.rows("SELECT original_connection_id FROM customer_stock_consumption_receipts"), [(old,)])
        with self.db.tx() as c:
            # Fixture activation has an independent legacy RESTRICT foreign key.
            c.execute("DELETE FROM licenses WHERE activated_by=?", (self.uid,))
            c.execute("DELETE FROM users WHERE id=?", (self.uid,))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_consumption_receipts"), [(0,)])

    def test_fake_transport_success_receipt_scope(self):
        self.publish("synthetic-payload", 50)
        client = AsyncMock()
        self.cache_delivery_client(self.delivery.manager, self.ctx, client)
        deal = dict(id="paid",item_id="item",item_name="Test",direction="OUT",status="PAID",chat_id="chat")
        client.get_deal.return_value = deal
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, client, deal)), "sent")
        client.send_message.assert_awaited_once_with("chat", "synthetic-payload")
        self.assertEqual(self.report()[0]["known_minor"], "50")
        other_id = self.connect_test_account(A, "other-shop")
        other = self.ctx.for_connection(other_id)
        self.assertEqual(other.scope.customer_delivery_stock_observed("a", iso(self.now), "other-shop")["stock_consumption"], [])
        self.give(B, Plan.ULTRA)
        foreign_id = self.connect_test_account(B, "foreign")
        foreign = self.perms.authorize(B, Feature.AUTO_DELIVERY)
        # Direct unauthorized account argument cannot traverse a seller's scope.
        with self.assertRaises(PermissionError):
            foreign.for_connection(foreign_id).scope.customer_delivery_stock_observed("a", iso(self.now), "dummy-shop")
