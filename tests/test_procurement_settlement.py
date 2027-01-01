"""Local synthetic fixtures. No supplier, credential or payment transport."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
from threading import Barrier

from database.engine import Database
from database.procurement_settlement import (
    Conflict, InsufficientFunds, Outcome, Purchase, PurchaseLedger, Result, VerifiedProof,
)
from tests.base import A, B, Base


class Settlement(Base):
    def setUp(self):
        super().setUp()
        self.cid = self.connect_test_account(A, "a")
        self.connect_test_account(B, "b")
        self.p = Purchase("op1", self.scope(A).user_id, "a", "deal", "e"*64, 700, "RUB")
        self.q = replace(self.p, purchase_id="op2", user_id=self.scope(B).user_id, account_id="b")
        self.proofs = {}
        self.restart()
        self.fund(self.p)

    def restart(self):
        db = Database(self.db.path)
        db.migrate()
        self.ledger = PurchaseLedger(db, lambda c, key: self.proofs.get(key))

    def fund(self, p):
        with self.db.tx() as c:
            c.execute("INSERT INTO procurement_accounts VALUES (?,'RUB','fixture')", (p.user_id,))
            c.execute("INSERT INTO procurement_entries(user_id,currency,kind,amount_minor,evidence_ref) "
                      "VALUES (?,'RUB','credit',1000,?)", (p.user_id, 'fixture-' + p.account_id))

    def settle(self, outcome, ref="receipt"):
        self.proofs[ref] = VerifiedProof(self.p, ref, outcome)
        return self.ledger.reconcile(self.p, ref)

    def check(self, free, held, spent, actor=A):
        view = self.scope(actor).procurement_balance()
        self.assertEqual((view["available_minor"], view["reserved_minor"], view["spent_minor"]),
                         (free, held, spent))
        return [r["kind"] for r in view["history"]]

    def test_restart_unknown_and_final(self):
        self.assertIsNone(self.ledger.status(self.p))
        expected = Result("UNKNOWN", False, 0)
        self.assertEqual(self.ledger.reserve(self.p), (expected, True))
        self.restart()
        self.assertEqual(self.ledger.status(self.p), expected)
        self.assertEqual(self.ledger.reserve(self.p), (expected, False))
        self.assertEqual(self.ledger.reconcile(self.p, "missing"), expected)
        self.check(300, 700, 0)
        self.assertEqual(self.settle(Outcome.SUCCESS), Result("SUCCESS", False, 0))
        self.proofs.clear()
        self.restart()
        self.assertEqual(self.ledger.reconcile(self.p, "receipt").status, "SUCCESS")
        self.assertEqual(self.ledger.reserve(self.p), (Result("SUCCESS", False, 0), False))
        self.assertEqual(self.check(300, 0, 700), ["capture", "hold", "credit"])
        with self.assertRaises(Conflict):
            self.settle(Outcome.DECLINED, "conflict")

    def test_monetary_fences_use_full_synchronous_on_the_write_connection(self):
        seen = []
        def check_pragma(c):
            seen.append(c.execute("PRAGMA synchronous").fetchone()[0])
        self.ledger.reserve(self.p, guard=check_pragma)
        self.proofs["receipt"] = VerifiedProof(self.p, "receipt", Outcome.SUCCESS)
        def lookup(c, key):
            check_pragma(c)
            return self.proofs.get(key)
        self.ledger.lookup = lookup
        self.assertEqual(self.ledger.reconcile(self.p, "receipt").status, "SUCCESS")
        self.assertEqual(seen, [2, 2])
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("PRAGMA synchronous").fetchone()[0],1)

    def test_verified_actual_capture_returns_unused_hold_and_refunds_exact_cost(self):
        self.ledger.reserve(self.p)
        self.proofs["receipt"] = VerifiedProof(self.p, "receipt", Outcome.SUCCESS, 550)
        self.assertEqual(self.ledger.reconcile(self.p,"receipt"), Result("SUCCESS",False,0))
        self.check(450,0,550)
        self.assertEqual(self.settle(Outcome.BUYER_REVERSED,"sale"), Result("SUCCESS",True,550))
        self.restart()
        self.assertEqual(self.ledger.reconcile(self.p,"receipt"), Result("SUCCESS",True,550))
        for actual in (None,700,549,0,True):
            self.proofs["bad"] = VerifiedProof(self.p,"bad",Outcome.REFUNDED,actual)
            with self.assertRaises(Conflict):
                self.ledger.reconcile(self.p,"bad")
        self.check(450,0,550)
        self.proofs["refund"] = VerifiedProof(self.p,"refund",Outcome.REFUNDED,550)
        self.assertEqual(self.ledger.reconcile(self.p,"refund"),Result("REFUNDED",True,0))
        self.check(1000,0,0)
        self.restart()
        self.assertEqual(self.ledger.reconcile(self.p,"refund"),Result("REFUNDED",True,0))
        self.check(1000,0,0)

    def test_invalid_actual_capture_never_consumes_hold(self):
        self.ledger.reserve(self.p)
        for actual in (701,0,-1,True,1.5):
            self.proofs["bad"] = VerifiedProof(self.p,"bad",Outcome.SUCCESS,actual)
            with self.assertRaises(Conflict):
                self.ledger.reconcile(self.p,"bad")
        self.check(300,700,0)

    def test_exact_terms_and_no_alternate_attempt(self):
        for amount in (0, -1, 1.0, True, 2**53):
            with self.assertRaises(ValueError):
                self.ledger.reserve(replace(self.p, amount_minor=amount))
        with self.assertRaises(ValueError):
            self.ledger.reserve(replace(self.p, currency="USD"))
        self.ledger.reserve(self.p)
        for delta in (dict(fingerprint="d"*64), dict(amount_minor=1), dict(account_id="b"),
                      dict(deal_id="another"), dict(purchase_id="retry"), dict(user_id=self.q.user_id)):
            changed = replace(self.p, **delta)
            with self.assertRaises(Conflict):
                self.ledger.reserve(changed)
            self.proofs["bad"] = VerifiedProof(changed, "bad", Outcome.DECLINED)
            with self.assertRaises(Conflict):
                self.ledger.reconcile(self.p, "bad")
        for bad in ({"success": True}, VerifiedProof(self.p, "bad", "SUCCESS"),
                    VerifiedProof(self.p, "other", Outcome.SUCCESS)):
            self.proofs["bad"] = bad
            with self.assertRaises(Conflict):
                self.ledger.reconcile(self.p, "bad")
        self.check(300, 700, 0)

    def test_insufficient_and_tenants(self):
        with self.assertRaises(InsufficientFunds):
            self.ledger.reserve(self.q)
        with self.assertRaises(InsufficientFunds):
            self.ledger.reserve(replace(self.p, amount_minor=1001))
        with self.assertRaises(PermissionError):
            self.ledger.reserve(replace(self.p, account_id="b"))
        self.fund(self.q)
        self.ledger.reserve(self.p)
        self.ledger.reserve(self.q)
        self.settle(Outcome.DECLINED)
        self.proofs["receipt"] = VerifiedProof(self.q, "receipt", Outcome.DECLINED)
        with self.assertRaises(Conflict):
            self.ledger.reconcile(self.q, "receipt")
        self.check(300, 700, 0, B)
        self.check(1000, 0, 0)
        with self.assertRaises(Conflict):
            self.settle(Outcome.SUCCESS, "late")

    def test_reversal_before_success_then_supplier_refund(self):
        self.ledger.reserve(self.p)
        self.assertEqual(self.settle(Outcome.BUYER_REVERSED, "sale"), Result("UNKNOWN", True, 0))
        self.restart()
        self.check(300, 700, 0)
        self.assertEqual(self.settle(Outcome.SUCCESS), Result("SUCCESS", True, 700))
        self.check(300, 0, 700)
        self.assertEqual(self.settle(Outcome.REFUNDED, "refund"), Result("REFUNDED", True, 0))
        self.restart()
        self.assertEqual(self.ledger.reconcile(self.p, "refund").status, "REFUNDED")
        with self.assertRaises(Conflict):
            self.settle(Outcome.REFUNDED, "again")
        self.assertEqual(self.check(1000, 0, 0), ["refund", "capture", "hold", "credit"])

    def test_reversal_after_capture_is_loss_not_another_debit(self):
        self.ledger.reserve(self.p)
        self.settle(Outcome.SUCCESS)
        for _ in range(2):
            self.assertEqual(self.settle(Outcome.BUYER_REVERSED, "sale").loss_minor, 700)
        self.check(300, 0, 700)

    def test_refund_without_capture_only_releases(self):
        self.ledger.reserve(self.p)
        self.settle(Outcome.REFUNDED)
        self.assertEqual(self.check(1000, 0, 0), ["release", "hold", "credit"])
        with self.assertRaises(Conflict):
            self.settle(Outcome.SUCCESS, "late")

    @staticmethod
    def race(fn, *args):
        barrier = Barrier(len(args))

        def run(arg):
            barrier.wait(timeout=5)
            try:
                return fn(arg)
            except (Conflict, InsufficientFunds) as error:
                return type(error)

        with ThreadPoolExecutor(max_workers=len(args)) as pool:
            return list(pool.map(run, args))

    def test_racing_shops_cannot_overspend(self):
        self.connect_test_account(A, "a2")
        other = replace(self.p, account_id="a2", purchase_id="different")
        results = self.race(self.ledger.reserve, self.p, other)
        self.assertEqual(results.count(InsufficientFunds), 1)
        self.check(300, 700, 0)

    def test_concurrent_same_purchase_and_conflicting_finals(self):
        results = self.race(self.ledger.reserve, *([self.p]*5))
        self.assertEqual(sum(created for _, created in results), 1)
        results = self.race(lambda o: self.settle(o, o.value), Outcome.SUCCESS, Outcome.DECLINED)
        self.assertEqual(results.count(Conflict), 1)
        expected = (1000, 0, 0) if results[0] is Conflict else (300, 0, 700)
        self.check(*expected)

    def test_crash_rollback_and_immutable_evidence(self):
        self.ledger.reserve(self.p)
        with self.db.tx() as c:
            c.execute("CREATE TRIGGER fail BEFORE INSERT ON procurement_proofs "
                      "BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.settle(Outcome.SUCCESS)
        self.restart()
        self.check(300, 700, 0)
        with self.db.tx() as c:
            c.execute("DROP TRIGGER fail")
        self.settle(Outcome.SUCCESS)
        for table in ("procurement_purchases", "procurement_proofs"):
            for sql in (f"UPDATE {table} SET purchase_id='new'", f"DELETE FROM {table}",
                        f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}"):
                with self.assertRaises(sqlite3.IntegrityError), self.db.tx() as c:
                    c.execute(sql)
        self.check(300, 0, 700)

    def test_concurrent_exact_proof_after_disconnect(self):
        self.ledger.reserve(self.p)
        self.scope(A).set_connection_status(self.cid, "disabled")
        self.proofs["receipt"] = VerifiedProof(self.p, "receipt", Outcome.SUCCESS)
        results = self.race(lambda ref: self.ledger.reconcile(self.p, ref), *(["receipt"]*4))
        self.assertEqual(results, [Result("SUCCESS", False, 0)]*4)
        self.restart()
        self.assertEqual(self.ledger.status(self.p), results[0])
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_entries WHERE kind='capture'").fetchone()[0], 1)
