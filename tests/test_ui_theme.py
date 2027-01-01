from __future__ import annotations

import unittest

from bot.ui.formatters import format_action_result, format_main_screen, format_screen
from bot.ui.theme import BRAND_LINE, COLORS, DIVIDER


class TestTelegramUi(unittest.TestCase):
    def test_main_screen_uses_real_profile_values(self):
        text = format_main_screen(plan="PRO", is_owner=False, feature_count=7)
        self.assertIn(BRAND_LINE, text)
        self.assertIn("Тариф: PRO", text)
        self.assertIn("Доступных функций: 7", text)
        self.assertNotIn("CYBER PREMIUM", text)
        self.assertNotIn("12 450", text)
        self.assertNotIn("Продажи: 38", text)

    def test_main_screen_handles_unsubscribed_user_without_fake_metrics(self):
        text = format_main_screen(plan=None, is_owner=False, feature_count=0)
        self.assertIn("Подписка не активирована", text)
        self.assertNotIn("Выручка", text)

    def test_owner_gets_owner_console(self):
        text = format_main_screen(plan=None, is_owner=True, feature_count=25)
        self.assertIn("Режим владельца", text)
        self.assertIn("Роль: владелец сервиса", text)

    def test_hub_formatter_preserves_business_copy_and_adds_branding(self):
        text = format_screen("📦 ТОВАРЫ\n━━━━━━━━━━━━━━━━━━\nКарточки и цены.", section="items")
        self.assertIn(BRAND_LINE, text)
        self.assertIn("Мои товары", text)
        self.assertIn("Карточки и цены.", text)
        self.assertEqual(text.count(DIVIDER), 1)
        self.assertNotIn("INVENTORY", text)

    def test_operation_result_gets_shared_brand_header_without_changing_body(self):
        text = format_action_result("✅ Обработано 3 карточки.")
        self.assertIn(BRAND_LINE, text)
        self.assertIn("Результат операции", text)
        self.assertIn("✅ Обработано 3 карточки.", text)

    def test_already_formatted_result_is_not_wrapped_twice(self):
        value = f"{BRAND_LINE}\nALREADY FORMATTED"
        self.assertEqual(format_action_result(value), value)

    def test_palette_has_core_semantic_tokens(self):
        for key in ("background", "surface", "electric_blue", "cyber_cyan", "neon_violet", "success", "warning", "danger"):
            self.assertTrue(COLORS[key].startswith("#"))
            self.assertEqual(len(COLORS[key]), 7)


if __name__ == "__main__":
    unittest.main()


class TestWorkspaceScreens(unittest.TestCase):
    def test_catalog_uses_inventory_workspace_header(self):
        from bot.ui.screens import reply_screen
        value = reply_screen("📦 МОИ ТОВАРЫ · ВСЕ · СТР. 1\nКарточки Playerok\n\n• 01 · Товар\n  100 ₽ · [APPROVED]")
        self.assertIn("Мои товары · каталог Playerok", value)
        self.assertIn("Товар", value)
        self.assertIn("100 ₽", value)

    def test_card_analytics_uses_read_only_analytics_workspace(self):
        from bot.ui.screens import reply_screen
        value = reply_screen("📊 АНАЛИТИКА КАРТОЧЕК\nОБЗОР ПОКАЗАТЕЛЕЙ\n👁 Просмотры суммарно: 12")
        self.assertIn("Аналитика", value)
        self.assertIn("Аналитика карточек · только просмотр", value)
        self.assertIn("👁 Просмотры суммарно: 12", value)

    def test_profit_and_sales_reports_have_distinct_workspaces(self):
        from bot.ui.screens import reply_screen
        sales = reply_screen("📊 Статистика за последние 7 дней\nПродано: 2")
        profit = reply_screen("💰 Финансовый отчёт за последние 30 дней\nЧистая прибыль: 100 ₽")
        self.assertIn("Статистика · продажи Playerok", sales)
        self.assertIn("Прибыль", profit)
        self.assertIn("Чистая прибыль: 100 ₽", profit)


