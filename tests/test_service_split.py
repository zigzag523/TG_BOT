"""Структурные гарантии разбиения BotService (P1-02).

Вынесение application services не должно менять публичный интерфейс: обработчики,
Mini App и тесты продолжают работать с `BotService` и `bot.service.Reply`.
Тест фиксирует границу и ловит случайное дублирование/потерю методов при переносе.
"""
from __future__ import annotations

import inspect
import re
import unittest
from pathlib import Path

from bot.replies import GENERIC_ERROR, Reply
from bot.service import BotService
from bot.services.account_ops import AccountOpsMixin
from bot.services.analytics_ops import AnalyticsOpsMixin
from bot.services.buyer_ops import BuyerOpsMixin
from bot.services.catalog_ops import CatalogOpsMixin
from bot.services.item_ops import ItemOpsMixin
from bot.services.listing_dialog_ops import ListingDialogMixin
from bot.services.competitor_ops import CompetitorOpsMixin
from bot.services.delivery_ops import DeliveryOpsMixin
from bot.services.notification_ops import NotificationOpsMixin
from bot.services.plugin_ops import PluginOpsMixin
from bot.services.listing_ops import ListingOpsMixin
from bot.services.excel_ops import ExcelOpsMixin

ROOT = Path(__file__).resolve().parent.parent
SERVICE = ROOT / "bot" / "service.py"
EXCEL_OPS = ROOT / "bot" / "services" / "excel_ops.py"
BUYER_OPS = ROOT / "bot" / "services" / "buyer_ops.py"
ANALYTICS_OPS = ROOT / "bot" / "services" / "analytics_ops.py"
CATALOG_OPS = ROOT / "bot" / "services" / "catalog_ops.py"
LISTING_OPS = ROOT / "bot" / "services" / "listing_ops.py"
LISTING_DIALOG_OPS = ROOT / "bot" / "services" / "listing_dialog_ops.py"
PLUGIN_OPS = ROOT / "bot" / "services" / "plugin_ops.py"
DELIVERY_OPS = ROOT / "bot" / "services" / "delivery_ops.py"
ACCOUNT_OPS = ROOT / "bot" / "services" / "account_ops.py"
NOTIFICATION_OPS = ROOT / "bot" / "services" / "notification_ops.py"
ITEM_OPS = ROOT / "bot" / "services" / "item_ops.py"
COMPETITOR_OPS = ROOT / "bot" / "services" / "competitor_ops.py"
SAFE_ERRORS = ROOT / "bot" / "safe_errors.py"
LOGIN_FLOW = ROOT / "bot" / "login_flow.py"

COMPETITOR_METHODS = (
    "competitor_prices_once", "competitor_watch_list", "miniapp_competitor_own_items",
    "miniapp_competitor_save_rule", "_auto_reprice_competitor",
    "_miniapp_competitor_recommendation", "miniapp_seller_intelligence",
)

ITEM_METHODS = (
    "miniapp_items", "miniapp_item_cost_set", "miniapp_relist_preview", "miniapp_relist_run",
    "miniapp_bulk_preview", "miniapp_bulk_confirm", "items_list", "items_favorites",
    "items_organized", "items_recommendations", "edit_item", "bulk_edit_preview",
    "bulk_edit_confirm", "bulk_desc_preview", "relist_preview", "relist_run", "relist_stop",
    "_fetch_all_items", "item_favorite_toggle", "item_metrics_once",
)

NOTIFICATION_METHODS = (
    "miniapp_automations", "miniapp_create_automation", "miniapp_change_automation",
    "miniapp_notification_settings", "miniapp_update_notification_settings",
    "miniapp_send_test_notification", "set_notify", "notify_screen", "_notify_mode",
    "automation_add", "automation_list", "automation_toggle", "automation_delete",
    "digest_set", "feedback_start", "owner_feedback_list", "miniapp_automation_history",
)

ACCOUNT_METHODS = (
    "connect_begin", "connect_input", "connect_status", "disconnect", "accounts",
    "account_switch", "account_off", "account_off_ask", "connections_info",
    "miniapp_check_playerok_connection", "miniapp_switch_connection",
)

