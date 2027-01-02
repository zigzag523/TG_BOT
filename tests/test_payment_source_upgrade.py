"""Offline populated upgrade: unproven legacy payment flags are not SLA evidence."""
from pathlib import Path
from unittest.mock import patch

from database.engine import Database, MIGRATIONS_DIR
from database.models import Plan
from modules.deal_deadlines import build_deadline_snapshot
from playerok.listener import ingest_deal
from tests.base import A, B, Base


class PaymentSourceUpgradeTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.PRO)
        self.a = self.scope(A).bind(self.connect_test_account(A, "a-payment-source"))
        self.b = self.scope(B).bind(self.connect_test_account(B, "b-payment-source"))
        # Reconstruct pre-065 schema on a separate SQLite file, using only old SQL.
        old_dir = Path(self.tmp.name) / "pre065"
        old_dir.mkdir()
        for source in MIGRATIONS_DIR.glob("*.sql"):
            if source.stem < "065_":
                (old_dir / source.name).write_bytes(source.read_bytes())
        self.old = Database(Path(self.tmp.name) / "legacy.db")
        with patch("database.engine.MIGRATIONS_DIR", old_dir):
            self.old.migrate()
        # Copy only synthetic fixture identities and connections into the older schema.
        with self.db.tx(write=False) as src, self.old.tx() as dst:
            for table in ("users", "playerok_connections"):
                names = [x[1] for x in dst.execute(f"PRAGMA table_info({table})")]
                selected = ",".join(names)
                rows = src.execute(f"SELECT {selected} FROM {table}").fetchall()
                dst.executemany(f"INSERT INTO {table}({selected}) VALUES ({','.join('?' for _ in names)})",
                                [tuple(row) for row in rows])
            for scope, deal, status, category, success in (
                (self.a, "shared", "PAID", "active", None),
                (self.b, "shared", "PAID", "active", None),
                (self.a, "confirmed", "CONFIRMED", "success", "2026-12-01T11:00:00Z"),
            ):
                dst.execute("INSERT INTO deals(user_id,connection_id,playerok_deal_id,item_name,status,category,price,"
                            "paid_at,paid_at_verified,success_at,created_at,updated_at) VALUES (?,?,?,?,?,?,100,?,1,?,?,?)",
                            (scope.user_id, scope.connection_id, deal, "fixture", status, category,
                             "2026-12-01T08:00:00Z", success, "2026-12-01T12:00:00Z", "2026-12-01T12:00:00Z"))

    def test_legacy_unknown_preserves_dates_and_only_exact_store_reverifies(self):
        from database.repository import Repository
        backup = Database(self.old.backup(Path(self.tmp.name) / "legacy-backup.db"))
        self.assertIn("065_explicit_payment_source", self.old.migrate())
        self.assertEqual(self.old.migrate(), [])
        self.assertEqual(self.old.integrity_problems(), [])
        with backup.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT SUM(paid_at_verified) FROM deals").fetchone()[0], 3)
        repo = Repository(self.old, clock=lambda: self.now)
        a = repo.scope(self.a.user_id, self.a.connection_id)
        b = repo.scope(self.b.user_id, self.b.connection_id)
        for scope in (a,b):
            row = scope.get_deal_by_playerok_id("shared")
            self.assertEqual(row.paid_at, "2026-12-01T08:00:00Z")
            self.assertFalse(row.paid_at_verified)
            self.assertIsNone(row.paid_at_source)
            self.assertEqual(build_deadline_snapshot(scope.deadline_deals(), now=self.now)["unverified_timestamp"], 1)
        self.assertEqual(a.get_deal_by_playerok_id("confirmed").success_at, "2026-12-01T11:00:00Z")
        start,end = "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"
        self.assertEqual(a.period_summary("paid_at", start,end)[0],0)
        self.assertEqual(a.category_summary("active")[3],1)
        rows=a.list_deal_financial_rows(start,end)
        self.assertEqual([r["playerok_deal_id"] for r in rows],["confirmed"])
        self.assertIsNone(rows[0]["paid_at"])
        self.assertEqual(rows[0]["success_at"],"2026-12-01T11:00:00Z")
        # An old writer setting the flag alone cannot recreate evidence.
        with self.old.tx() as c:
            c.execute("UPDATE deals SET paid_at_verified=1 WHERE user_id=? AND playerok_deal_id='shared'", (a.user_id,))
        self.assertFalse(a.get_deal_by_playerok_id("shared").paid_at_verified)
        self.assertFalse(a.deadline_deals()[0]["paid_at_verified"])
        ingest_deal(a, {"id":"shared","direction":"OUT","status":"PAID","paid_at":"2026-12-01T09:00:00Z"})
        self.assertEqual(a.get_deal_by_playerok_id("shared").paid_at_source, "explicit_paid_at")
        self.assertEqual(a.get_deal_by_playerok_id("shared").paid_at, "2026-12-01T09:00:00Z")
        self.assertTrue(a.get_deal_by_playerok_id("shared").paid_at_verified)
        self.assertEqual(a.period_summary("paid_at", start,end)[0],1)
        self.assertEqual(a.category_summary("active")[3],0)
        self.assertFalse(b.get_deal_by_playerok_id("shared").paid_at_verified)
        self.assertEqual(b.get_deal_by_playerok_id("shared").paid_at, "2026-12-01T08:00:00Z")
