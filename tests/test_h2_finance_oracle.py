"""Independent H2 financial oracle tests (issue #43, #30/#34).

Base: draft PR #25, commit 089a5af6097334ec773fc60a907aa3d7f963f4ca.
Synthetic fixtures only: local SQLite, no Playerok/Telegram calls, no secrets.
Expected values are computed with Decimal, independently from production formulas.
These tests intentionally do not modify production financial code.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

from database.models import Plan
from modules.profit import net_summary, profit_net_breakdown
from playerok.client import _deal_dict
from playerok.listener import ingest_deal
from tests.base import A, B, Base
from tests.test_bot_service import ServiceBase


D = Decimal
CENT = D("0.01")


def money(value) -> Decimal:
    """Normalize an actual result to 2 decimal places for Decimal comparison."""
    return D(str(value)).quantize(CENT)


def sale_raw(key: str, net: str, fee: str | None, *, status: str = "CONFIRMED",
             updated_at: str | None = None) -> dict:
    raw = {
        "id": key,
        "direction": "OUT",
        "status": status,
        "item": {"id": "listing", "name": "Synthetic item", "price": "99999"},
        "completedAt": "2026-11-30T12:00:00Z",
        "transaction": {"value": net},
    }
    if fee is not None:
        raw["transaction"]["fee"] = fee
    if updated_at is not None:
        raw["updatedAt"] = updated_at
    return raw


def sale_dto(key: str, net: str, fee: str | None, *, status: str = "CONFIRMED",
             updated_at: str | None = None) -> dict:
    return _deal_dict(sale_raw(key, net, fee, status=status, updated_at=updated_at))


class H2FinancialOracleTests(Base):
    """DTO -> SQLite -> period rows -> net/withdrawal/refund/report totals."""

    def test_normal_sale_decimal_oracle_and_separate_withdrawal_estimate(self):
        # Independent oracle: net 80.00 + fee 20.00 = gross 100.00; cost 30.00.
        net_in, fee, cost = D("80.00"), D("20.00"), D("30.00")
        gross = net_in + fee
        net_credit = gross - fee
        expected_profit = net_credit - cost
        withdraw_rate = D("10")
        expected_withdraw = net_credit * withdraw_rate / D("100")
        expected_after = expected_profit - expected_withdraw

        dto = sale_dto("normal", str(net_in), str(fee))
        self.assertEqual(money(dto["item_price"]), gross)
        self.assertEqual(money(dto["transaction_fee"]), fee)
        self.assertEqual(ingest_deal(self.scope(A), dto, historical=True), "new")
        deal = self.scope(A).get_deal_by_playerok_id("normal")
        self.scope(A).set_profit(deal.id, float(cost))

        rows = self.scope(A).period_profit_rows("2025-01-01", "2027-01-01")
        settings = {"commission_default": 20, "withdraw_fee_percent": int(withdraw_rate)}
        result = profit_net_breakdown(net_summary(rows, settings), settings)

        self.assertEqual(result["actual_fee_count"], 1)
        self.assertEqual(result["estimated_fee_count"], 0)
        self.assertEqual(money(result["revenue_for_net"]), gross)
        self.assertEqual(money(result["commission"]), fee)
        self.assertEqual(money(result["revenue_net"]), net_credit)
        self.assertEqual(money(result["cost_for_net"]), cost)
        self.assertEqual(money(result["net_profit"]), expected_profit)
        self.assertEqual(money(result["estimated_withdraw_fee"]), expected_withdraw)
        self.assertEqual(money(result["profit_after_withdrawal_estimate"]), expected_after)
        # Withdrawal is explicitly only an estimate, not actual cash expense.
        self.assertNotEqual(money(result["profit_after_withdrawal_estimate"]), expected_profit)
        settlement = self.scope(A).all_time_settlement_summary()
        self.assertEqual(money(settlement["fee"]), fee)
        self.assertEqual(money(settlement["net"]), net_credit)
        self.assertEqual((settlement["known_count"], settlement["unknown_count"]), (1, 0))

    def test_fee_unknown_with_known_net_80_must_not_double_discount_to_64(self):
        # Raw API gives transaction.value=80 (seller net credit) and no fee.
        # Independent oracle: net credit 80.00 known; fee and gross unknown.
        # If cost 30.00 is known, true result after cost is 80.00 - 30.00 = 50.00,
        # never 80 - 16 = 64 (which would apply a 20% fee to an already-net amount).
        net_credit, cost = D("80.00"), D("30.00")
        expected_profit = net_credit - cost

        dto = sale_dto("nofee", str(net_credit), None)
        self.assertEqual(money(dto["item_price"]), net_credit)
        self.assertNotIn("transaction_fee", dto)
        self.assertEqual(ingest_deal(self.scope(A), dto, historical=True), "new")
        deal = self.scope(A).get_deal_by_playerok_id("nofee")
        self.scope(A).set_profit(deal.id, float(cost))

        rows = self.scope(A).period_profit_rows("2025-01-01", "2027-01-01")
        settings = {"commission_default": 20, "withdraw_fee_percent": 10}
        net = net_summary(rows, settings)
        result = profit_net_breakdown(net, settings)

        self.assertEqual(money(result["revenue_net"]), net_credit,
                         "known net credit 80 must be preserved, not reduced to 64")
        self.assertEqual(money(result["net_profit"]), expected_profit,
                         "known net credit minus known cost is 50, not 34")
        self.assertEqual(result["estimated_fee_count"], 0,
                         "unknown fee must not be estimated from a net credit")

    def test_legacy_net_only_row_is_not_trusted_as_gross_for_estimate(self):
        # Legacy rows before migration 052 stored transaction.value (net) without fee.
        # Oracle for legacy net 80.00 with unknown fee: fee/gross unknown; with cost 30.00
        # the known-net contribution is 50.00 and never 64.00 after a second discount.
        net_credit, cost = D("80.00"), D("30.00")
        expected_profit = net_credit - cost
        scope = self.scope(A)
        scope.record_deal("legacy", "CONFIRMED", price=float(net_credit),
                          success_at="2026-11-30T12:00:00Z", historical=True)
        deal = scope.get_deal_by_playerok_id("legacy")
        scope.set_profit(deal.id, float(cost))

        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        settings = {"commission_default": 20}
        result = profit_net_breakdown(net_summary(rows, settings), settings)

        self.assertEqual(money(result["revenue_net"]), net_credit,
                         "legacy net credit 80 must not become 64")
        self.assertEqual(money(result["net_profit"]), expected_profit,
                         "legacy known net minus cost is 50, not 34")
        self.assertEqual(result["estimated_fee_count"], 0,
                         "legacy net-only row cannot be used as gross for fee estimate")

    def test_verified_fee_repairs_legacy_net_row_preserving_cost(self):
        # Positive migration path: verified net 80 + fee 20 corrects gross to 100.
        cost = D("30.00")
        scope = self.scope(A)
        scope.record_deal("legacy-fix", "CONFIRMED", price=80,
                          success_at="2026-11-30T12:00:00Z", historical=True)
        deal = scope.get_deal_by_playerok_id("legacy-fix")
        scope.set_profit(deal.id, float(cost))
        self.assertEqual(ingest_deal(scope, sale_dto("legacy-fix", "80.00", "20.00"), historical=True), "updated")
        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        settings = {"commission_default": 10}
        result = net_summary(rows, settings)
        self.assertEqual(money(result["revenue_for_net"]), D("100.00"))
        self.assertEqual(money(result["commission"]), D("20.00"))
        self.assertEqual(money(result["revenue_net"]), D("80.00"))
        self.assertEqual(money(result["net_profit"]), D("50.00"))
        self.assertEqual(result["actual_fee_count"], 1)
        self.assertEqual(scope.get_profit(deal.id)["cost_price"], 30.0)

    def test_other_actual_fees_use_actual_amounts_not_default_rate(self):
        # 10%, zero and non-rate 13.37 fee: independent Decimal sums.
        cases = [("ten", D("90.00"), D("10.00")), ("zero", D("100.00"), D("0.00")),
                 ("odd", D("86.63"), D("13.37"))]
        scope = self.scope(A)
        expected_gross = sum((n + f for _, n, f in cases), D("0"))
        expected_fee = sum((f for _, _, f in cases), D("0"))
        expected_net = sum((n for _, n, _ in cases), D("0"))
        expected_cost = D("90.00")
        expected_profit = expected_net - expected_cost
        for key, net_in, fee in cases:
            ingest_deal(scope, sale_dto(key, str(net_in), str(fee)), historical=True)
            deal = scope.get_deal_by_playerok_id(key)
            scope.set_profit(deal.id, 30.0)
        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        settings = {"commission_default": 20, "withdraw_fee_percent": 10}
        result = profit_net_breakdown(net_summary(rows, settings), settings)
        self.assertEqual(result["actual_fee_count"], 3)
        self.assertEqual(result["estimated_fee_count"], 0)
        self.assertEqual(money(result["revenue_for_net"]), expected_gross)
        self.assertEqual(money(result["commission"]), expected_fee)
        self.assertEqual(money(result["revenue_net"]), expected_net)
        self.assertEqual(money(result["cost_for_net"]), expected_cost)
        self.assertEqual(money(result["net_profit"]), expected_profit)

    def test_full_refund_is_separate_and_preserves_gross_before_returns(self):
        # Confirmed 100 gross / 20 fee / 80 net, cost 30, then full ROLLED_BACK.
        # Oracle: gross sales before returns stays 100; net credit stays 80;
        # refund is reported separately at 100; profit before returns is 50.
        scope = self.scope(A)
        ingest_deal(scope, sale_dto("refund", "80.00", "20.00"), historical=True)
        deal = scope.get_deal_by_playerok_id("refund")
        scope.set_profit(deal.id, 30.0)
        refunded = ingest_deal(scope, sale_dto("refund", "0", "0", status="ROLLED_BACK",
                                               updated_at="2026-12-01T10:00:00Z"), historical=True)
        self.assertEqual(refunded, "updated")

        count, amount, missing = scope.period_summary("refund_at", "2025-01-01", "2027-01-01")
        self.assertEqual((count, money(amount), missing), (1, D("100.00"), 0))
        self.assertEqual(scope.all_time_sales_summary()[:2], (1, 100.0))
        settlement = scope.all_time_settlement_summary()
        self.assertEqual(money(settlement["fee"]), D("20.00"))
        self.assertEqual(money(settlement["net"]), D("80.00"))
        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        net = net_summary(rows, {"commission_default": 20})
        self.assertEqual(money(net["net_profit"]), D("50.00"))

    def test_cost_unknown_is_excluded_with_visible_coverage(self):
        # One costed and one uncosted sale: only costed subset enters net profit.
        scope = self.scope(A)
        ingest_deal(scope, sale_dto("costed", "80.00", "20.00"), historical=True)
        ingest_deal(scope, sale_dto("unknown-cost", "80.00", "20.00"), historical=True)
        costed = scope.get_deal_by_playerok_id("costed")
        scope.set_profit(costed.id, 30.0)
        rows = scope.period_profit_rows("2025-01-01", "2027-01-01")
        settings = {"commission_default": 20, "withdraw_fee_percent": 10}
        result = profit_net_breakdown(net_summary(rows, settings), settings)
        self.assertEqual(result["net_count"], 1)
        self.assertEqual(money(result["revenue_for_net"]), D("100.00"))
        self.assertEqual(money(result["cost_for_net"]), D("30.00"))
        self.assertEqual(money(result["commission"]), D("20.00"))
        self.assertEqual(money(result["revenue_net"]), D("80.00"))
        self.assertEqual(money(result["net_profit"]), D("50.00"))
        self.assertEqual(money(result["estimated_withdraw_fee"]), D("8.00"))
        summary = scope.period_profit_summary("2025-01-01", "2027-01-01")
        self.assertEqual((summary["sales_count"], summary["costed_count"], summary["missing_cost"]), (2, 1, 1))
        self.assertEqual(money(summary["gross_profit"]), D("70.00"))

        # Only uncosted sale: no invented profit, breakdown fields stay None.
        fresh = self.scope(B)
        ingest_deal(fresh, sale_dto("only-unknown-cost", "80.00", "20.00"), historical=True)
        only_rows = fresh.period_profit_rows("2025-01-01", "2027-01-01")
        only = profit_net_breakdown(net_summary(only_rows, settings), settings)
        self.assertEqual(only["net_count"], 0)
        self.assertIsNone(only["net_profit"])
        self.assertIsNone(only["revenue_net"])
        self.assertIsNone(only["estimated_withdraw_fee"])

    def test_partial_history_mixed_known_unknown_fee_is_explicit(self):
        # Known fee contributes to verified settlement; unknown fee is counted
        # separately and is never treated as zero or estimated.
        scope = self.scope(A)
        ingest_deal(scope, sale_dto("known", "80.00", "20.00"), historical=True)
        scope.record_deal("unknown", "CONFIRMED", price=80,
                          success_at="2026-11-30T12:00:00Z", historical=True)
        settlement = scope.all_time_settlement_summary()
        self.assertEqual(money(settlement["fee"]), D("20.00"))
        self.assertEqual(money(settlement["net"]), D("80.00"))
        self.assertEqual((settlement["known_count"], settlement["unknown_count"]), (1, 1))
        self.assertEqual(scope.all_time_sales_summary()[:2], (2, 180.0))


class H2ReadMutationTests(ServiceBase):
    """#30: read-only profit/analytics paths must not mutate financial history."""

    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)

    def test_profit_report_read_does_not_create_default_cost_record(self):
        scope = self.scope(A)
        ingest_deal(scope, sale_dto("read-profit", "80.00", "20.00"), historical=True)
        scope.update_settings({"cost_default": 10})
        self.assertEqual(scope.list_profit(), [])
        self.svc.profit_report(A, "month")
        # Oracle: a read command must not write profit_records.
        self.assertEqual(scope.list_profit(), [])

    def test_miniapp_financials_read_does_not_create_default_cost_record(self):
        scope = self.scope(A)
        ingest_deal(scope, sale_dto("read-analytics", "80.00", "20.00"), historical=True)
        scope.update_settings({"cost_default": 10})
        self.assertEqual(scope.list_profit(), [])
        asyncio.run(self.svc.miniapp_financials(A, 30))
        # Oracle: analytics read must not mutate finances.
        self.assertEqual(scope.list_profit(), [])

    def test_cost_changed_later_does_not_rewrite_closed_history(self):
        scope = self.scope(A)
        ingest_deal(scope, sale_dto("history-cost", "80.00", "20.00"), historical=True)
        scope.update_settings({"cost_default": 10})
        self.svc.profit_report(A, "month")
        first = scope.list_profit()
        self.assertEqual(len(first), 1)
        self.assertEqual((first[0]["cost_price"], money(first[0]["profit"])),
                         (10.0, D("90.00")))  # gross 100 - cost 10
        scope.update_settings({"cost_default": 15})
        self.svc.profit_report(A, "month")
        second = scope.list_profit()
        # Oracle: effective-dated cost change must not rewrite the old sale.
        self.assertEqual((second[0]["cost_price"], money(second[0]["profit"])),
                         (10.0, D("90.00")))


if __name__ == "__main__":
    import unittest
    unittest.main()