DELIVERY_METHODS = (
    "delivery_add", "delivery_del", "delivery_list", "delivery_toggle", "delivery_manual",
    "miniapp_delivery_state", "miniapp_delivery_save_template", "miniapp_delivery_stock_import",
    "miniapp_delivery_stock_clear", "customer_delivery_add", "customer_delivery_list",
    "customer_delivery_toggle", "customer_delivery_remove", "_delivery_settings",
)

PLUGIN_METHODS = (
    "miniapp_plugin_kosell_connect", "miniapp_plugin_yupay_connect",
    "miniapp_plugin_foxreload_connect", "miniapp_plugin_resellcodes_connect",
    "miniapp_plugin_kosell_offline_purchase", "miniapp_plugin_kosell_operation_retry",
    "miniapp_plugin_operations", "miniapp_plugin_disconnect", "_plugin_ctx",
)

LISTING_DIALOG_METHODS = (
    "listing_start", "listing_resume", "listing_input", "listing_confirm", "listing_cancel",
    "listing_add_photo", "listing_photos_done", "listing_copy_start", "listing_copy_pick",
    "listing_bulk_input", "listing_bulk_publish", "listing_bulk_confirm",
    "_listing_bulk_confirm_once",
)

LISTING_METHODS = (
    "miniapp_listing_rules", "miniapp_listing_preview", "miniapp_listing_confirm",
    "miniapp_listing_prepare", "miniapp_listing_template", "miniapp_change_listing_rule",
    "miniapp_excel_listing_confirm", "miniapp_excel_listing_cancel", "_listing_preview",
    "_listing_clone_preview", "_listing_save_payload",
)

CATALOG_METHODS = (
    "miniapp_listing_catalog_games", "miniapp_listing_catalog_categories",
    "miniapp_listing_catalog_options", "miniapp_listing_catalog_data_fields",
    "miniapp_listing_catalog_obtaining", "listing_catalog_start", "listing_catalog_page",
    "listing_catalog_game", "listing_catalog_category", "listing_catalog_option",
    "listing_catalog_obtaining", "_catalog_row_problems", "_listing_catalog_expectations",
)

ANALYTICS_METHODS = (
    "miniapp_analytics", "miniapp_financials", "miniapp_accounts_analytics",
    "miniapp_seller_transactions", "miniapp_seller_account", "items_analytics",
    "_stats", "stats_toggle", "set_stats_visible", "owner_stats",
    "miniapp_item_testimonial_stats",
)

EXCEL_METHODS = (
    "excel_export", "excel_select_reconcile", "excel_select_edit", "excel_write_template",
    "excel_write_template_from_item", "excel_upload_cancel", "excel_process_upload",
    "excel_write_confirm", "excel_write_cancel", "excel_sales_export",
)

BUYER_METHODS = (
    "miniapp_buyers", "miniapp_buyer_profile_update", "miniapp_chats", "miniapp_chat_detail",
    "miniapp_chat_mark_read", "miniapp_chat_mark_all_read", "miniapp_chat_send",
    "miniapp_chat_send_image", "buyer_reply_start", "buyer_send_message", "buyer_confirm",
    "buyer_refund_prepare", "buyer_refund",
)


