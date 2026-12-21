import ast
import random
import sqlite3
import threading
import unittest
from pathlib import Path

from database.models import Plan
from database.repository import (ConnectionConflictError, ConnectionLimitError, DealNotFound)
from sales_stats import SalesStats

from tests.base import A, B, Base


class TestUserDataIsolation(Base):
    def setUp(self):
        super().setUp()
        self.sa, self.sb = self.scope(A), self.scope(B)
        self.sa.record_deal("D-1", "PAID", "Товар A", 100)
        self.sa.record_deal("D-1", "CONFIRMED", "Товар A", 100)
        self.sb.record_deal("D-2", "PAID", "Товар B", 50)
        self.da = self.sa.get_deal_by_playerok_id("D-1")
        self.db_ = self.sb.get_deal_by_playerok_id("D-2")
        self.ta = self.sa.create_task("relist", {"every": 60})
        self.tb = self.sb.create_task("relist", {"every": 10})
        self.sa.set_profit(self.da.id, 40)
        self.ca = self.sa.add_connection("ref-A", 1)
        self.cb = self.sb.add_connection("ref-B", 1)
        self.sa.update_settings({"stats_visible": False, "secret_note": "A"})
        self.sb.update_settings({"stats_visible": True})
        self.sa.claim_event("deal", "E-1")
        self.sa.log("x", "ok", "A-only")

    def test_lists_are_separated(self):
        self.assertEqual([d.playerok_deal_id for d in self.sa.list_deals()], ["D-1"])
        self.assertEqual([d.playerok_deal_id for d in self.sb.list_deals()], ["D-2"])
        self.assertEqual([t.id for t in self.sa.list_tasks()], [self.ta.id])
        self.assertEqual([t.id for t in self.sb.list_tasks()], [self.tb.id])
        self.assertEqual([c.id for c in self.sa.list_connections()], [self.ca.id])
        self.assertEqual([c.id for c in self.sb.list_connections()], [self.cb.id])
        self.assertEqual(self.sb.list_profit(), [])
        self.assertEqual(len(self.sa.list_profit()), 1)
        self.assertEqual(self.sb.get_settings(), {"stats_visible": True})
        self.assertEqual(self.sa.get_settings()["secret_note"], "A")
        self.assertFalse([l for l in self.sb.list_logs() if l["details"] == "A-only"])

    def test_foreign_ids_are_invisible(self):
        self.assertIsNone(self.sb.get_deal(self.da.id))
        self.assertIsNone(self.sb.get_deal_by_playerok_id("D-1"))
        self.assertIsNone(self.sb.get_task(self.ta.id))
        self.assertIsNone(self.sb.get_connection(self.ca.id))
        self.assertIsNone(self.sb.get_profit(self.da.id))

    def test_foreign_ids_cannot_be_modified(self):
        self.assertFalse(self.sb.set_task_enabled(self.ta.id, False))
        self.assertFalse(self.sb.delete_task(self.ta.id))
        self.assertFalse(self.sb.set_connection_status(self.ca.id, "disabled", clear_credentials_ref=True))
        with self.assertRaises(DealNotFound):
            self.sb.set_profit(self.da.id, 1)
        self.assertTrue(self.sa.get_task(self.ta.id).enabled)
        self.assertEqual(self.sa.get_connection(self.ca.id).status, "pending")
        self.assertEqual(self.sa.get_connection(self.ca.id).credentials_ref, "ref-A")
        self.assertEqual(self.sa.get_profit(self.da.id)["cost_price"], 40)

    def test_db_level_foreign_key_blocks_cross_user_profit(self):
        conn = sqlite3.connect(self.db.path)
        conn.execute("PRAGMA foreign_keys = ON")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO profit_records(user_id, deal_id, cost_price, profit) VALUES (?,?,?,?)",
                         (self.sb.user_id, self.da.id, 1, 1))
        conn.close()

    def test_same_external_ids_do_not_collide(self):
        self.assertEqual(self.sb.record_deal("D-1", "PAID", "Другой", 7), "new")
        self.assertEqual(self.sa.get_deal_by_playerok_id("D-1").category, "success")
        self.assertEqual(self.sb.get_deal_by_playerok_id("D-1").category, "active")
        self.assertTrue(self.sb.claim_event("deal", "E-1"))          # у A это событие уже занято
        self.assertFalse(self.sa.claim_event("deal", "E-1"))
        self.assertFalse(self.sb.claim_event("deal", "E-1"))

    def test_settings_merge_and_limits(self):
        self.sa.update_settings({"k": 1})
        self.sa.update_settings({"secret_note": None})
        self.assertNotIn("secret_note", self.sa.get_settings())
        self.assertNotIn("k", self.sb.get_settings())
        with self.assertRaises(ValueError):
            self.sa.update_settings({"big": "x" * 70000})
        with self.assertRaises(ValueError):
            self.sa.update_settings(["not", "dict"])  # type: ignore[arg-type]

    def test_subscriptions_are_separate(self):
        self.give(A, Plan.PRO)
        self.assertEqual(self.sa.current_subscription().plan, Plan.PRO)
        self.assertIsNone(self.sb.current_subscription())
        self.assertEqual(len(self.sb.list_subscriptions()), 0)

    def test_profit_rules(self):
        self.sb.record_deal("D-3", "PAID", "Без цены", None)
        d = self.sb.get_deal_by_playerok_id("D-3")
        with self.assertRaises(ValueError):
            self.sb.set_profit(d.id, 5)                              # цена неизвестна — прибыль не считаем
        self.assertEqual(self.sb.set_profit(self.db_.id, 20), 30)
        self.assertEqual(self.sb.set_profit(self.db_.id, 10), 40)    # обновление, не дубль
        self.assertEqual(len(self.sb.list_profit()), 1)
        with self.assertRaises(ValueError):
            self.sb.set_profit(self.db_.id, -1)

    def test_connection_limit_and_account_uniqueness(self):
        with self.assertRaises(ConnectionLimitError):
            self.sa.add_connection("ref-A2", 1)
        self.sa.set_connection_status(self.ca.id, "active", "acc-1")
        with self.assertRaises(ConnectionConflictError):
            self.sb.set_connection_status(self.cb.id, "active", "acc-1")
        self.assertEqual(self.sb.get_connection(self.cb.id).status, "pending")
        self.sa.set_connection_status(self.ca.id, "disabled", clear_credentials_ref=True)
        self.sb.set_connection_status(self.cb.id, "active", "acc-1")  # после отключения аккаунт свободен
        self.sa.add_connection("ref-A3", 1)                           # отключённое не занимает лимит

    def test_state_machine_matches_sales_stats(self):
        """Правила учёта в БД совпадают с проверенными правилами sales_stats."""
        rnd = random.Random(7)
        statuses = ["PAID", "SENT", "CONFIRMED", "ROLLED_BACK", "FAILED", "PENDING", "WEIRD"]
        stats = SalesStats(Path(self.tmp.name) / "s.json")
        for n in range(60):
            seq = [rnd.choice(statuses) for _ in range(rnd.randint(1, 6))]
            for st in seq:
                expected = stats.record(f"R{n}", "x", 10, st)
                self.assertEqual(self.sb.record_deal(f"R{n}", st, "x", 10), expected, (n, seq, st))
            rec = stats._deals.get(f"R{n}")
            row = self.sb.get_deal_by_playerok_id(f"R{n}")
            self.assertEqual(row.category if row else None, rec["cat"] if rec else None)

    def test_every_user_scope_query_filters_by_user_id(self):
        """Структурная защита: любой SQL в UserScope (и вынесенных миксинах) обязан содержать user_id."""
        scope_files = [Path("database/repository.py")] + sorted(
            Path("database/repositories").glob("scope_*.py"))
        self.assertTrue(scope_files[1:], "миксины UserScope должны лежать в database/repositories/")
        checked = 0
        for path in scope_files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            scope_classes = [n for n in tree.body if isinstance(n, ast.ClassDef)
                             and (n.name == "UserScope" or (n.name.startswith("Scope") and n.name.endswith("Mixin")))]
            for scope_cls in scope_classes:
                for node in ast.walk(scope_cls):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "execute"):
                        arg = node.args[0]
                        self.assertIsInstance(arg, ast.Constant,
                                              f"{path}:{node.lineno}: SQL должен быть литералом")
                        self.assertIn("user_id", arg.value, f"{path}:{node.lineno}: нет user_id в SQL")
                        checked += 1
        self.assertGreater(checked, 100)


