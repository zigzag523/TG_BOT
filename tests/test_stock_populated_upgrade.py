"""Offline 057 → 058 → 059 → 060 gate. On #96 alone only 057 → 060 is available.

Rollback drill: stop writers and restore the untouched pre-upgrade snapshot
with its matching old code and SecretStore on an isolated copy. Keep delivery
off. Never downgrade the upgraded database or replay uncertain deliveries.
"""
import asyncio
import sqlite3
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bot.service import BotService
from core.permissions import Feature, PermissionService
from core.stock_identity import StockImportError
from database.engine import Database, MIGRATIONS_DIR
from database.models import Plan
from database.repository import DeliveryStockEmpty, Repository
from modules.customer_delivery import CustomerDelivery
from tests.base import A, B
from tests.test_stock_history import StockFixture


class TestPopulatedUpgrade(StockFixture):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.staged = Path(folder.name)
        for source in MIGRATIONS_DIR.glob("*.sql"):
            if source.name[:3] <= "057":
                (self.staged / source.name).write_bytes(source.read_bytes())
        self.enterContext(patch("database.engine.MIGRATIONS_DIR", self.staged))
        super().setUp()
        self.get_secret = self.enterContext(patch.object(self.store, "get", side_effect=AssertionError))
        with self.db.tx() as c:
            c.execute("UPDATE customer_delivery_items SET stock_mode='pool' WHERE user_id=?", (self.uid,))
            for status in ("available", "reserved", "sent", "unknown", "abandoned"):
                deal = None if status == "available" else "order-" + status
                ref = "synthetic-" + status
                c.execute(
                    "INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,secret_ref,"
                    "status,deal_id,created_at,updated_at) VALUES (?,?,'*',?,?,?,'t','t')",
                    (self.uid, self.cid, ref, status, deal))
                if deal:
                    c.execute(
                        "INSERT INTO customer_deliveries(user_id,connection_id,playerok_deal_id,item_id,chat_id,"
                        "secret_ref,status,attempts,created_at,updated_at) VALUES (?,?,?,'item','chat',?,?,1,?,?)",
                        (self.uid, self.cid, deal, ref, "sending" if status == "reserved" else status,
                         self.repo.now_iso(), self.repo.now_iso()))

    def snapshot(self, db):
        self.assertEqual(db.integrity_problems(), [])
        with db.tx(write=False) as c:
            return [list(map(tuple, c.execute(sql))) for sql in (
                "SELECT id,user_id,connection_id,template_item_id,secret_ref,status,deal_id,created_at,updated_at "
                "FROM customer_delivery_stock_items ORDER BY id",
                "SELECT id,user_id,playerok_deal_id,item_id,chat_id,secret_ref,status,error,attempts,next_attempt_at,created_at,updated_at,sent_at,connection_id FROM customer_deliveries ORDER BY id",
                "SELECT * FROM customer_delivery_items ORDER BY item_id")]

    def upgrade(self):
        before = self.snapshot(self.db)
        self.assertEqual(self.rows("SELECT MAX(version) FROM schema_migrations"), [("057_catalog_saved_views",)])
        self.backup = Database(self.db.backup(self.staged / "before.db"))
        for name in ("058_item_cost_versions", "059_shop_cost_versions", "060_stock_history"):
            source = MIGRATIONS_DIR / (name + ".sql")
            if name.startswith(("058", "059")) and not source.exists():
                continue  # standalone branch without the finance drafts
            (self.staged / source.name).write_bytes(source.read_bytes())
            self.assertEqual(self.db.migrate(), [name])
            self.assertEqual(self.db.migrate(), [])
            self.assertEqual(self.snapshot(self.db), before)
        # Exercise current recovery and stock import only after all additive migrations.
        for source in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if source.name[:3] >= "061":
                (self.staged / source.name).write_bytes(source.read_bytes())
                self.assertEqual(self.db.migrate(), [source.stem])
                self.assertEqual(self.db.migrate(), [])
                self.assertEqual(self.snapshot(self.db), before)
                if source.name.startswith("067"):
                    self.assertEqual(self.rows("SELECT DISTINCT expiry_writer FROM customer_delivery_stock_items"), [(0,)])
                    self.assertEqual(self.rows("SELECT DISTINCT expiry_attempt FROM customer_deliveries"), [(0,)])
                if source.name.startswith("068"):
                    self.assertEqual(self.rows("SELECT DISTINCT variant_writer FROM customer_delivery_stock_items"), [(0,)])
                    self.assertEqual(self.rows("SELECT DISTINCT variant_attempt FROM customer_deliveries"), [(0,)])
                if source.name.startswith("069"):
                    self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_consumption_receipts"), [(0,)])
        self.restored = Database(self.db.backup(self.staged / "after.db"))
        self.assertEqual(self.restored.migrate(), [])
        self.assertEqual(self.snapshot(self.restored), before)
        self.assertEqual(self.snapshot(Database(self.backup.backup(self.staged / "rollback.db"))), before)
        self.get_secret.assert_not_called()

    def test_populated_upgrade_and_old_writer(self):
        self.upgrade()
        # INSERT used by the pre-060 stock repository.
        insert = ("INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,secret_ref,"
                  "status,created_at,updated_at) VALUES (?,?,?,?,'available',?,?)")
        params = (self.uid, self.cid, "*", "old-writer", "t", "t")
        with Database(self.staged / "rollback.db").tx() as c:
            c.execute(insert, params)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stock_history_required"), self.restored.tx() as c:
            c.execute(insert, params)
        with self.assertRaises(DeliveryStockEmpty):
            self.reserve("new")
        with self.assertRaisesRegex(StockImportError, "stock_history_incomplete"):
            self.add("new")
        service = BotService(self.repo, self.perms, self.users, self.lic, Mock(), self.config,
                             customer_delivery=self.delivery)
        state = asyncio.run(service.miniapp_delivery_state(A))
        self.assertEqual(state["stock_unverified"], 5)
        template = state["templates"][0]
        self.assertEqual(template["available_stock"], [])
        self.assertEqual(template["pool"], dict(available=0, reserved=1, sent=1, unknown=1,
                                                abandoned=1, quarantined=1))
        self.get_secret.assert_not_called()

    def test_recovery_on_restored_copy_never_resends_ambiguous_or_terminal(self):
        self.upgrade()
        self.now += timedelta(minutes=11)
        repo = Repository(self.restored, clock=lambda: self.now)
        ctx = replace(self.ctx, scope=repo.scope(self.uid, self.cid))
        client = AsyncMock()
        service = CustomerDelivery(self.store, repo, perms=PermissionService(repo, self.config), manager=self.delivery_manager(repo))
        for interrupted in (1, 0):
            self.assertEqual(asyncio.run(service.recover(ctx, client)), {"interrupted": interrupted, "sent": 0})
        self.assertEqual(ctx.scope.customer_delivery_stock_summary()[0],
                         dict(item_id="*", available=0, reserved=0, sent=1, unknown=2, abandoned=1, quarantined=1))
        self.assertEqual(self.snapshot(self.restored)[0][1][6], "order-reserved")
        self.get_secret.assert_not_called()
        self.assertEqual(client.mock_calls, [])

    def test_disabled_predecessor_and_isolated_stores(self):
        self.upgrade()
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        self.give(B, Plan.ULTRA)
        self.connect_test_account(B, "other-owner")
        other = self.ctx.for_connection(self.connect_test_account(A, "other-shop"))
        foreign = self.perms.authorize(B, Feature.AUTO_DELIVERY)
        for ctx in (self.ctx, self.ctx.for_connection(None), self.ctx.for_connection(foreign.scope.connection_id)):
            with self.assertRaisesRegex(StockImportError, "stock_scope_changed"):
                self.add("dummy", ctx=ctx)
        for ctx in (other, foreign):
            self.assertEqual(ctx.scope.customer_delivery_stock_unverified(), 0)
            ctx.scope.set_customer_delivery_item("*", "template-dummy")
            self.assertEqual(self.add("dummy", ctx=ctx)["available"], 1)
        restored = self.ctx.for_connection(self.connect_test_account(A, "dummy-shop"))
        with self.assertRaisesRegex(StockImportError, "stock_history_incomplete"):
            self.add("dummy", ctx=restored)
        self.assertEqual(restored.scope.customer_delivery_stock_unverified(), 5)
        self.get_secret.assert_not_called()

    def check_unverified_reservation(self, status, attempts):
        # A valid deal confirms eligibility only. It cannot establish stock
        # uniqueness or prove a legacy failed attempt stopped before sending.
        with self.db.tx() as c:
            c.execute("UPDATE customer_deliveries SET status=?,attempts=?,error='' WHERE status='sending'",
                      (status, attempts))
        self.upgrade()
        self.now += timedelta(minutes=11)
        repo = Repository(self.restored, clock=lambda: self.now)
        ctx = replace(self.ctx, scope=repo.scope(self.uid, self.cid))
        client = AsyncMock()
        client.get_deal.return_value = dict(id="order-reserved", direction="OUT", status="PAID",
                                            item_id="item", chat_id="chat")
        # A missing secret would mask an attempted send. Use a dummy reader.
        store = Mock()
        store.get.return_value = "synthetic-placeholder"
        result = asyncio.run(CustomerDelivery(store, repo, perms=PermissionService(repo, self.config), manager=self.delivery_manager(repo)).recover(ctx, client))
        self.assertEqual((result["sent"], client.send_message.await_count), (0, 0))
        store.get.assert_not_called()
        self.assertEqual(ctx.scope.customer_delivery_stock_summary()[0]["available"], 0)

    def test_unverified_legacy_failed_without_pre_send_proof_must_not_retry(self):
        self.check_unverified_reservation("failed", 1)

    def test_unverified_legacy_pending_must_not_auto_deliver(self):
        self.check_unverified_reservation("pending", 0)


