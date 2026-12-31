"""Seller-declared cost. Offline Mini App, real SQLite and temporary encrypted files."""
import asyncio
import sqlite3
from dataclasses import replace
from unittest.mock import Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied
from core.stock_identity import StockImportError, StockLot
from tests.base import A, B
from tests.test_miniapp_server import TOKEN, signed_init_data
from tests.test_stock_history import StockFixture


class StockLotTests(StockFixture):
    def setUp(self):
        super().setUp()
        self.config = replace(self.config, telegram_bot_token=TOKEN)
        self.connections = Mock()
        self.service = BotService(self.repo, self.perms, self.users, self.lic, self.connections,
                                  self.config, customer_delivery=self.delivery)

    def publish(self, value, minor=3001, actor=A):
        return asyncio.run(self.service.miniapp_delivery_stock_import(
            actor, "*", value, self.cid, lot=StockLot(minor)))

    def costs(self, cid=None, actor=A):
        return asyncio.run(self.service.miniapp_stock_observed(actor, cid or self.cid))["stock_costs"]

    def test_signed_import_and_report_partial_coverage_no_secrets(self):
        async def scenario():
            async with TestClient(TestServer(create_app(self.config, self.service))) as client:
                headers = {"Authorization": "tma " + signed_init_data(A),
                           "Origin": str(client.make_url("/").origin())}
                outputs = []
                for entries, price, expected in [
                    ("private-a\nprivate-b", "30,01", 201), ("private-c", "0", 201),
                    ("private-d", None, 201), ("private-e", "50.1", 201),
                    ("private-f\nprivate-a", "60", 400), ("private-g", "1.001", 400)
                ]:
                    body = dict(connection_id=self.cid, item_id="*", entries=entries,
                                lot=dict(version=1, currency="RUB", unit_cost=price))
                    response = await client.post("/api/delivery/stock/import", headers=headers, json=body)
                    outputs.append(await response.json())
                    self.assertEqual(response.status, expected, outputs[-1])
                response = await client.get(f"/api/delivery/stock/observed?connection_id={self.cid}", headers=headers)
                outputs.append(await response.json())
                self.assertEqual(outputs[-1]["stock_costs"], [
                    dict(item_id="*", state="available", known=4, unknown=1, known_minor="11012", currency="RUB")])
                return outputs

        with self.assertLogs("aiohttp.access", level="INFO") as logs:
            result = asyncio.run(scenario())
        reports = repr((logs.output, result, self.ctx.scope.list_logs()))
        self.assertNotIn("private-", reports)
        for tag, ref in self.rows("SELECT fingerprint,secret_ref FROM customer_stock_history"):
            self.assertNotIn(tag.hex(), reports)
            self.assertNotIn(ref, reports)
        self.assertEqual(self.rows("SELECT quantity,unit_cost_minor FROM customer_stock_lots ORDER BY id"),
                         [(2, 3001), (1, 0), (1, None), (1, 5010)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_lot_units"), [(5,)])
        self.assertEqual(len(self.files()), 7)
        self.assertFalse(self.connections.mock_calls)

    def test_exact_bounded_cost_contract(self):
        good = dict(version=1, currency="RUB", unit_cost="99999999.99")
        self.assertEqual(StockLot.parse(good).unit_cost_minor, 9999999999)
        for invalid in [None, {}, dict(good, version=True), dict(good, currency="USD"),
                        dict(good, expiry=None), dict(good, variant="*"),
                        *[dict(good, unit_cost=x) for x in (True, 1, 0.1, "", "-1", "1e2", "1.001",
                                                          "100000000", "1\n", "NaN", "١")]]:
            with self.subTest(value=invalid), self.assertRaisesRegex(StockImportError, "invalid_stock_cost"):
                StockLot.parse(invalid)

    def test_revoke_during_encryption_aborts_before_publication(self):
        put = self.store.put

        def block(*args):
            with self.db.tx() as c:
                c.execute("UPDATE users SET status='blocked' WHERE id=?", (self.uid,))
            return put(*args)

        with patch.object(self.store, "put", side_effect=block), self.assertRaises(AccessDenied):
            self.publish("private")
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_lots"), [(0,)])

    def test_operator_denied_read_and_write(self):
        self.ctx.scope.team_member_add(B, "operator")
        self.accept_team_invite(B)
        with self.assertRaises(PermissionError):
            self.publish("private", actor=B)
        with self.assertRaises(PermissionError):
            self.costs(actor=B)

    def test_replacement_during_encryption_rolls_back(self):
        put = self.store.put

        def change(*args):
            self.ctx.scope.set_customer_delivery_item("*", "replacement")
            return put(*args)

        with patch.object(self.store, "put", side_effect=change), self.assertRaisesRegex(
                StockImportError, "stock_scope_changed"):
            self.publish("private")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_history"), [(0,)])
        self.assertEqual(len(self.files()), 1)

    def test_same_template_and_payload_in_other_store_are_independent(self):
        self.publish("same")
        other = self.connect_test_account(A, "other")
        scope = self.ctx.scope
        scope.set_active_connection(other)
        self.ctx.for_connection(other).scope.set_customer_delivery_item("*", self.store.put(self.uid, "template"))
        asyncio.run(self.service.miniapp_delivery_stock_import(A, "*", "same", other, lot=StockLot(900)))
        self.assertEqual(self.costs(other)[0]["known_minor"], "900")
        with self.assertRaises(PermissionError):
            self.costs()
        scope.set_active_connection(self.cid)
        self.assertEqual(self.costs()[0]["known_minor"], "3001")

    def test_reconnect_and_reassignment_never_reprice(self):
        self.publish("private")
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        new = self.connect_test_account(A, "dummy-shop")
        self.assertEqual(self.costs(new)[0]["known_minor"], "3001")
        with self.db.tx() as c:
            c.execute("UPDATE playerok_connections SET playerok_account_id='another' WHERE id=?", (new,))
        self.assertEqual(self.costs(new), [dict(item_id="*", state="unverified", known=0, unknown=1,
                                                known_minor=None, currency="RUB")])

    def test_held_unknown_and_cleanup_never_become_consumption(self):
        self.publish("private-a\nprivate-b\nprivate-c")
        self.publish("private-d", 5000)
        for status in ("sent", "unknown", "reserved"):
            row, _ = self.reserve(status)
            if status != "reserved":
                self.assertTrue(self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid))
                self.assertTrue(self.repo.finish_customer_delivery(row, self.uid, status,
                                                                  connection_id=self.cid, expected_attempt=1))
        self.assertEqual({r["state"]: r["known_minor"] for r in self.costs()},
                         {"reserved": "3001", "unknown": "3001", "available": "5000"})
        self.assertEqual(asyncio.run(self.delivery.clear_stock(self.ctx, "*")), 1)
        self.assertEqual([r["state"] for r in self.costs()], ["reserved", "unknown"])
        self.assertEqual(self.rows("SELECT unit_cost_minor FROM customer_stock_lot_units u "
                                   "JOIN customer_stock_lots l ON l.id=u.lot_id ORDER BY u.history_id"),
                         [(3001,), (3001,), (3001,), (5000,)])
        for sql in ("UPDATE customer_stock_lots SET unit_cost_minor=0", "DELETE FROM customer_stock_lots",
                    "UPDATE customer_stock_lot_units SET lot_id=2", "DELETE FROM customer_stock_lot_units",
                    "INSERT OR REPLACE INTO customer_stock_lot_units VALUES (1,2)"):
            with self.assertRaises(sqlite3.IntegrityError), self.db.tx() as c:
                c.execute(sql)
        self.assertEqual(self.db.integrity_problems(), [])

    def test_mismatched_secret_reference_never_contributes(self):
        self.publish("private")
        with self.db.tx() as c:
            c.execute("UPDATE customer_delivery_stock_items SET secret_ref='unrelated'")
        self.assertEqual(self.costs(), [dict(item_id="*", state="unverified", known=0, unknown=1,
                                            known_minor=None, currency="RUB")])


class StockLotUpgradeTests(StockFixture):
    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from database.engine import MIGRATIONS_DIR

        with TemporaryDirectory() as directory:
            for source in MIGRATIONS_DIR.glob("*.sql"):
                if source.name < "066":
                    (Path(directory) / source.name).write_bytes(source.read_bytes())
            with patch("database.engine.MIGRATIONS_DIR", Path(directory)):
                super().setUp()

    def test_existing_verified_history_remains_unknown_and_unmodified(self):
        # Simulate 065's writer with real encrypted payloads and signed history.
        from core.stock_identity import StockBatch

        batch = StockBatch(self.uid, "dummy-shop", self.ref, True, self.store, ["old-a", "old-b"])
        batch.encrypt()
        verifier, tags = batch.sign(None)
        with self.db.tx() as c:
            c.execute("INSERT INTO customer_stock_keys VALUES (?,'dummy-shop',1,?,?)",
                      (self.uid, batch.new_key_ref, verifier))
            c.execute("UPDATE customer_delivery_items SET stock_mode='pool'")
            for ref, tag, state in zip(batch.refs, tags, ("unknown", "available"), strict=True):
                history = c.execute("INSERT INTO customer_stock_history(user_id,account_id,fingerprint,secret_ref) "
                                    "VALUES (?,'dummy-shop',?,?)", (self.uid, tag, ref)).lastrowid
                c.execute("INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,"
                          "secret_ref,history_id,status,created_at,updated_at) VALUES (?,?,'*',?,?,?,'t','t')",
                          (self.uid, self.cid, ref, history, state))
        before = self.rows("SELECT * FROM customer_delivery_stock_items ORDER BY id")
        self.assertIn("066_stock_lots", self.db.migrate())
        self.assertEqual(self.db.migrate(), [])
        self.assertEqual(self.rows("SELECT * FROM customer_delivery_stock_items ORDER BY id"), [row + (0, 0) for row in before])
        self.assertEqual(self.rows("SELECT * FROM customer_stock_lots"), [])
        with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
            self.add("old-a")
        self.add("new")
        result = self.ctx.scope.customer_delivery_stock_observed("a", "b", "dummy-shop")
        self.assertEqual([(r["state"], r["known_minor"], r["unknown"]) for r in result["stock_costs"]],
                         [("available", None, 2), ("unknown", None, 1)])
        self.assertEqual(self.db.integrity_problems(), [])
