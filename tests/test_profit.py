import unittest
from datetime import timedelta

from database.models import Plan
from tests.test_bot_service import ServiceBase
from tests.base import A, B, OWNER


class TestProfitAccounting(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.PRO)
        self.sa = self.scope(A)
        self.sb = self.scope(B)
        self.sa.record_deal(
            "PLAYEROK-SALE-1", "CONFIRMED", "Товар A", 100,
            amount_basis="gross", success_at="2026-12-01T10:00:00Z",
        )
        self.sa.record_deal(
            "PLAYEROK-SALE-2", "CONFIRMED", "Товар без себестоимости", 50,
            amount_basis="gross", success_at="2026-12-01T11:00:00Z",
        )
        self.sb.record_deal(
            "PLAYEROK-SALE-1", "CONFIRMED", "Товар B", 999,
            amount_basis="gross", success_at="2026-12-01T10:00:00Z",
        )

    def test_cost_is_saved_and_updated_by_playerok_deal_id(self):
        first = self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", "30,5")
        self.assertIn("Валовая прибыль: 69.5 ₽", first.text)
        updated = self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", "40")
        self.assertIn("Валовая прибыль: 60 ₽", updated.text)
        deal = self.sa.get_deal_by_playerok_id("PLAYEROK-SALE-1")
        self.assertEqual(self.sa.get_profit(deal.id)["cost_price"], 40)
        self.assertEqual(len(self.sa.list_profit()), 1)

    def test_profit_report_uses_user_timezone_and_period(self):
        self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", "30")
        report = self.svc.profit_report(A, "day")
        self.assertIn("Подтверждённые продажи: 2 на 150 ₽", report.text)
        self.assertIn("Себестоимость указана: 1 из 2", report.text)
        self.assertIn("Валовая прибыль по учтённым сделкам: 70 ₽", report.text)
        self.assertIn("Без себестоимости: 1", report.text)
        self.assertIn("Asia/Bishkek", report.text)
        self.assertIn("profit_week", [item[1] for item in report.menu])

    def test_refund_is_shown_separately_and_not_silently_net_off(self):
        self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", "30")
        self.sa.record_deal("PLAYEROK-SALE-1", "ROLLED_BACK", "Товар A", 100)
        self.now += timedelta(seconds=1)  # период заканчивается после момента возврата
        report = self.svc.profit_report(A, "day").text
        self.assertIn("Валовая прибыль по учтённым сделкам: 70 ₽", report)
        self.assertIn("Сделки с возвратом за период: 1 · сохранённая сумма 100 ₽", report)
        self.assertIn("Фактическая сумма возврата покупателю и возврат комиссии не подтверждены", report)
        self.assertIn("автоматически не вычитаются", report)

    def test_costing_list_contains_only_own_sales_and_ids(self):
        self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", "30")
        text_a = self.svc.profit_sales(A).text
        text_b = self.svc.profit_sales(B).text
        self.assertIn("Товар A", text_a)
        self.assertIn("Товар без себестоимости", text_a)
        self.assertNotIn("Товар без себестоимости", text_b)
        self.assertNotIn("Товар A", text_b)
        self.assertIn("Товар B", text_b)  # у B своя запись, чужие данные не видны
        self.assertIn("999", text_b)

    def test_unknown_or_unconfirmed_deal_cannot_be_costed(self):
        self.assertIn("не найдена", self.svc.set_deal_cost(A, "foreign-id", "1").text)
        self.sa.record_deal("WAITING", "PAID", "Ожидает", 10)
        self.assertIn("только для подтверждённой", self.svc.set_deal_cost(A, "WAITING", "1").text)
        self.sa.record_deal("NO-PRICE", "CONFIRMED", "Без цены", None)
        self.assertIn("неизвестна цена", self.svc.set_deal_cost(A, "NO-PRICE", "1").text)

    def test_invalid_cost_values_rejected(self):
        for value in ("-1", "NaN", "Infinity", "1e1000", "abc", ""):
            result = self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", value)
            self.assertIn("должна быть числом", result.text, value)
        self.assertIn("Валовая прибыль: 100 ₽", self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", "0").text)

    def test_start_plan_cannot_use_profit_or_cost_commands(self):
        # Меняем подписку A с PRO на START через новую тестовую конфигурацию данных.
        self.repo.set_current_plan(self.repo.find_user_by_telegram_id(A).id, Plan.START)
        self.assertIn("🚫", self.svc.profit_report(A, "month").text)
        self.assertIn("🚫", self.svc.profit_sales(A).text)
        self.assertIn("🚫", self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", "1").text)

    def test_month_and_week_reports(self):
        self.svc.set_deal_cost(A, "PLAYEROK-SALE-1", "25")
        self.assertIn("Финансовый отчёт за последние 7 дней", self.svc.profit_report(A, "week").text)
        self.assertIn("Финансовый отчёт за последние 30 дней", self.svc.callback(A, "profit_month").text)

    def test_empty_user_report_is_clear(self):
        self.assertIn("Подтверждённых продаж пока нет", self.svc.profit_sales(OWNER).text)
        self.assertIn("Подтверждённые продажи: 0", self.svc.profit_report(OWNER, "month").text)


if __name__ == "__main__":
    unittest.main()