class TestConcurrentUsers(Base):
    def run_threads(self, targets):
        errors = []

        def wrap(fn):
            def inner():
                try:
                    fn()
                except Exception as e:  # noqa: BLE001
                    errors.append(repr(e))
            return inner

        threads = [threading.Thread(target=wrap(t)) for t in targets]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])

    def test_parallel_deals_stay_separate(self):
        sa, sb = self.scope(A), self.scope(B)

        def work(scope, prefix):
            def run():
                for i in range(40):
                    scope.record_deal(f"{prefix}{i % 25}", "PAID", "t", 10)
                    scope.record_deal(f"{prefix}{i % 25}", "CONFIRMED", "t", 10)
            return run

        self.run_threads([work(sa, "a"), work(sa, "a"), work(sb, "b"), work(sb, "b"), work(sa, "a"), work(sb, "b")])
        self.assertEqual(sorted({d.playerok_deal_id[0] for d in sa.list_deals()}), ["a"])
        self.assertEqual(sorted({d.playerok_deal_id[0] for d in sb.list_deals()}), ["b"])
        self.assertEqual((len(sa.list_deals()), len(sb.list_deals())), (25, 25))
        self.assertTrue(all(d.category == "success" for d in sa.list_deals() + sb.list_deals()))

    def test_parallel_event_claim_is_exactly_once_per_user(self):
        sa, sb = self.scope(A), self.scope(B)
        wins = {"a": 0, "b": 0}
        lock = threading.Lock()

        def claim(scope, key):
            def run():
                if scope.claim_event("deal", "SAME-ID"):
                    with lock:
                        wins[key] += 1
            return run

        self.run_threads([claim(sa, "a") for _ in range(8)] + [claim(sb, "b") for _ in range(8)])
        self.assertEqual(wins, {"a": 1, "b": 1})

    def test_parallel_settings_updates_do_not_lose_keys(self):
        sa, sb = self.scope(A), self.scope(B)
        self.run_threads([lambda i=i: sa.update_settings({f"k{i}": i}) for i in range(10)]
                         + [lambda: sb.update_settings({"only_b": 1})])
        self.assertEqual(set(sa.get_settings()), {f"k{i}" for i in range(10)})
        self.assertEqual(sb.get_settings(), {"only_b": 1})


if __name__ == "__main__":
    unittest.main()
