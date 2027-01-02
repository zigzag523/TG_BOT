"""Offline #31 tests. No seller data, network clients or retained keys."""
import asyncio
import secrets
import sqlite3
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import Feature, PermissionService
from core.secret_store import EncryptedFileSecretStore
from core.stock_identity import StockImportError
from database.engine import Database, MIGRATIONS_DIR
from database.models import Plan
from database.repository import DeliveryStockEmpty, Repository
from modules.customer_delivery import CustomerDelivery
from tests import test_miniapp_server as http
from tests.base import A, B, Base


class StockFixture(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "dummy-shop")
        self.ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)
        self.uid = self.ctx.user_id
        self.key = Fernet.generate_key()
        self.directory = Path(self.tmp.name) / "secrets"
        self.store = EncryptedFileSecretStore(self.directory, self.key)
        self.delivery = CustomerDelivery(self.store, self.repo, perms=self.perms, manager=self.delivery_manager())
        self.ref = self.store.put(self.uid, "dummy-template")
        self.ctx.scope.set_customer_delivery_item("*", self.ref)

    def add(self, *values, template="*", ctx=None):
        return asyncio.run(self.delivery.add_stock(ctx or self.ctx, template, list(values)))

    def reserve(self, deal):
        return self.repo.begin_customer_delivery(self.uid, deal, "item", "chat", self.ref, "*", self.cid)

    def rows(self, query):
        with self.db.tx(write=False) as c:
            return [tuple(row) for row in c.execute(query)]

    def files(self):
        return set(self.directory.glob("*.secret"))


