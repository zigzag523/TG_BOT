import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

from modules.profit import net_summary
from playerok.client import _deal_dict, PlayerokClient
from playerok.listener import ingest_deal
from tests.base import A, B, Base


def sale(key, net, fee, *, status="CONFIRMED"):
    raw = {"id": key, "direction": "OUT", "status": status,
           "item": {"id": "listing", "name": "Example", "price": 99999},
           "completedAt": "2026-11-30T12:00:00Z",
           "transaction": {"value": net, "fee": fee}}
    return _deal_dict(raw)


class AdapterFeeTests(TestCase):
    def test_gross_from_real_fee_not_listing_or_assumed_rate(self):
        for net, fee, gross in [(319.2, 79.8, 399), (79.2, 19.8, 99),
                                 (90, 10, 100), (100, 0, 100)]:
            dto = sale("one", net, fee)
            self.assertEqual(dto["item_price"], gross)
            self.assertEqual(dto["transaction_fee"], fee)

    def test_missing_sdk_raw_fee_is_not_zero(self):
        tx = SimpleNamespace(value=80, fee=0, raw={"value": 80})
        dto = _deal_dict(SimpleNamespace(id="x", direction="OUT", status="CONFIRMED", transaction=tx))
        self.assertIsNone(dto.get("transaction_fee"))

    def test_details_with_missing_fee_do_not_replace_verified_pair(self):
        dto = sale("one", 80, 20)
        PlayerokClient._apply_deal_details(dto, {"item_price": 80, "transaction_fee": None})
        self.assertEqual((dto["item_price"], dto["transaction_fee"]), (100, 20))


class TransactionReconciliationTests(Base):
    def test_old_sales_corrected_once_preserving_costs_and_other_tenants(self):
        self.connect_test_account(A, "test-a")
        self.connect_test_account(B, "test-b")
        a, b = self.scope(A), self.scope(B)
        old = "2026-11-30T12:00:00Z"
        a.record_deal("historical", "CONFIRMED", price=26382.4, success_at=old)
        b.record_deal("historical", "CONFIRMED", price=42, success_at=old)
        real = a.get_deal_by_playerok_id("historical")
        a.set_profit(real.id, 1000)
        dto = sale("historical", 26382.4, 6595.6)
        self.assertEqual(ingest_deal(a, dto, historical=True), "updated")
        self.assertEqual(ingest_deal(a, dto, historical=True), "duplicate")
        self.assertEqual(a.all_time_sales_summary()[1], 32978)
        self.assertEqual(b.all_time_sales_summary()[1], 42)
        self.assertEqual(a.get_profit(real.id)["profit"], 31978)
        totals = a.all_time_settlement_summary()
        self.assertEqual(totals, {"fee": 6595.6, "net": 26382.4, "known_count": 1, "unknown_count": 0})
        rows = a.period_profit_rows("2025-01-01", "2027-01-01")
        result = net_summary(rows, {"commission_default": 10})
        self.assertAlmostEqual(result["net_profit"], 25382.4)
        self.assertAlmostEqual(result["commission"], 6595.6)
        from io import BytesIO
        import openpyxl
        from modules.excel import build_deals_workbook
        export_rows = a.list_deal_financial_rows("2025-01-01", "2027-01-01")
        with BytesIO(build_deals_workbook(export_rows, {"commission_default": 10},
                                         "2025-01-01", "2027-01-01", "All")) as data:
            wb = openpyxl.load_workbook(data, data_only=True)
            self.assertAlmostEqual(wb["Сделки"]["L2"].value, 6595.6)
            self.assertAlmostEqual(wb["Сделки"]["N2"].value, 25382.4)
            wb.close()

    def test_active_to_confirmed_and_refund_keep_verified_amount(self):
        self.connect_test_account(A, "test-a")
        a = self.scope(A)
        a.record_deal("one", "PAID", price=80)
        ingest_deal(a, sale("one", 80, 20), historical=True)
        ingest_deal(a, sale("one", 0, 0, status="ROLLED_BACK"), historical=True)
        self.assertEqual(a.all_time_sales_summary()[1], 100)
        self.assertEqual(a.all_time_settlement_summary()["fee"], 20)

    def test_unverified_record_is_not_counted_as_zero_fee(self):
        self.connect_test_account(A)
        a = self.scope(A)
        a.record_deal("unknown", "CONFIRMED", price=80)
        self.assertEqual(a.all_time_settlement_summary(),
                         {"fee": None, "net": None, "known_count": 0, "unknown_count": 1})

class FeeMigrationTests(TestCase):
    def test_one_time_backfill_preserves_other_account_data(self):
        migration = (Path(__file__).resolve().parents[1] /
                     "database/migrations/052_deal_transaction_fee.sql").read_text()
        with sqlite3.connect(":memory:") as conn:
            conn.executescript("CREATE TABLE deals (price REAL); CREATE TABLE user_settings (settings_json TEXT);")
            original = {"commission_default": 20, "sales_sync_cursor": "old",
                        "accounts": {"1": {"sales_sync": {"state": "done"}, "sales_sync_cursor": "next",
                                           "sales_sync_scanned": 24, "balance": {"available": "5"}},
                                     "2": {"stock_auto_pause": True}}}
            conn.execute("INSERT INTO user_settings VALUES (?)", (json.dumps(original),))
            conn.execute("INSERT INTO deals VALUES (26382.4)")
            conn.executescript(migration)
            self.assertEqual(json.loads(conn.execute("SELECT settings_json FROM user_settings").fetchone()[0]),
                             {"commission_default": 20, "accounts": {"1": {"balance": {"available": "5"}},
                                                                       "2": {"stock_auto_pause": True}}})
            self.assertEqual(conn.execute("SELECT price, transaction_fee FROM deals").fetchone(),
                             (26382.4, None))