class TestDeliveryBindingUpgrade(StockFixture):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.staged = Path(folder.name)
        for source in MIGRATIONS_DIR.glob("*.sql"):
            if source.name[:3] <= "063":
                (self.staged / source.name).write_bytes(source.read_bytes())
        self.enterContext(patch("database.engine.MIGRATIONS_DIR", self.staged))
        super().setUp()

    def test_063_to_064_never_guesses_original_binding(self):
        with self.db.tx() as c:
            for status in ("pending", "failed", "sent", "unknown", "sending"):
                c.execute(
                    "INSERT INTO customer_deliveries(user_id,connection_id,playerok_deal_id,item_id,chat_id,"
                    "secret_ref,status,error,created_at,updated_at,sent_at) VALUES(?,?,?,'item','chat',?,?,?,?,?,?)",
                    (self.uid, self.cid, status, self.ref, status,
                     "interrupted_before_send" if status == "failed" else "", self.repo.now_iso(),
                     self.repo.now_iso(), self.repo.now_iso() if status == "sent" else None))
        before = self.rows("SELECT * FROM customer_deliveries ORDER BY id")
        source = MIGRATIONS_DIR / "064_customer_delivery_bindings.sql"
        (self.staged / source.name).write_bytes(source.read_bytes())
        self.assertEqual(self.db.migrate(), [source.stem])
        self.assertEqual(self.db.migrate(), [])
        self.assertEqual(self.db.integrity_problems(), [])
        self.assertEqual(self.rows("SELECT * FROM customer_deliveries ORDER BY id"), before)
        self.assertEqual(self.rows("SELECT b.playerok_account_id,b.credentials_ref FROM customer_deliveries d "
                                   "LEFT JOIN customer_delivery_bindings b ON b.delivery_id=d.id"), [(None, None)] * 5)
        # Current recovery code uses later expiry views and the procurement fence. Keep the exact
        # 063->064 assertions above, then upgrade before invoking current code.
        for later in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if later.name[:3] >= "065":
                (self.staged / later.name).write_bytes(later.read_bytes())
                self.assertEqual(self.db.migrate(), [later.stem])
                self.assertEqual([row[:len(before[0])] for row in self.rows("SELECT * FROM customer_deliveries ORDER BY id")], before)
        self.now += timedelta(minutes=11)
        client = AsyncMock()
        self.cache_delivery_client(self.delivery.manager, self.ctx, client)
        with patch.object(self.store, "get") as read:
            self.assertEqual(asyncio.run(self.delivery.recover(self.ctx, client)), {"interrupted": 1, "sent": 0})
            for status in ("pending", "failed", "sent"):
                row = self.repo.get_customer_delivery(self.uid, status, self.cid)
                self.assertEqual(row["status"], status)
                self.assertIsNone(self.repo.claim_customer_delivery(row["id"], self.uid, connection_id=self.cid))
                deal = dict(id=status, direction="OUT", status="PAID", item_id="item", chat_id="chat")
                self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, client, deal)), "needs_review")
            read.assert_not_called()
        self.assertEqual(self.repo.get_customer_delivery(self.uid, "sending", self.cid)["status"], "unknown")
        self.assertEqual(self.rows("SELECT count(*) FROM customer_delivery_bindings"), [(0,)])
        client.get_deal.assert_not_awaited()
        client.send_message.assert_not_awaited()