class TestAutomationAndSettingsScreens(unittest.TestCase):
    def test_automation_hub_has_dedicated_workspace(self):
        from bot.ui.screens import reply_screen
        value = reply_screen(
            "🤖 Автоматизация\nЦЕНТР СЦЕНАРИЕВ\n"
            "💬 Автоответы: 🟢 включено · правил: 3\n"
            "Ответ по умолчанию: ⚪ выключено · текст задан"
        )
        self.assertIn("Автоматизации · текущий статус", value)
        self.assertIn("Ответ по умолчанию", value)

    def test_auto_reply_settings_are_branded_even_after_action_note(self):
        from bot.ui.screens import reply_screen
        value = reply_screen("✅ Правило удалено.\n\n💬 Автоответы включены. Правил: 2.")
        self.assertIn("Автоответы", value)
        self.assertIn("Правил: 2", value)

    def test_delivery_templates_get_separate_workspace(self):
        from bot.ui.screens import reply_screen
        value = reply_screen("📦 Автовыдача: после оплаты бот отправит шаблон.\nШаблонов пока нет.")
        self.assertIn("Автовыдача · шаблоны выдачи", value)
        self.assertIn("Шаблонов пока нет.", value)

    def test_scheduled_tasks_get_separate_workspace(self):
        from bot.ui.screens import reply_screen
        value = reply_screen("🤖 Автоматизации — действия по расписанию.\nЗадач пока нет.")
        self.assertIn("Задачи по расписанию", value)
        self.assertIn("Задач пока нет", value)

    def test_profile_accounts_notifications_and_digest_are_classified(self):
        from bot.ui.screens import reply_screen
        samples = (
            ("👤 Профиль\nТариф: PRO", "Профиль · данные и предпочтения"),
            ("🔗 Аккаунты Playerok (1 из 2)", "Аккаунты Playerok · активный аккаунт"),
            ("🔔 Уведомления\nНажмите событие", "Уведомления · события и звук"),
            ("🕒 Часовой пояс отчётов", "Часовой пояс · местное время"),
            ("☀️ Дайджест: выключен", "Дайджест · расписание"),
            ("📭 У вас нет активной подписки", "Подписка · тариф и доступ"),
        )
        for raw, expected in samples:
            with self.subTest(expected=expected):
                self.assertIn(expected, reply_screen(raw))


class TestMenuCopy(unittest.TestCase):
    def test_main_menu_keeps_access_and_callback_targets(self):
        from bot.keyboards.menus import MenuCb, main_markup

        url = "https://example.invalid/miniapp"
        guest = main_markup(frozenset(), has_plan=False, is_owner=False, mini_app_url=url).inline_keyboard
        self.assertEqual(guest[0][0].web_app.url, url)
        self.assertEqual(guest[0][0].style, "primary")
        self.assertEqual(MenuCb.unpack(guest[1][0].callback_data).action, "activate")
        self.assertEqual([MenuCb.unpack(b.callback_data).section for b in guest[-1]], ["help", "feedback"])
        self.assertEqual(len(guest), 3)
        member = main_markup(frozenset(), has_plan=True, is_owner=False).inline_keyboard
        self.assertTrue(all(b.web_app is None for row in member for b in row))
        self.assertFalse({"admin", "items"} & {MenuCb.unpack(b.callback_data).section for row in member for b in row})


    def test_hub_texts_use_plain_separators_and_russian_titles(self):
        from bot.keyboards.menus import HUBS
        for key, hub in HUBS.items():
            with self.subTest(hub=key):
                self.assertNotIn("──────────────", hub.text)
                self.assertNotIn("━━━━━━", hub.text)
                self.assertNotIn("CYBER", hub.text)
                self.assertNotIn("PLAYEROK ASSISTANT", hub.text)