class TestStockHistory(StockFixture):
    def test_cross_template_batch_rollback_and_exact_text(self):
        for template in ("name:dummy", "item"):
            self.ctx.scope.set_customer_delivery_item(template, self.ref)
        self.add("Dummy-a", "Dummy-B")
        original = self.files()
        for template in ("*", "name:dummy", "item"):
            with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
                self.add("fresh", "  Dummy-B ", template=template)
            self.assertEqual(self.files(), original)
        self.assertEqual(self.ctx.scope.get_customer_delivery_item("item")["stock_mode"], "static")
        self.assertEqual(self.add("fresh", "dummy-b", "Dummy- B", template="item")["added"], 3)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_history"), [(5,)])

    def test_scopes_are_independent_even_for_identical_values(self):
        self.give(B, Plan.ULTRA)
        other = self.ctx.for_connection(self.connect_test_account(A, "second"))
        self.connect_test_account(B, "third")
        foreign = self.perms.authorize(B, Feature.AUTO_DELIVERY)
        for ctx in (other, foreign):
            ctx.scope.set_customer_delivery_item("*", self.store.put(ctx.user_id, "dummy"))
        for ctx in (self.ctx, other, foreign):
            self.assertEqual(self.add("dummy-same", ctx=ctx)["available"], 1)
            with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
                self.add("dummy-same", ctx=ctx)
        self.assertEqual(self.rows("SELECT COUNT(DISTINCT fingerprint) FROM customer_stock_history"), [(3,)])
        for cid in (None, foreign.scope.connection_id):
            with self.assertRaisesRegex(StockImportError, "stock_scope_changed"):
                self.add("dummy", ctx=self.ctx.for_connection(cid))

    def test_concurrent_import_and_reserve(self):
        barrier = threading.Barrier(6)

        def run(index):
            barrier.wait(timeout=10)
            try:
                if index < 3:
                    self.add("dummy-race")
                    return "ok"
                self.reserve(str(index))
                return "reserved"
            except StockImportError as error:
                return str(error)
            except DeliveryStockEmpty:
                return "empty"

        # Start with an empty pool, so no static fallback is involved.
        self.add("seed")
        asyncio.run(self.delivery.clear_stock(self.ctx, "*"))
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(run, range(6)))
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count("stock_duplicate"), 2)
        if not results.count("reserved"):
            self.reserve("later")
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items"), [("reserved",)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_deliveries"), [(1,)])
        self.assertEqual(len(self.files()), 3)

    def test_concurrent_first_key_only_one_wins(self):
        barrier = threading.Barrier(4)

        def run(_):
            barrier.wait(timeout=10)
            try:
                return self.add("first")["added"]
            except StockImportError as error:
                return str(error)

        with ThreadPoolExecutor(4) as pool:
            self.assertCountEqual(pool.map(run, range(4)), [1] + ["stock_duplicate"] * 3)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_keys"), [(1,)])
        self.assertEqual(len(self.files()), 3)

    def test_issued_unknown_reserved_and_cleared_survive_restart_and_reconnect(self):
        values = ("dummy-sent", "dummy-unknown", "dummy-reserved", "dummy-cleared")
        self.add(*values)
        for status in ("sent", "unknown", "reserved"):
            did, _ = self.reserve(status)
            if status != "reserved":
                self.repo.finish_customer_delivery(did, self.uid, status, connection_id=self.cid)
        self.assertEqual(asyncio.run(self.delivery.clear_stock(self.ctx, "*")), 1)
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        restored = self.connect_test_account(A, "dummy-shop")
        repo = Repository(Database(self.db.path), clock=lambda: self.now)
        ctx = replace(self.ctx, scope=repo.scope(self.uid, restored))
        self.delivery = CustomerDelivery(EncryptedFileSecretStore(self.directory, self.key), repo, perms=PermissionService(repo, self.config), manager=self.delivery_manager(repo))
        for value in values:
            with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
                self.add(value, ctx=ctx)
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items ORDER BY id"),
                         [("sent",), ("unknown",), ("reserved",)])
        self.assertEqual(self.add("dummy-new", ctx=ctx)["available"], 1)

    def test_removed_history_survives_log_retention_and_template_recreation(self):
        self.add("dummy-removed")
        stock_id = self.ctx.scope.customer_delivery_stock_available_ids("*")[0]["id"]
        self.assertTrue(asyncio.run(self.delivery.remove_stock(self.ctx, stock_id)))
        self.ctx.scope.delete_customer_delivery_item("*")
        self.ctx.scope.set_customer_delivery_item("*", self.ref)
        self.repo.prune_operation_logs_batch("2099-01-01")
        with self.assertRaises(sqlite3.IntegrityError), self.db.tx() as c:
            c.execute("DELETE FROM customer_stock_keys")
        with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
            self.add("dummy-removed")
        self.assertEqual(self.add("dummy-new")["available"], 1)

    def test_disabled_and_unverified_connections_cannot_publish(self):
        self.add("dummy-one")
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        with self.assertRaises(DeliveryStockEmpty):
            self.reserve("disabled")
        with self.assertRaisesRegex(StockImportError, "stock_scope_changed"):
            self.add("dummy-next")
        candidate = self.ctx.scope.add_connection("dummy-ref", 3)
        self.ctx.scope.set_connection_status(candidate.id, "active")
        unproved = self.ctx.for_connection(candidate.id)
        unproved.scope.set_customer_delivery_item("*", self.ref)
        with self.assertRaisesRegex(StockImportError, "stock_scope_changed"):
            self.add("dummy-next", ctx=unproved)

    def test_key_rotation_wrong_missing_and_substituted_keys(self):
        self.add("dummy-one")
        new = Fernet.generate_key()
        self.delivery = CustomerDelivery(EncryptedFileSecretStore(self.directory, new), self.repo, perms=self.perms, manager=self.delivery_manager())
        with self.assertRaisesRegex(StockImportError, "stock_key_unavailable"):
            self.add("dummy-one")
        rotating = EncryptedFileSecretStore(self.directory, new + b"," + self.key)
        rotating.reencrypt_all()
        with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
            self.add("dummy-one")
        self.add("dummy-two")
        self.delivery = CustomerDelivery(self.store, self.repo, perms=self.perms, manager=self.delivery_manager())
        with self.assertRaisesRegex(StockImportError, "stock_key_unavailable"):
            self.add("dummy-two")
        self.delivery = CustomerDelivery(rotating, self.repo, perms=self.perms, manager=self.delivery_manager())
        key_ref = self.rows("SELECT key_ref FROM customer_stock_keys")[0][0]
        rotating.delete(key_ref, self.uid)
        with self.assertRaisesRegex(StockImportError, "stock_key_unavailable"):
            self.add("dummy-three")
        with self.db.tx() as c:
            c.execute("UPDATE customer_stock_keys SET key_ref=?", (rotating.put(self.uid, secrets.token_hex(32)),))
        with self.assertRaisesRegex(StockImportError, "stock_key_unavailable"):
            self.add("dummy-one")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_history"), [(2,)])

    def test_file_failure_and_sql_abort_do_not_publish_partial_history(self):
        before = self.files()
        put = self.store.put

        def fail(uid, value):
            if value == "dummy-stop":
                raise OSError("synthetic")
            return put(uid, value)

        with patch.object(self.store, "put", side_effect=fail), self.assertRaises(OSError):
            self.add("dummy-new", "dummy-stop")
        with self.db.tx() as c:
            c.execute("CREATE TRIGGER test_abort AFTER INSERT ON customer_delivery_stock_items "
                      "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add("dummy-new")
        self.assertEqual(self.files(), before)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_keys"), [(0,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_history"), [(0,)])
        self.assertEqual(self.ctx.scope.customer_delivery_stock_summary(), [])

    def test_lost_ack_after_commit_preserves_files_and_duplicate_guard(self):
        original = self.ctx.scope.customer_delivery_stock_add

        def lost_ack(*args):
            original(*args)
            raise OSError("synthetic")

        with patch.object(self.ctx.scope, "customer_delivery_stock_add", side_effect=lost_ack), self.assertRaises(OSError):
            self.add("dummy-new")
        with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
            self.add("dummy-new")
        self.assertEqual(len(self.files()), 3)
        self.reserve("after-retry")

    def test_selection_changed_during_encryption(self):
        other = self.connect_test_account(A, "other")
        original = self.store.put

        def switch(*args):
            self.ctx.scope.set_active_connection(other)
            return original(*args)

        with patch.object(self.store, "put", side_effect=switch), self.assertRaisesRegex(
                StockImportError, "stock_scope_changed"):
            asyncio.run(self.delivery.add_stock(self.ctx, "*", ["dummy"], require_selected=True))
        self.assertEqual(self.ctx.scope.customer_delivery_stock_summary(), [])
        self.assertEqual(len(self.files()), 1)

    def test_http_import_local_only_and_no_plaintext_or_tag_in_outputs(self):
        marker = "dummy-private-" + secrets.token_hex(16)
        token = "123456789:" + secrets.token_urlsafe(32)
        config = replace(self.config, telegram_bot_token=token)
        connections = Mock()
        service = BotService(self.repo, self.perms, self.users, self.lic, connections, config,
                             customer_delivery=self.delivery)

        async def scenario():
            outputs = []
            async with TestClient(TestServer(create_app(config, service))) as client:
                with patch.object(http, "TOKEN", token):
                    headers = {"Authorization": "tma " + http.signed_init_data(A),
                               "Origin": str(client.make_url("/").origin())}
                for cid, entries, expected in ((self.cid, marker + "\r\ndummy-second", 201),
                                                (self.cid, marker + "\r\ndummy-second", 400),
                                                (self.cid, "dummy-extra\n " + marker, 400),
                                                (self.cid + 1, marker, 400), (None, marker, 400)):
                    response = await client.post("/api/delivery/stock/import", headers=headers,
                                                 json={"item_id": "*", "entries": entries, "connection_id": cid})
                    self.assertEqual(response.status, expected)
                    outputs.append(await response.json())
                self.assertIn("отклонён", outputs[2]["message"])
                for route in ("/api/delivery", "/api/export/finance.csv"):
                    response = await client.get(route, headers=headers)
                    self.assertEqual(response.status, 200)
                    outputs.append(await response.text())
            return outputs

        with self.assertLogs("aiohttp.access", level="INFO") as logs:
            output = asyncio.run(scenario())
        self.assertFalse(connections.mock_calls)
        self.assertEqual(self.ctx.scope.customer_delivery_stock_summary()[0]["available"], 2)
        reports = repr((output, logs.output, self.ctx.scope.list_logs()))
        self.assertNotIn(marker, reports)
        for tag, ref in self.rows("SELECT fingerprint,secret_ref FROM customer_stock_history"):
            self.assertNotIn(tag.hex(), reports)
            self.assertNotIn(ref, reports)
        for path in Path(self.tmp.name).rglob("*"):
            if path.is_file():
                self.assertNotIn(marker.encode(), path.read_bytes())


