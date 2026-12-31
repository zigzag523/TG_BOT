from __future__ import annotations

from database.models import Plan
from modules.profit import commission_rate, net_summary
from tests.base import A, B, Base


class CommissionTests(Base):
    def test_net_profit_per_item_rates(self):
        rows = [{"item_id": "i1", "price": 1000.0, "cost_price": 500.0},    # 20% -> 1000-200-500 = 300
                {"item_id": "i2", "price": 1000.0, "cost_price": 500.0},    # 10% -> 400
                {"item_id": "i3", "price": 1000.0, "cost_price": 500.0},    # ставка не задана
                {"item_id": "i1", "price": 1000.0, "cost_price": None}]     # нет себестоимости — пропуск
        settings = {"commission_by_item": {"i1": 20, "i2": 10}}
        rows = [dict(row, amount_basis="gross") for row in rows]
        self.assertIsNone(net_summary(rows, settings)["net_profit"])  # No historical estimate.
        r = net_summary(rows, settings, estimate_fees=True)
        self.assertEqual((r["net_profit"], r["commission"], r["net_count"], r["no_commission"]), (700.0, 300.0, 2, 1))
        self.assertEqual(net_summary(rows, {**settings, "commission_default": 20}, estimate_fees=True)["no_commission"], 0)

    def test_withdrawal_estimate_uses_post_sale_commission_credit_and_costed_scope(self):
        from modules.profit import profit_net_breakdown
        rows = [
            {"item_id": "a", "price": 1000, "cost_price": 400, "transaction_fee": 200},
            {"item_id": "b", "price": 1000, "cost_price": 500, "transaction_fee": 100},
            {"item_id": "c", "price": 100, "cost_price": None, "transaction_fee": 20},
        ]
        settings = {"commission_default": 20, "withdraw_fee_percent": 10}
        data = profit_net_breakdown(net_summary(rows, settings), settings)
        self.assertEqual(data["actual_fee_count"], 2)
        self.assertEqual(data["estimated_fee_count"], 0)
        self.assertEqual(data["commission"], 300)
        self.assertEqual(data["revenue_net"], 1700)
        self.assertEqual(data["cost_for_net"], 900)
        self.assertEqual(data["net_profit"], 800)
        self.assertEqual(data["estimated_withdraw_fee"], 170)
        self.assertEqual(data["profit_after_withdrawal_estimate"], 630)
        self.assertIsNone(profit_net_breakdown(net_summary([], settings), settings)["net_profit"])
        missing = profit_net_breakdown(net_summary(rows, {}), {})
        self.assertIsNone(missing["estimated_withdraw_fee"])

    def test_invalid_rate_ignored(self):
        self.assertIsNone(commission_rate({"commission_by_item": {"i": 15}}, "i"))

    def test_command_validates_and_is_per_user(self):
        from bot.service import BotService
        self.give(A, Plan.PRO)
        self.give(B, Plan.PRO)
        from core.connections import ConnectionManager
        svc = BotService.__new__(BotService)
        svc.perms, svc.repo = self.perms, self.repo
        self.assertIn("Формат", svc.set_commission(A, "i1 15").text)
        self.assertIn("сохранена", svc.set_commission(A, "i1 20").text)
        self.assertIn("i1: 20%", svc.set_commission(A, "").text)
        self.assertNotIn("i1", svc.set_commission(B, "").text.split("Формат")[0])
        svc.set_commission(A, "del i1")
        self.assertNotIn("i1: 20%", svc.set_commission(A, "").text)


class CommissionReportTests(Base):
    def test_report_shows_net_profit_and_missing_commission(self):
        from modules.profit import build_profit_report
        self.give(A, Plan.PRO)
        ctx = self.perms.authorize_basic(A)
        for i, (item, price) in enumerate((("i1", 1000.0), ("i2", 1000.0))):
            ts = "2026-12-01T10:00:00Z"
            with self.db.tx() as c:
                c.execute("INSERT INTO deals(user_id, playerok_deal_id, item_id, item_name, status, category, price, "
                          "success_at, created_at, updated_at, transaction_fee) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (ctx.user_id, f"d{i}", item, "T", "CONFIRMED", "success", price, ts, ts, ts,
                           200 if i == 0 else None))
            deal = ctx.scope.get_deal_by_playerok_id(f"d{i}")
            ctx.scope.set_profit(deal.id, 500.0)
        ctx.scope.update_settings({"commission_default": 10})
        text = build_profit_report(ctx.scope, "month", self.now)
        self.assertIn("Чистая прибыль: 300", text)          # 1000 - 200 - 500
        self.assertIn("Без подтверждённого зачисления: 1", text)