class ServiceSplitTests(unittest.TestCase):
    def test_public_types_are_importable_from_previous_locations(self):
        from bot import service as service_module

        self.assertIs(service_module.Reply, Reply)
        self.assertIs(service_module.GENERIC_ERROR, GENERIC_ERROR)

    def test_reply_keeps_dataclass_contract(self):
        import dataclasses

        self.assertTrue(dataclasses.is_dataclass(Reply))
        reply = Reply("текст")
        self.assertEqual(reply.text, "текст")
        self.assertEqual(reply.menu, ())
        self.assertEqual(reply.document_name, "export.xlsx")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            reply.text = "другое"  # type: ignore[misc]

    def test_excel_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, ExcelOpsMixin))
        for name in EXCEL_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(ExcelOpsMixin, name))
                self.assertTrue(inspect.iscoroutinefunction(getattr(BotService, name)))
                self.assertNotIn(name, BotService.__dict__)   # нет случайного дубля

    def test_static_helper_keeps_staticmethod_semantics(self):
        # Перенос без декоратора ломал вызов self._excel_parse_created_at(...) (TypeError).
        self.assertIsInstance(ExcelOpsMixin.__dict__["_excel_parse_created_at"], staticmethod)
        self.assertNotIn("_excel_parse_created_at", BotService.__dict__)

    def test_upload_mode_ttl_is_still_visible_to_the_application_service(self):
        self.assertTrue(hasattr(BotService, "EXCEL_UPLOAD_TTL"))
        self.assertGreater(BotService.EXCEL_UPLOAD_TTL.total_seconds(), 0)

    def test_buyer_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, BuyerOpsMixin))
        for name in BUYER_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(BuyerOpsMixin, name))
                self.assertTrue(inspect.iscoroutinefunction(getattr(BotService, name)))
                self.assertNotIn(name, BotService.__dict__)

    def test_dialog_state_type_is_shared_and_keeps_previous_names(self):
        from bot.dialog_state import DIALOG_TTL, DialogState

        self.assertIs(BotService.__dict__.get("_Dialog", DialogState), DialogState)
        self.assertGreater(DIALOG_TTL.total_seconds(), 0)
        state = DialogState("cost", "cost", None, {})
        self.assertEqual((state.kind, state.step), ("cost", "cost"))

    def test_analytics_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, AnalyticsOpsMixin))
        for name in ANALYTICS_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(AnalyticsOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_analytics_keeps_unknown_values_unknown(self):
        # «Нет данных» не превращается в ноль: helper возвращает None для отсутствующих значений.
        from bot.safe_value import safe_metric_int

        self.assertIsNone(safe_metric_int(None))
        self.assertIsNone(safe_metric_int(""))
        self.assertIsNone(safe_metric_int("1.5"))
        self.assertIsNone(safe_metric_int(True))
        self.assertIsNone(safe_metric_int(2 ** 63))
        self.assertEqual(safe_metric_int("12"), 12)
        self.assertEqual(safe_metric_int(-3), 0)

    def test_catalog_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, CatalogOpsMixin))
        for name in CATALOG_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(CatalogOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)
        # Клиент каталога не должен вызываться из модуля напрямую.
        text = CATALOG_OPS.read_text(encoding="utf-8")
        self.assertNotIn("playerok.client", text)
        self.assertNotIn("from bot.service import", text)

    def test_listing_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, ListingOpsMixin))
        for name in LISTING_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(ListingOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_single_cancel_button_is_shared_between_services(self):
        from bot.replies import CANCEL_BUTTONS

        self.assertEqual(CANCEL_BUTTONS, (("❌ Отмена", "m:dlg:cancel:"),))
        self.assertIs(BotService.__dict__.get("_CANCEL", CANCEL_BUTTONS), CANCEL_BUTTONS)

    def test_listing_dialog_is_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, ListingDialogMixin))
        for name in LISTING_DIALOG_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(ListingDialogMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_plugin_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, PluginOpsMixin))
        for name in PLUGIN_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(PluginOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_plugin_service_never_returns_credentials(self):
        text = PLUGIN_OPS.read_text(encoding="utf-8")
        # Ключи/пароли провайдеров не должны попадать в ответ Mini App через этот сервис.
        self.assertNotIn("secret_store.read", text)
        self.assertNotIn("from bot.service import", text)

    def test_delivery_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, DeliveryOpsMixin))
        for name in DELIVERY_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(DeliveryOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_account_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, AccountOpsMixin))
        for name in ACCOUNT_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(AccountOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_login_flow_has_no_persistence(self):
        """Пароль и OTP не должны попадать в БД: login-flow — только память процесса."""
        for path in (LOGIN_FLOW, ACCOUNT_OPS):
            text = path.read_text(encoding="utf-8")
            for forbidden in ("import sqlite3", "update_settings({\"password", "log.info(\"code=",
                              "log.info(\"password=", "print("):
                with self.subTest(module=path.name, forbidden=forbidden):
                    self.assertNotIn(forbidden, text)

    def test_connect_services_share_the_bot_service_log_channel(self):
        # Диагностика и мониторинг опираются на канал bot.service; разбиение кода его не меняет.
        for path in (ACCOUNT_OPS, SAFE_ERRORS):
            with self.subTest(module=path.name):
                self.assertIn('logging.getLogger("bot.service")', path.read_text(encoding="utf-8"))

    def test_notification_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, NotificationOpsMixin))
        for name in NOTIFICATION_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(NotificationOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_notification_modes_are_declared_once(self):
        # Константы режимов переехали в mixin; дубли в BotService разошлись бы.
        for name in ("NOTIFY_KINDS", "NOTIFY_LABELS", "NOTIFY_NEXT"):
            with self.subTest(constant=name):
                self.assertTrue(hasattr(NotificationOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)
        self.assertEqual(set(NotificationOpsMixin.NOTIFY_LABELS), {"sound", "silent", "off"})
        self.assertEqual(NotificationOpsMixin.NOTIFY_NEXT,
                         {"sound": "silent", "silent": "off", "off": "sound"})

    def test_item_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, ItemOpsMixin))
        for name in ITEM_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(ItemOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_platform_limits_are_declared_once(self):
        from bot.services import item_ops

        self.assertEqual((item_ops.ITEMS_PAGE, item_ops.ITEMS_MAX_PAGE), (20, 25))
        self.assertEqual(item_ops.BULK_DESC_MAX, 100)
        self.assertTrue(item_ops.ITEM_STATUS_RE.fullmatch("APPROVED"))
        self.assertIs(BotService.__dict__.get("ITEM_STATUS_RE", item_ops.ITEM_STATUS_RE),
                      item_ops.ITEM_STATUS_RE)
        # Реэкспорт сохранён: остальной код продолжает видеть те же объекты.
        from bot import service as service_module

        self.assertIs(service_module.ITEMS_MAX_PAGE, item_ops.ITEMS_MAX_PAGE)
        self.assertIs(service_module._DESC_MODES, item_ops._DESC_MODES)
        self.assertIs(service_module.BULK_DESC_HELP, item_ops.BULK_DESC_HELP)

    def test_money_formatting_is_shared(self):
        from bot.formatting import fmt_money, fmt_time

        self.assertEqual(fmt_money(1234.5), "1 234.5 ₽")
        self.assertEqual(fmt_money(1000), "1 000 ₽")
        self.assertEqual(fmt_time("2026-12-20T10:00:00Z"), "2026-12-20 10:00:00 UTC")
        self.assertEqual(fmt_time(None), "—")

    def test_competitor_operations_are_inherited_from_the_application_service(self):
        self.assertTrue(issubclass(BotService, CompetitorOpsMixin))
        for name in COMPETITOR_METHODS:
            with self.subTest(method=name):
                self.assertTrue(hasattr(CompetitorOpsMixin, name))
                self.assertNotIn(name, BotService.__dict__)

    def test_price_validator_is_shared_and_rejects_silent_rounding(self):
        from bot.safe_value import exact_positive_price

        self.assertEqual(exact_positive_price("1 250"), 1250)
        self.assertEqual(exact_positive_price("99,0"), 99)
        for value in ("0", "-5", "12.5", "1e12", None, "abc"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    exact_positive_price(value)

    def test_service_module_no_longer_contains_excel_bodies(self):
        text = SERVICE.read_text(encoding="utf-8")
        for name in EXCEL_METHODS:
            with self.subTest(method=name):
                self.assertIsNone(re.search(rf"\bdef {name}\(", text),
                                  f"{name} должен остаться только в bot/services/excel_ops.py")

    def test_application_services_have_no_telegram_or_direct_database_access(self):
        for path in (EXCEL_OPS, BUYER_OPS, ANALYTICS_OPS, CATALOG_OPS, LISTING_OPS,
                     LISTING_DIALOG_OPS, PLUGIN_OPS, DELIVERY_OPS, ACCOUNT_OPS,
                     NOTIFICATION_OPS, ITEM_OPS, COMPETITOR_OPS):
            text = path.read_text(encoding="utf-8")
            for forbidden in ("import aiogram", "from aiogram", "import sqlite3",
                              "playerok.client", "from bot.service import"):
                with self.subTest(module=path.name, forbidden=forbidden):
                    self.assertNotIn(forbidden, text)

    def test_service_module_no_longer_contains_buyer_bodies(self):
        text = SERVICE.read_text(encoding="utf-8")
        for name in BUYER_METHODS:
            with self.subTest(method=name):
                self.assertIsNone(re.search(rf"\bdef {name}\(", text),
                                  f"{name} должен остаться только в bot/services/buyer_ops.py")


if __name__ == "__main__":
    unittest.main()
