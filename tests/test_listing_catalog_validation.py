"""Серверная сверка строк Excel с каталогом Playerok перед созданием карточки (P1-09).

Проверяется, что обязательные поля категории, принадлежность способа получения
и актуальность ID опций проверяются на сервере, даже если Excel/UI уже проверял их.
"""
from __future__ import annotations

import unittest

from bot.service import BotService
from core.connections import ClientForbidden, ClientTransientError


class FakeCatalogClient:
    def __init__(self, *, fields=None, obtaining=None, options=None, fail=None):
        self.fields = fields if fields is not None else [
            {"id": "login", "label": "Логин", "type": "ITEM_DATA", "input_type": "INPUT", "required": True},
            {"id": "password", "label": "Пароль", "type": "ITEM_DATA", "input_type": "INPUT", "required": True},
            {"id": "note", "label": "Заметка", "type": "ITEM_DATA", "input_type": "INPUT", "required": False},
        ]
        self.obtaining = obtaining if obtaining is not None else [{"id": "obt-1", "name": "Автовыдача"}]
        self.options = options if options is not None else [
            {"id": "opt-1", "group": "Регион", "label": "RU", "type": "SELECTOR", "field": "region", "value": "RU"},
        ]
        self.fail = fail
        self.calls = []

    def _check(self):
        if self.fail is not None:
            raise self.fail

    async def get_catalog_obtaining_types(self, category_id):
        self._check()
        self.calls.append(("obtaining", category_id))
        return self.obtaining

    async def get_catalog_category(self, category_id):
        self._check()
        self.calls.append(("category", category_id))
        return {"id": category_id, "name": "Категория", "options": self.options}

    async def get_catalog_data_fields(self, category_id, obtaining_id):
        self._check()
        self.calls.append(("fields", category_id, obtaining_id))
        return self.fields


def row(**overrides):
    base = {
        "_excel_row": 2,
        "name": "Товар",
        "price": 100,
        "game_category_id": "cat-1",
        "obtaining_type_id": "obt-1",
        "options": [{"id": "opt-1", "group": "Регион", "label": "RU", "type": "SELECTOR",
                     "field": "region", "value": "RU"}],
        "data_fields": [
            {"id": "login", "label": "Логин", "type": "ITEM_DATA", "input_type": "INPUT",
             "copyable": True, "hidden": False, "required": True, "value": "user1"},
            {"id": "password", "label": "Пароль", "type": "ITEM_DATA", "input_type": "INPUT",
             "copyable": True, "hidden": False, "required": True, "value": "secret"},
        ],
    }
    base.update(overrides)
    return base


class CatalogRowValidationTests(unittest.IsolatedAsyncioTestCase):
    def service(self):
        return object.__new__(BotService)

    async def test_complete_row_passes_and_catalog_is_cached(self):
        client = FakeCatalogClient()
        cache: dict = {}
        problems = await self.service()._catalog_row_problems(client, [row(), row(_excel_row=3)], cache=cache)
        self.assertEqual(problems, [])
        self.assertEqual(len(client.calls), 3)          # одна выборка каталога на пару
        self.assertEqual(len(cache), 1)

    async def test_missing_required_field_names_row_and_field(self):
        broken = row()
        broken["data_fields"] = [broken["data_fields"][0]]      # нет пароля
        problems = await self.service()._catalog_row_problems(FakeCatalogClient(), [broken])
        self.assertEqual(len(problems), 1)
        self.assertIn("строка 2", problems[0])
        self.assertIn("Пароль", problems[0])

    async def test_empty_required_value_is_not_treated_as_filled(self):
        broken = row()
        broken["data_fields"][1]["value"] = "   "
        problems = await self.service()._catalog_row_problems(FakeCatalogClient(), [broken])
        self.assertIn("Пароль", problems[0])

    async def test_option_from_other_category_is_rejected(self):
        broken = row(options=[{"id": "opt-unknown", "group": "Регион", "label": "EU",
                               "type": "SELECTOR", "field": "region", "value": "EU"}])
        problems = await self.service()._catalog_row_problems(FakeCatalogClient(), [broken])
        self.assertIn("параметры категории устарели", problems[0])

    async def test_unknown_data_field_is_rejected(self):
        broken = row()
        broken["data_fields"].append({"id": "legacy", "label": "Старое", "type": "ITEM_DATA",
                                      "input_type": "INPUT", "copyable": True, "hidden": False,
                                      "required": False, "value": "x"})
        problems = await self.service()._catalog_row_problems(FakeCatalogClient(), [broken])
        self.assertIn("неизвестные поля", problems[0])

    async def test_obtaining_type_must_belong_to_category(self):
        client = FakeCatalogClient(obtaining=[{"id": "obt-other", "name": "Другое"}])
        problems = await self.service()._catalog_row_problems(client, [row()])
        self.assertIn("не относится к выбранной категории", problems[0])

    async def test_row_without_category_or_obtaining_is_rejected(self):
        problems = await self.service()._catalog_row_problems(
            FakeCatalogClient(), [row(game_category_id="", obtaining_type_id="")]
        )
        self.assertIn("выберите категорию и способ получения", problems[0])

    async def test_forbidden_catalog_does_not_block_creation(self):
        """403 каталога — ограничение API, а не повод запретить импорт."""
        for error in (ClientForbidden("denied"), ClientTransientError("timeout")):
            with self.subTest(error=type(error).__name__):
                problems = await self.service()._catalog_row_problems(FakeCatalogClient(fail=error), [row()])
                self.assertEqual(problems, [])

    async def test_client_without_catalog_support_is_skipped(self):
        class LegacyClient:
            pass

        problems = await self.service()._catalog_row_problems(LegacyClient(), [row()])
        self.assertEqual(problems, [])

    async def test_error_message_is_bounded_and_mentions_extra_rows(self):
        rows = []
        for index in range(5):
            broken = row(_excel_row=index + 2)
            broken["data_fields"] = []
            rows.append(broken)
        problems = await self.service()._catalog_row_problems(FakeCatalogClient(), rows)
        message = BotService._catalog_problems_message(problems)
        self.assertIn("Проверка каталога Playerok не пройдена", message)
        self.assertIn("и ещё 2", message)
        self.assertLess(len(message), 600)


if __name__ == "__main__":
    unittest.main()
