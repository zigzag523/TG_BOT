from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
import unittest

from cryptography.fernet import Fernet

from core.secret_store import EncryptedFileSecretStore
from core.permissions import Feature
from database.repository import DeliveryStockEmpty
from database.models import Plan
from modules.customer_delivery import CustomerDelivery
from tests.base import A, B, Base


class TestCustomerDeliveryStockPoolStage82(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.connection_a = self.connect_test_account(A, "stock-account-a")
        self.connection_a2 = self.connect_test_account(A, "stock-account-a2")
        self.connection_b = self.connect_test_account(B, "stock-account-b")
        self.uid_a = self.repo.find_user_by_telegram_id(A).id
        self.uid_b = self.repo.find_user_by_telegram_id(B).id
        self.ctx_a = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(self.connection_a)
        self.ctx_a2 = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(self.connection_a2)
        self.ctx_b = self.perms.authorize(B, Feature.AUTO_DELIVERY).for_connection(self.connection_b)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key().decode())
        self.delivery = CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=self.delivery_manager())
        self.template_ref = self.secrets.put(self.uid_a, "fallback template")
        self.ctx_a.scope.set_customer_delivery_item("*", self.template_ref)

    def test_import_encrypts_unique_payloads_and_db_stores_only_refs(self):
        result = asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["KEY-AAA", "KEY-BBB"]))
        self.assertEqual(result, {"item_id": "*", "added": 2, "available": 2})
        summary = self.ctx_a.scope.customer_delivery_stock_summary()
        self.assertEqual(summary[0]["available"], 2)
        with self.db.tx(write=False) as conn:
            rows = [dict(row) for row in conn.execute(
                "SELECT secret_ref,status FROM customer_delivery_stock_items WHERE user_id=?", (self.uid_a,)
            )]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["status"] == "available" for row in rows))
        self.assertTrue(all(self.secrets.get(row["secret_ref"], self.uid_a) in {"KEY-AAA", "KEY-BBB"}
                            for row in rows))
        self.assertTrue(all("KEY-" not in row["secret_ref"] for row in rows))
        db_bytes = Path(self.db.path).read_bytes()
        self.assertNotIn(b"KEY-AAA", db_bytes)
        self.assertNotIn(b"KEY-BBB", db_bytes)

    def test_reservation_is_idempotent_and_one_stock_item_per_deal(self):
        asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["KEY-ONE", "KEY-TWO"]))
        first_id, created = self.repo.begin_customer_delivery(
            self.uid_a, "deal-1", "actual-item", "chat-1", self.template_ref, "*", self.connection_a
        )
        self.assertTrue(created)
        first = self.repo.get_customer_delivery(self.uid_a, "deal-1", self.connection_a)
        self.assertIn(self.secrets.get(first["secret_ref"], self.uid_a), {"KEY-ONE", "KEY-TWO"})
        duplicate_id, duplicate_created = self.repo.begin_customer_delivery(
            self.uid_a, "deal-1", "actual-item", "chat-1", self.template_ref, "*", self.connection_a
        )
        self.assertEqual((duplicate_id, duplicate_created), (first_id, False))
        self.assertEqual(self.ctx_a.scope.customer_delivery_stock_summary()[0]["available"], 1)

    def test_concurrent_reservations_cannot_overdraw_pool(self):
        asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["KEY-ONE", "KEY-TWO"]))

        def reserve(index):
            return self.repo.begin_customer_delivery(
                self.uid_a, f"deal-{index}", "actual-item", "chat-1", self.template_ref, "*", self.connection_a
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(reserve, index) for index in range(6)]
        successes, empty = 0, 0
        for future in futures:
            try:
                _delivery_id, created = future.result(timeout=10)
                successes += int(created)
            except DeliveryStockEmpty:
                empty += 1
        summary = self.ctx_a.scope.customer_delivery_stock_summary()[0]
        self.assertEqual((successes, empty), (2, 4))
        self.assertEqual((summary["available"], summary["reserved"]), (0, 2))

    def test_sent_unknown_and_crash_recovery_states_are_terminal(self):
        asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["KEY-ONE", "KEY-TWO", "KEY-THREE"]))
        for deal_id in ("sent-deal", "unknown-deal"):
            self.repo.begin_customer_delivery(
                self.uid_a, deal_id, "actual-item", "chat-1", self.template_ref, "*", self.connection_a
            )
        self.repo.finish_customer_delivery(
            self.repo.get_customer_delivery(self.uid_a, "sent-deal", self.connection_a)["id"],
            self.uid_a, "sent", connection_id=self.connection_a
        )
        self.repo.finish_customer_delivery(
            self.repo.get_customer_delivery(self.uid_a, "unknown-deal", self.connection_a)["id"],
            self.uid_a, "unknown", "ClientTransientError", connection_id=self.connection_a
        )
        summary = self.ctx_a.scope.customer_delivery_stock_summary()[0]
        self.assertEqual((summary["sent"], summary["unknown"], summary["available"]), (1, 1, 1))

        # Reserve final key and emulate process death after claim.
        self.repo.begin_customer_delivery(
            self.uid_a, "crashed-deal", "actual-item", "chat-1", self.template_ref, "*", self.connection_a
        )
        record = self.repo.get_customer_delivery(self.uid_a, "crashed-deal", self.connection_a)
        claimed = self.repo.claim_customer_delivery(record["id"], self.uid_a, connection_id=self.connection_a)
        self.assertEqual(claimed["status"], "sending")
        self.now += timedelta(minutes=11)
        changed = self.ctx_a.scope.recover_stale_customer_sending("2099-01-01T00:00:00Z")
        self.assertEqual(changed, 1)
        recovered = self.ctx_a.scope.customer_delivery_stock_summary()[0]
        self.assertEqual(recovered["unknown"], 2)
        self.assertEqual(self.repo.get_customer_delivery(self.uid_a, "crashed-deal", self.connection_a)["status"], "unknown")

    def test_crash_before_send_is_recoverable_without_losing_reserved_stock(self):
        asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["KEY-PENDING"]))
        _delivery_id, created = self.repo.begin_customer_delivery(
            self.uid_a, "pending-deal", "actual-item", "chat-1", self.template_ref, "*", self.connection_a
        )
        self.assertTrue(created)
        self.now += timedelta(minutes=11)
        recovered = self.ctx_a.scope.recover_stale_customer_sending("2099-01-01T00:00:00Z")
        self.assertEqual(recovered, 1)
        row = self.repo.get_customer_delivery(self.uid_a, "pending-deal", self.connection_a)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(self.ctx_a.scope.customer_delivery_stock_summary()[0]["reserved"], 1)
        self.assertEqual(self.repo.due_customer_deliveries(self.uid_a, connection_id=self.connection_a), [row["id"]])

    def test_pool_isolation_by_user_and_connection(self):
        asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["PRIVATE-KEY"]))
        self.assertEqual(self.ctx_a.scope.customer_delivery_stock_summary()[0]["available"], 1)
        self.assertEqual(self.ctx_a2.scope.customer_delivery_stock_summary(), [])
        self.assertEqual(self.ctx_b.scope.customer_delivery_stock_summary(), [])

    def test_only_available_stock_can_be_removed(self):
        asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["KEY-ONE", "KEY-TWO"]))
        with self.db.tx(write=False) as conn:
            row_id = int(conn.execute(
                "SELECT id FROM customer_delivery_stock_items WHERE user_id=? ORDER BY id LIMIT 1", (self.uid_a,)
            ).fetchone()["id"])
        ref = self.ctx_a.scope.customer_delivery_stock_remove(row_id)
        self.assertIsNotNone(ref)
        self.secrets.delete(ref, self.uid_a)
        self.assertEqual(self.ctx_a.scope.customer_delivery_stock_summary()[0]["available"], 1)

        self.repo.begin_customer_delivery(
            self.uid_a, "reserve-deal", "actual-item", "chat-1", self.template_ref, "*", self.connection_a
        )
        with self.db.tx(write=False) as conn:
            reserved_id = int(conn.execute(
                "SELECT id FROM customer_delivery_stock_items WHERE user_id=? AND status='reserved'", (self.uid_a,)
            ).fetchone()["id"])
        self.assertIsNone(self.ctx_a.scope.customer_delivery_stock_remove(reserved_id))


    def test_cancelled_stock_import_never_leaves_a_dangling_secret_reference(self):
        import threading
        from unittest.mock import patch

        entered, release, committed = threading.Event(), threading.Event(), threading.Event()
        original = self.ctx_a.scope.customer_delivery_stock_add

        def slow_add(key, refs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
            result = original(key, refs)
            committed.set()
            return result

        async def scenario():
            with patch.object(self.ctx_a.scope, "customer_delivery_stock_add", side_effect=slow_add):
                task = asyncio.create_task(self.delivery.add_stock(self.ctx_a, "*", ["fixture-one"]))
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                task.cancel()
                try:
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                finally:
                    release.set()
                self.assertTrue(await asyncio.to_thread(committed.wait, 3))
        asyncio.run(scenario())
        with self.db.tx(write=False) as conn:
            ref = conn.execute("SELECT secret_ref FROM customer_delivery_stock_items WHERE user_id=? AND connection_id=?",
                               (self.uid_a, self.connection_a)).fetchone()["secret_ref"]
        self.assertEqual(self.secrets.get(ref, self.uid_a), "fixture-one")

    def test_duplicate_values_in_one_stock_import_are_rejected_without_partial_commit(self):
        from modules.customer_delivery import CustomerDeliveryError

        with self.assertRaisesRegex(CustomerDeliveryError, "повтор"):
            asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["fixture-code", " fixture-code "]))
        self.assertEqual(self.ctx_a.scope.customer_delivery_stock_summary(), [])

    def test_paused_template_between_resolution_and_claim_never_sends(self):
        from unittest.mock import AsyncMock

        deal = {"id": "pause-race", "item_id": "item", "item_name": "Item", "chat_id": "chat",
                "direction": "OUT", "status": "PAID"}
        async def fresh(deal_id):
            self.ctx_a.scope.toggle_customer_delivery_item("*", False)
            return dict(deal)
        from types import SimpleNamespace
        client = SimpleNamespace(get_deal=fresh, send_message=AsyncMock())
        self.cache_delivery_client(self.delivery.manager, self.ctx_a, client)
        result = asyncio.run(self.delivery.handle(self.ctx_a, client, deal))
        self.assertEqual(result, "not_configured")
        client.send_message.assert_not_awaited()
        self.assertIsNone(self.repo.get_customer_delivery(self.uid_a, "pause-race", self.connection_a))


if __name__ == "__main__":
    unittest.main()