class TestStockUpgrade(StockFixture):
    def setUp(self):
        with tempfile.TemporaryDirectory() as old:
            for source in MIGRATIONS_DIR.glob("*.sql"):
                if source.name < "060":
                    (Path(old) / source.name).write_bytes(source.read_bytes())
            with patch("database.engine.MIGRATIONS_DIR", Path(old)):
                super().setUp()

    def upgrade(self, cid):
        with self.db.tx() as c:
            c.execute("UPDATE customer_delivery_items SET stock_mode='pool'")
            c.executemany(
                "INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,secret_ref,"
                "status,created_at,updated_at) VALUES (?,?,'*',?,?,'t','t')",
                [(self.uid, cid, "legacy-" + status, status) for status in ("available", "reserved", "sent", "unknown")])
        self.assertIn("060_stock_history", self.db.migrate())
        self.assertEqual(self.db.migrate(), [])

    def test_upgrade_quarantines_only_unproved_available_and_holds_import(self):
        self.upgrade(self.cid)
        scope = self.ctx.scope
        self.assertEqual(scope.customer_delivery_stock_unverified(), 4)
        self.assertEqual(scope.customer_delivery_stock_summary()[0],
                         dict(item_id="*", available=0, reserved=1, sent=1, unknown=1, abandoned=0, quarantined=1))
        self.assertEqual(scope.delivery_stock_preview(), {})
        self.assertEqual(scope.customer_delivery_stock_available_ids("*"), [])
        self.assertIsNone(scope.customer_delivery_stock_remove(1))
        self.assertEqual(scope.customer_delivery_stock_clear_available("*"), [])
        with self.assertRaises(DeliveryStockEmpty):
            self.reserve("never")
        with self.assertRaisesRegex(StockImportError, "stock_history_incomplete"):
            self.add("dummy")
        with self.assertRaises(sqlite3.IntegrityError), self.db.tx() as c:
            c.execute("UPDATE customer_delivery_stock_items SET status='reserved' WHERE id=1")
        with self.assertRaises(sqlite3.IntegrityError), self.db.tx() as c:
            c.execute("INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,secret_ref,"
                      "created_at,updated_at) VALUES (?,?,'*','old-writer','t','t')", (self.uid, self.cid))
        other = self.ctx.for_connection(self.connect_test_account(A, "safe"))
        other.scope.set_customer_delivery_item("*", self.ref)
        self.assertEqual(self.add("dummy", ctx=other)["available"], 1)
        self.assertEqual(self.db.integrity_problems(), [])

    def test_unattributed_history_holds_same_seller_only(self):
        self.upgrade(None)
        with self.assertRaisesRegex(StockImportError, "stock_history_incomplete"):
            self.add("dummy")
        self.give(B, Plan.ULTRA)
        self.connect_test_account(B, "safe")
        other = self.perms.authorize(B, Feature.AUTO_DELIVERY)
        other.scope.set_customer_delivery_item("*", self.store.put(other.user_id, "dummy"))
        self.assertEqual(self.add("dummy", ctx=other)["available"], 1)
