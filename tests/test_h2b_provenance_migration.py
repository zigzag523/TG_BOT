"""H2b provenance & migration compatibility tests (issue #43, #23/#30/#34).

Pinned base: 089a5af6097334ec773fc60a907aa3d7f963f4ca (draft PR #25).
Synthetic fixtures only; production code and historical DB are not modified.
Two distinct provenance fixtures are kept separate:
- known net=80: raw SDK OUT transaction.value=80 with fee absent;
- ambiguous legacy=80: a DB row price=80/fee NULL migrated from pre-052 state
  with no source evidence; it must stay unknown and must not claim net=80.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import database.engine as engine
from config import Config
from core.permissions import PermissionService
from core.subscriptions import LicenseService
from core.users import UserService
from database.engine import Database
from database.repository import Repository
from modules.profit import net_summary, profit_net_breakdown
from playerok.client import _deal_dict
from playerok.listener import ingest_deal
from tests.base import A, Base


D = Decimal
CENT = D("0.01")


def money(value) -> Decimal:
    return D(str(value)).quantize(CENT)


def raw_sale(key: str, *, item_price: str | None = "99999", net: str | None = "80",
             fee: str | None = None, status: str = "CONFIRMED",
             completed_at: str = "2026-11-30T12:00:00Z") -> dict:
    raw = {
        "id": key,
        "direction": "OUT",
        "status": status,
        "item": {"id": "listing", "name": "Synthetic"},
        "completedAt": completed_at,
    }
    if item_price is not None:
        raw["item"]["price"] = item_price
    if net is not None or fee is not None:
        raw["transaction"] = {}
        if net is not None:
            raw["transaction"]["value"] = net
        if fee is not None:
            raw["transaction"]["fee"] = fee
    return raw


def ingest_fixture(scope, key: str, **kwargs) -> str:
    return ingest_deal(scope, _deal_dict(raw_sale(key, **kwargs)), historical=True)


class H2bProvenanceTests(Base):
    """Adapter -> SQLite -> report provenance cases and default settings."""

    def _insert_ambiguous_legacy(self, scope, key: str, *, price: float = 80.0,
                                 cost: float | None = 30.0) -> int:
        """Simulate an old DB row with no recorded amount provenance."""
        ts = "2026-11-30T12:00:00Z"
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO deals(user_id, connection_id, playerok_deal_id, item_id, item_name, "
                "status, category, price, success_at, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (scope.user_id, scope.connection_id, key, "legacy-item", "Legacy", "CONFIRMED",
                 "success", price, ts, ts, ts),
            )
            deal_id = int(c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
            if cost is not None:
                c.execute(
                    "INSERT INTO profit_records(user_id, deal_id, cost_price, profit, is_default) "
                    "VALUES (?,?,?,?,0)",
                    (scope.user_id, deal_id, float(cost), float(price) - float(cost)),
                )
        return deal_id

    def test_verified_raw_pair_ignores_raw_item_price_and_uses_actual_fee(self):
        # Raw item.price is the current listing price, not the sale amount.
        # Verified transaction value 80 + fee 20 defines gross 100 / net 80.
        scope = self.scope(A)
        self.assertEqual(ingest_fixture(scope, "verified", item_price="120", net="80", fee="20"), "new")
        dto = _deal_dict(raw_sale("verified-dto", item_price="120", net="80", fee="20"))
        self.assertEqual(money(dto["item_price"]), D("100.00"))
        self.assertEqual(money(dto["transaction_fee"]), D("20.00"))
        deal = scope.get_deal_by_playerok_id("verified")
        scope.set_profit(deal.id, 30.0)
        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        for default_rate in (10, 20):
            settings = {"commission_default": default_rate, "withdraw_fee_percent": 10}
            result = profit_net_breakdown(net_summary(rows, settings), settings)
            self.assertEqual(result["actual_fee_count"], 1)
            self.assertEqual(result["estimated_fee_count"], 0)
            self.assertEqual(money(result["revenue_for_net"]), D("100.00"))
            self.assertEqual(money(result["commission"]), D("20.00"))
            self.assertEqual(money(result["revenue_net"]), D("80.00"))
            self.assertEqual(money(result["net_profit"]), D("50.00"))

    def test_raw_item_price_only_cannot_be_recovered_as_sale_amount(self):
        # Only item.price=120 is present, no transaction/deal sale amount.
        # Listing price is not evidence of sale gross or seller net: stay unknown.
        scope = self.scope(A)
        dto = _deal_dict(raw_sale("item-only", item_price="120", net=None, fee=None))
        self.assertIsNone(dto.get("item_price"))
        self.assertNotIn("transaction_fee", dto)
        self.assertEqual(ingest_fixture(scope, "item-only", item_price="120", net=None, fee=None), "new")
        with self.db.tx(write=False) as c:
            row = dict(c.execute("SELECT price, transaction_fee FROM deals WHERE playerok_deal_id='item-only'").fetchone())
        self.assertEqual(row, {"price": None, "transaction_fee": None})
        summary = scope.period_profit_summary("2025-01-01", "2027-01-01")
        self.assertEqual((summary["sales_count"], summary["missing_price"]), (1, 1))
        self.assertEqual(scope.period_profit_rows("2025-01-01", "2027-01-01"), [])
        settlement = scope.all_time_settlement_summary()
        self.assertEqual(settlement, {"fee": None, "net": None, "known_count": 0, "unknown_count": 1})

    def test_known_net_80_from_raw_source_keeps_net_and_ignores_raw_item_price_and_default_fee(self):
        # Raw source proves seller net 80 (transaction.value) even though item.price=120
        # and fee is absent. Gross/fee are unknown; default fee must not discount net again.
        scope = self.scope(A)
        dto = _deal_dict(raw_sale("known-net", item_price="120", net="80", fee=None))
        self.assertEqual(money(dto["item_price"]), D("80.00"))
        self.assertNotIn("transaction_fee", dto)
        self.assertEqual(ingest_fixture(scope, "known-net", item_price="120", net="80", fee=None), "new")
        deal = scope.get_deal_by_playerok_id("known-net")
        scope.set_profit(deal.id, 30.0)
        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        for default_rate in (10, 20):
            settings = {"commission_default": default_rate, "withdraw_fee_percent": 10}
            result = profit_net_breakdown(net_summary(rows, settings), settings)
            self.assertEqual(money(result["revenue_net"]), D("80.00"),
                             f"known net 80 must stay 80 at default {default_rate}%, not 64/72")
            self.assertEqual(money(result["net_profit"]), D("50.00"),
                             f"known net 80 - cost 30 = 50 at default {default_rate}%")
            self.assertEqual(result["estimated_fee_count"], 0,
                             "default fee must not be applied to known seller net")

    def test_ambiguous_legacy_80_without_provenance_stays_unknown(self):
        # DB row price=80, transaction_fee=NULL from legacy data with no source proof.
        # It could be old net, old gross or an import; neither net=80 nor fee=16 is proven.
        scope = self.scope(A)
        self._insert_ambiguous_legacy(scope, "ambiguous", price=80.0, cost=30.0)
        settlement = scope.all_time_settlement_summary()
        self.assertEqual(settlement, {"fee": None, "net": None, "known_count": 0, "unknown_count": 1})
        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        for default_rate in (10, 20):
            settings = {"commission_default": default_rate, "withdraw_fee_percent": 10}
            result = profit_net_breakdown(net_summary(rows, settings), settings)
            self.assertIsNone(result["revenue_net"],
                              f"ambiguous legacy 80 cannot be claimed as net credit at default {default_rate}%")
            self.assertIsNone(result["net_profit"],
                              f"ambiguous legacy 80 cannot produce profit at default {default_rate}%")
            self.assertEqual(result["estimated_fee_count"], 0,
                             "default fee cannot become a fact for ambiguous legacy row")

    def test_legacy_row_is_repaired_only_by_verified_net_fee_pair(self):
        # Ambiguous legacy row is recoverable when a later raw API pair proves fee/net.
        scope = self.scope(A)
        self._insert_ambiguous_legacy(scope, "repair", price=80.0, cost=30.0)
        self.assertEqual(ingest_fixture(scope, "repair", item_price="99999", net="80", fee="20"), "updated")
        with self.db.tx(write=False) as c:
            row = dict(c.execute("SELECT price, transaction_fee FROM deals WHERE playerok_deal_id='repair'").fetchone())
        self.assertEqual((row["price"], row["transaction_fee"]), (100.0, 20.0))
        profit = scope.get_profit(scope.get_deal_by_playerok_id("repair").id)
        self.assertEqual((profit["cost_price"], money(profit["profit"])), (30.0, D("70.00")))
        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        result = net_summary(rows, {"commission_default": 10})
        self.assertEqual((money(result["net_profit"]), money(result["commission"]), result["actual_fee_count"]),
                         (D("50.00"), D("20.00"), 1))
        settlement = scope.all_time_settlement_summary()
        self.assertEqual(settlement, {"fee": 20.0, "net": 80.0, "known_count": 1, "unknown_count": 0})
        # Repeated verified event is idempotent.
        self.assertEqual(ingest_fixture(scope, "repair", item_price="99999", net="80", fee="20"), "duplicate")
        self.assertEqual((scope.get_profit(scope.get_deal_by_playerok_id("repair").id)["profit"]), 70.0)

    def test_default_cost_change_preserves_explicit_legacy_cost_and_profit(self):
        # Backward compatibility: explicit cost on a legacy row is not overwritten
        # by default-cost setting changes.
        scope = self.scope(A)
        self._insert_ambiguous_legacy(scope, "explicit-cost", price=80.0, cost=30.0)
        scope.update_settings({"cost_default": 10})
        scope.apply_item_costs({}, 10)
        self.assertEqual(scope.list_profit(), [{"deal_id": scope.get_deal_by_playerok_id("explicit-cost").id,
                                               "cost_price": 30.0, "profit": 50.0}])
        scope.update_settings({"cost_default": 15})
        done = scope.apply_item_costs({}, 15)
        self.assertEqual(done, 0)
        self.assertEqual(scope.list_profit()[0]["cost_price"], 30.0)
        self.assertEqual(money(scope.list_profit()[0]["profit"]), D("50.00"))

    def test_default_cost_change_does_not_rewrite_legacy_auto_cost_history(self):
        # Effective-dated compatibility: a default-derived cost written for the legacy
        # sale must not silently change from 10 to 15 on a later default change.
        scope = self.scope(A)
        self._insert_ambiguous_legacy(scope, "auto-cost", price=80.0, cost=None)
        scope.update_settings({"cost_default": 10})
        scope.apply_item_costs({}, 10)
        first = scope.list_profit()
        self.assertEqual((first[0]["cost_price"], money(first[0]["profit"])), (10.0, D("70.00")))
        scope.update_settings({"cost_default": 15})
        scope.apply_item_costs({}, 15)
        second = scope.list_profit()
        self.assertEqual((second[0]["cost_price"], money(second[0]["profit"])),
                         (10.0, D("70.00")),
                         "closed history must keep the earlier effective cost/profit")


class H2bMigrationCompatibilityTests(Base):
    """Real pre-052 schema -> migration 052 -> compatibility checks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(shutil.rmtree, self.tmp.name, True)
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        db_path = Path(self.tmp.name) / "legacy.db"
        old_dir = engine.MIGRATIONS_DIR
        pre_dir = Path(self.tmp.name) / "migrations_051"
        pre_dir.mkdir()
        for file in sorted(old_dir.glob("*.sql")):
            if file.name[:3] <= "051":
                shutil.copy(file, pre_dir / file.name)
        engine.MIGRATIONS_DIR = pre_dir
        try:
            self.db = Database(db_path)
            self.db.migrate()
        finally:
            engine.MIGRATIONS_DIR = old_dir
        self.config = Config(db_path=self.db.path, owner_telegram_id=1, license_pepper="p" * 32)
        self.repo = Repository(self.db, clock=lambda: self.now)
        self.perms = PermissionService(self.repo, self.config)
        self.users = UserService(self.repo, self.perms, self.config)
        self.lic = LicenseService(self.repo, self.perms, self.config)
        for tid in (1, A):
            self.users.register(tid)
        uid = self.repo.find_user_by_telegram_id(A).id
        ts = "2026-11-30T12:00:00Z"
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO deals(user_id, playerok_deal_id, item_id, item_name, status, category, "
                "price, success_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (uid, "legacy-old", "i1", "Legacy", "CONFIRMED", "success", 80.0, ts, ts, ts),
            )
            deal_id = int(c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
            c.execute(
                "INSERT INTO profit_records(user_id, deal_id, cost_price, profit, is_default) VALUES (?,?,?,?,0)",
                (uid, deal_id, 30.0, 50.0),
            )
            settings = {
                "commission_default": 20, "cost_default": 10, "cost_by_item": {"i1": 5},
                "sales_sync": {"state": "done"}, "sales_sync_cursor": "root-cursor",
                "sales_sync_scanned": 3,
                "accounts": {
                    "1": {"sales_sync": {"state": "done"}, "sales_sync_cursor": "next",
                          "sales_sync_scanned": 24, "balance": {"available": "5"}},
                    "2": {"stock_auto_pause": True},
                },
            }
            c.execute("INSERT INTO user_settings(user_id, settings_json) VALUES (?,?)",
                      (uid, json.dumps(settings)))
        applied = self.db.migrate()
        self.assertIn("052_deal_transaction_fee", applied)
        self.repo = Repository(self.db, clock=lambda: self.now)
        self.scope = self.repo.scope(uid, self.repo.active_connection_id(uid))
        self.uid = uid

    def test_migration_052_preserves_legacy_amount_cost_and_nonhistory_settings(self):
        with self.db.tx(write=False) as c:
            row = dict(c.execute("SELECT price, transaction_fee FROM deals WHERE playerok_deal_id='legacy-old'").fetchone())
            profit = dict(c.execute("SELECT cost_price, profit, is_default FROM profit_records").fetchone())
            settings = json.loads(c.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (self.uid,)).fetchone()[0])
        self.assertEqual(row, {"price": 80.0, "transaction_fee": None})
        self.assertEqual(profit, {"cost_price": 30.0, "profit": 50.0, "is_default": 0})
        self.assertEqual(settings, {
            "commission_default": 20, "cost_default": 10, "cost_by_item": {"i1": 5},
            "accounts": {"1": {"balance": {"available": "5"}}, "2": {"stock_auto_pause": True}},
        })
        # Ambiguous legacy total is not promoted to verified settlement.
        self.assertEqual(self.scope.all_time_settlement_summary(),
                         {"fee": None, "net": None, "known_count": 0, "unknown_count": 1})
        # Changing default fee must not alter the stored legacy row or make it known.
        for rate in (10, 20):
            self.scope.update_settings({"commission_default": rate})
            self.assertEqual(self.scope.all_time_settlement_summary(),
                             {"fee": None, "net": None, "known_count": 0, "unknown_count": 1})
        with self.db.tx(write=False) as c:
            row_after = dict(c.execute("SELECT price, transaction_fee FROM deals WHERE playerok_deal_id='legacy-old'").fetchone())
        self.assertEqual(row_after, row)

    def test_migration_052_then_verified_sync_repairs_gross_and_preserves_cost(self):
        self.assertEqual(ingest_fixture(self.scope, "legacy-old", item_price="99999", net="80", fee="20"), "updated")
        with self.db.tx(write=False) as c:
            row = dict(c.execute("SELECT price, transaction_fee FROM deals WHERE playerok_deal_id='legacy-old'").fetchone())
        self.assertEqual((row["price"], row["transaction_fee"]), (100.0, 20.0))
        profit = self.scope.get_profit(self.scope.get_deal_by_playerok_id("legacy-old").id)
        self.assertEqual((profit["cost_price"], money(profit["profit"])), (30.0, D("70.00")))
        self.assertEqual(self.scope.all_time_settlement_summary(),
                         {"fee": 20.0, "net": 80.0, "known_count": 1, "unknown_count": 0})
        # Idempotent repeat of the same verified pair.
        self.assertEqual(ingest_fixture(self.scope, "legacy-old", item_price="99999", net="80", fee="20"), "duplicate")
        self.assertEqual(money(self.scope.get_profit(self.scope.get_deal_by_playerok_id("legacy-old").id)["profit"]),
                         D("70.00"))

    def test_migration_052_keeps_explicit_cost_when_default_cost_changes(self):
        self.scope.update_settings({"cost_default": 15})
        done = self.scope.apply_item_costs({"i1": 5}, 15)
        self.assertEqual(done, 0)
        profit = self.scope.list_profit()
        self.assertEqual(len(profit), 1)
        self.assertEqual((profit[0]["cost_price"], money(profit[0]["profit"])), (30.0, D("50.00")))


if __name__ == "__main__":
    import unittest
    unittest.main()
