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
from bot.services.excel_ops import ExcelOpsMixin

ROOT = Path(__file__).resolve().parent.parent
SERVICE = ROOT / "bot" / "service.py"
EXCEL_OPS = ROOT / "bot" / "services" / "excel_ops.py"

EXCEL_METHODS = (
    "excel_export", "excel_select_reconcile", "excel_select_edit", "excel_write_template",
    "excel_write_template_from_item", "excel_upload_cancel", "excel_process_upload",
    "excel_write_confirm", "excel_write_cancel", "excel_sales_export",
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

    def test_service_module_no_longer_contains_excel_bodies(self):
        text = SERVICE.read_text(encoding="utf-8")
        for name in EXCEL_METHODS:
            with self.subTest(method=name):
                self.assertIsNone(re.search(rf"\bdef {name}\(", text),
                                  f"{name} должен остаться только в bot/services/excel_ops.py")

    def test_excel_module_has_no_telegram_or_database_write_access(self):
        text = EXCEL_OPS.read_text(encoding="utf-8")
        for forbidden in ("import aiogram", "from aiogram", "import sqlite3", "playerok.client"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
