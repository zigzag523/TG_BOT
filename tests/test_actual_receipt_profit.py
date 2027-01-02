"""A16: read-only exact receipt allocation; no live transport or payment."""
import asyncio
from datetime import timedelta
from decimal import Decimal

from core.permissions import Feature
from core.stock_identity import StockLot
from database.models import Plan
from database.repository import iso
from modules.profit import build_profit_report, net_summary, profit_net_breakdown
from tests.base import A, B
from tests.test_stock_history import StockFixture


class ReceiptProfitTests(StockFixture):
    def receipt(self, deal_id, minor):
        asyncio.run(self.delivery.add_stock(self.ctx, "*", [f"dummy-{deal_id}"],
                                            require_selected=True, lot=StockLot(minor)))
        row, _ = self.reserve(deal_id)
        claim = self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid)
        self.assertTrue(self.repo.finish_customer_delivery(
            row, self.uid, "sent", connection_id=self.cid, expected_attempt=claim["attempts"]))

    def sale(self, deal_id, *, scope=None, item_id="item", fee=20, manual=10):
        scope = scope or self.ctx.scope
        scope.record_deal(deal_id, "CONFIRMED", price=100, transaction_fee=fee,
                          item_id=item_id, success_at=iso(self.now), historical=True)
        if manual is not None:
            sale = scope.get_deal_by_playerok_id(deal_id)
            scope.set_profit(sale.id, manual)

    def period(self, scope=None):
        scope = scope or self.ctx.scope
        start, end = iso(self.now - timedelta(days=1)), iso(self.now + timedelta(days=1))
        summary = scope.period_profit_summary(start, end)
        rows = scope.period_profit_rows(start, end)
        return summary, rows, net_summary(rows, scope.get_settings())

    def test_exact_receipt_overrides_manual_estimate_only_for_read_report(self):
        self.receipt("exact", 3001)
        self.sale("exact")
        summary, rows, net = self.period()
        self.assertEqual(summary["receipt_cost_count"], 1)
        self.assertEqual(summary["estimated_cost_count"], 0)
        self.assertEqual(summary["recorded_cost"], 30.01)
        self.assertEqual(rows[0]["cost_basis"], "receipt")
        self.assertEqual(rows[0]["receipt_minor"], 3001)
        self.assertEqual(Decimal(str(net["net_profit"])), Decimal("49.99"))
        self.assertEqual(net["actual_contribution_count"], 1)
        self.assertEqual(net["actual_contribution"], 49.99)
        self.assertEqual(profit_net_breakdown(net, {})["actual_contribution"], 49.99)
        # No overwrite or duplicated manual+receipt costs.
        row = self.ctx.scope.get_deal_by_playerok_id("exact")
        self.assertEqual(self.ctx.scope.get_profit(row.id)["cost_price"], 10)
        text = build_profit_report(self.ctx.scope, "day", self.now + timedelta(seconds=1))
        self.assertIn("49.99", text)
        self.assertIn("фактической себестоимости склада", text)
        self.assertNotIn(self.ref, text)

    def test_unknown_cost_fee_wrong_item_and_refund_do_not_claim_actual_contribution(self):
        for key, minor, kwargs in [
            ("unknown", None, {}), ("no-fee", 3001, {"fee": None}),
            ("wrong-item", 8000, {"item_id": "different"}), ("refunded", 2500, {}),
            ("free", 0, {"manual": None}),
        ]:
            self.receipt(key, minor)
            self.sale(key, **kwargs)
        self.ctx.scope.record_deal("refunded", "ROLLED_BACK", item_id="item", refund_at=iso(self.now))
        summary, rows, net = self.period()
        self.assertEqual(summary["receipt_cost_count"], 3)
        self.assertEqual(summary["estimated_cost_count"], 2)
        self.assertEqual(summary["nonintact_count"], 1)
        self.assertEqual(net["actual_contribution_count"], 1)
        self.assertEqual(net["actual_contribution"], 80)  # explicitly free known unit, not guessed zero
        self.assertEqual(sum(row["cost_basis"] == "estimate" for row in rows), 2)

    def test_same_deal_id_other_shop_and_seller_never_get_receipt(self):
        self.receipt("same-id", 3001)
        self.sale("same-id")
        other = self.ctx.for_connection(self.connect_test_account(A, "different-shop")).scope
        self.sale("same-id", scope=other)
        self.assertEqual(self.period(other)[0]["receipt_cost_count"], 0)
        self.assertEqual(self.period(other)[2]["actual_contribution"], None)
        self.give(B, Plan.ULTRA)
        other_cid = self.connect_test_account(B, "foreign")
        foreign = self.perms.authorize(B, Feature.PROFIT).for_connection(other_cid).scope
        self.sale("same-id", scope=foreign)
        self.assertEqual(self.period(foreign)[0]["receipt_cost_count"], 0)

    def test_same_verified_account_reconnect_preserves_exact_cost(self):
        self.receipt("reconnect", 3001)
        self.sale("reconnect")
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        replacement = self.connect_test_account(A, "dummy-shop")
        ctx = self.perms.authorize(A, Feature.PROFIT).for_connection(replacement)
        self.assertNotEqual(replacement, self.cid)
        self.assertEqual(self.period(ctx.scope)[2]["actual_contribution"], 49.99)
