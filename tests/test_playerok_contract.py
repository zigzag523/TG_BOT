"""Contract-тесты Playerok на обезличенных фикстурах (P1-06).

Идея: адаптер обязан переводить реальные формы ответов Playerok в стабильные DTO, а ошибки —
в типы менеджера. Фикстуры лежат в `tests/fixtures/playerok/*.json` и содержат только
структуру (никаких токенов, ID аккаунтов, текстов отзывов, cookie).

Дополнительно тест-«контракт» проверяет правило проекта: каждый метод порта реализован
и в клиенте, и в mock, и упомянут хотя бы в одном тесте. Иначе новый метод Playerok мог бы
появиться без mock-режима и без регрессионной проверки.
"""
from __future__ import annotations

import inspect
import json
import re
import unittest
from pathlib import Path

import httpx

from core.connections import (ClientAuthError, ClientForbidden, ClientItemNotFound, ClientNotSent,
                              ClientRateLimited, ClientTransientError, ClientValidationError)
from playerok import client as client_module
from playerok.client import PlayerokClient
from playerok.mock import MockPlayerokClient, MockPlayerokStore
from playerok.ports import PlayerokReadPort, PlayerokWritePort

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "playerok"
TESTS_DIR = Path(__file__).resolve().parent


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def fake_http_error(status_code: int, name: str = "") -> Exception:
    """Минимальная замена httpx/PlayerokAPI исключения: только код и имя типа.

    Каждый вызов создаёт отдельный класс: имя типа — часть контракта `_translate`,
    поэтому переиспользовать один класс нельзя (иначе 403 «превратился» бы в 401).
    """
    error_class = type(name or f"HttpError{status_code}", (Exception,), {"status_code": status_code})
    return error_class(f"HTTP {status_code}")


class BalanceContractTests(unittest.TestCase):
    def setUp(self):
        self.data = load("balance_variants.json")
        self.aliases = client_module._BALANCE_ALIASES

    def field(self, payload, key):
        return client_module._balance_field(payload, self.aliases[key])

    def test_full_payload_maps_every_field(self):
        payload = self.data["full"]
        self.assertEqual(self.field(payload, "value"), "1250.00")
        self.assertEqual(self.field(payload, "available"), "1000.00")
        self.assertEqual(self.field(payload, "frozen"), "250.00")
        self.assertEqual(self.field(payload, "withdrawable"), "900.00")
        self.assertEqual(self.field(payload, "pending_income"), "50.00")

    def test_absent_frozen_is_unknown_not_zero(self):
        payload = self.data["without_frozen"]
        self.assertIsNone(self.field(payload, "frozen"))
        self.assertIsNone(self.field(payload, "pending_income"))
        self.assertEqual(self.field(payload, "available"), "1000.00")

    def test_explicit_zero_stays_zero(self):
        payload = self.data["explicit_zero"]
        self.assertEqual(self.field(payload, "frozen"), "0.00")
        self.assertEqual(self.field(payload, "value"), "0.00")

    def test_alias_payloads_are_recognized(self):
        payload = self.data["aliases"]
        self.assertEqual(self.field(payload, "value"), "10.00")
        self.assertEqual(self.field(payload, "available"), "8.00")
        self.assertEqual(self.field(payload, "frozen"), "2.00")
        self.assertEqual(self.field(payload, "withdrawable"), "7.00")

    def test_empty_payload_returns_none_for_everything(self):
        for key in self.aliases:
            with self.subTest(field=key):
                self.assertIsNone(self.field(self.data["empty"], key))

    def test_raw_payload_is_preferred_over_normalized_object(self):
        class Balance:
            frozen = 0.0          # SDK нормализует отсутствие в 0.0
            raw = {"available": "5.00"}

        self.assertIsNone(client_module._balance_field(Balance(), self.aliases["frozen"]))
        self.assertEqual(client_module._balance_field(Balance(), self.aliases["available"]), "5.00")


class DealContractTests(unittest.TestCase):
    def setUp(self):
        self.data = load("deal_variants.json")

    def test_paid_deal_keeps_status_and_transaction_price(self):
        deal = client_module._deal_dict(self.data["paid_out"])
        self.assertEqual(deal["status"], "PAID")
        self.assertEqual(deal["direction"], "OUT")
        # Сумма сделки важнее текущей цены карточки (999).
        self.assertEqual(deal["item_price"], 100)
        self.assertEqual(deal["buyer_username"], "buyer")     # @ снят
        self.assertEqual(deal["buyer_name"], "Покупатель")
        self.assertEqual(deal["chat_id"], "chat-1")

    def test_confirmed_deal_uses_deal_price_and_full_name(self):
        deal = client_module._deal_dict(self.data["confirmed_out"])
        self.assertEqual(deal["status"], "CONFIRMED")
        self.assertEqual(deal["item_price"], 250)
        self.assertEqual(deal["buyer_name"], "Имя Фамилия")
        self.assertIsNone(deal["buyer_username"])

    def test_rolled_back_deal_reports_refund_time(self):
        deal = client_module._deal_dict(self.data["rolled_back"])
        self.assertEqual(deal["status"], "ROLLED_BACK")
        self.assertEqual(deal["refund_at"], "2026-12-03T09:30:00Z")

    def test_missing_amount_stays_unknown(self):
        deal = client_module._deal_dict(self.data["without_amount"])
        self.assertIsNone(deal["item_price"])       # не подменяем ценой карточки (777)

    def test_none_deal_is_none(self):
        self.assertIsNone(client_module._deal_dict(None))


class ItemContractTests(unittest.TestCase):
    def setUp(self):
        self.data = load("item_variants.json")

    def test_counters_and_dates_are_normalized(self):
        item = client_module._item_dict(self.data["approved_with_counters"])
        self.assertEqual(item["id"], "item-1")
        self.assertEqual(item["views_counter"], 12)
        self.assertEqual(item["deals_counter"], 3)
        self.assertEqual(item["approval_date"], "2026-12-01T07:00:00Z")   # +03:00 -> UTC
        self.assertEqual(item["priority"], "HIGH")
        self.assertTrue(item["is_mine"])
        self.assertEqual(item["owner_id"], "seller-1")

    def test_absent_counters_are_none(self):
        item = client_module._item_dict(self.data["expired_without_counters"])
        self.assertIsNone(item["views_counter"])
        self.assertIsNone(item["deals_counter"])
        self.assertIsNone(item["approval_date"])

    def test_unknown_status_is_not_guessed(self):
        item = client_module._item_dict(self.data["unknown_status"])
        self.assertEqual(item["status"], "SOMETHING_NEW")

    def test_null_item(self):
        self.assertIsNone(client_module._item_dict(self.data["null_item"]))


class ObtainingTypeContractTests(unittest.TestCase):
    def setUp(self):
        self.data = load("obtaining_type.json")

    def test_valid_type_maps_id_and_name(self):
        row = PlayerokClient._obtaining_type_dict(self.data["valid"], "cat-1")
        self.assertEqual(row["id"], "obt-1")
        self.assertEqual(row["name"], "На ваш аккаунт")
        self.assertEqual(row["description"], "Описание")

    def test_type_of_other_category_is_rejected(self):
        self.assertIsNone(PlayerokClient._obtaining_type_dict(self.data["other_category"], "cat-1"))

    def test_type_without_name_is_rejected(self):
        self.assertIsNone(PlayerokClient._obtaining_type_dict(self.data["without_name"], "cat-1"))


class ErrorTranslationContractTests(unittest.TestCase):
    def translate(self, error):
        return client_module._translate(error)

    def test_status_codes_map_to_domain_errors(self):
        cases = {
            401: ClientAuthError,
            403: ClientForbidden,
            400: ClientValidationError,
            409: ClientValidationError,     # конфликт состояния: повторять нельзя
            422: ClientValidationError,
            429: ClientRateLimited,
            500: ClientTransientError,
            502: ClientTransientError,
            503: ClientTransientError,
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                self.assertIsInstance(self.translate(fake_http_error(status)), expected)

    def test_named_errors_are_mapped_without_status(self):
        self.assertIsInstance(self.translate(fake_http_error(0, "UnauthorizedError")), ClientAuthError)
        self.assertIsInstance(self.translate(fake_http_error(0, "ForbiddenError")), ClientForbidden)
        self.assertIsInstance(self.translate(fake_http_error(0, "RateLimitError")), ClientRateLimited)

    def test_network_failures_are_transient_and_never_not_sent(self):
        for error in (httpx.ConnectError("dns"), httpx.ReadTimeout("timeout"),
                      httpx.ConnectTimeout("dns-timeout")):
            with self.subTest(error=type(error).__name__):
                translated = self.translate(error)
                self.assertIsInstance(translated, ClientTransientError)
                # «неизвестный результат» нельзя выдавать за «не отправлено».
                self.assertNotIsInstance(translated, ClientNotSent)

    def test_already_translated_error_is_returned_as_is(self):
        original = ClientItemNotFound("Товар не найден.")
        self.assertIs(self.translate(original), original)

    def test_error_message_never_contains_original_text(self):
        secret_text = "Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature secret-token"
        translated = self.translate(fake_http_error(502, "ServerError"))
        self.assertNotIn("secret-token", str(translated))
        translated = self.translate(ValueError(secret_text))
        self.assertNotIn("secret-token", str(translated))


class UnreadChatsContractTests(unittest.IsolatedAsyncioTestCase):
    """`count_unread_chats`/`mark_chat_read` — методы порта, которые раньше не были покрыты."""

    def setUp(self):
        import tempfile

        from database.engine import Database
        from database.repository import Repository

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db = Database(Path(self.tmp.name) / "mock.db")
        db.migrate()
        user = Repository(db).get_or_create_user(101)   # внешние ключи demo-таблиц
        self.user_id = int(user.id)
        self.store = MockPlayerokStore(db)
        self.store.seed(self.user_id, "2026-12-01T10:00:00Z")
        self.client = MockPlayerokClient(self.store, self.user_id)

    async def test_unread_counter_starts_at_zero_and_is_int(self):
        count = await self.client.count_unread_chats()
        self.assertIsInstance(count, int)
        self.assertGreaterEqual(count, 0)

    async def test_mark_chat_read_is_idempotent(self):
        first = await self.client.mark_chat_read("chat-1")
        second = await self.client.mark_chat_read("chat-1")
        self.assertTrue(first)
        self.assertTrue(second)     # повторный вызов безопасен (идемпотентно)
        self.assertGreaterEqual(await self.client.count_unread_chats(), 0)

    async def test_mock_free_relist_cannot_publish_active_or_draft_items(self):
        from core.connections import ClientValidationError
        self.assertIsNone(await self.client.free_priority_status("item-001", 199))
        draft = self.store.create_item(self.user_id, {"name": "legacy fixture", "price": 10},
                                       "2026-12-01T10:00:00Z")["id"]
        self.assertIsNone(await self.client.free_priority_status(draft, 10))
        for item, status, keep in (("item-001", "mock-free", False),
                                   (draft, "mock-free", False),
                                   ("item-003", "paid", False),
                                   ("item-003", "mock-free", True)):
            with self.assertRaises(ClientValidationError):
                await self.client.publish_item(item, status, keep_in_sale=keep)
        self.assertEqual((await self.client.get_item("item-003"))["status"], "EXPIRED")
        self.assertEqual(await self.client.free_priority_status("item-003", 120), "mock-free")
        await self.client.publish_item("item-003", "mock-free")
        self.assertEqual((await self.client.get_item("item-003"))["status"], "APPROVED")
        with self.assertRaises(ClientValidationError):
            await self.client.publish_item("item-003", "mock-free")

    async def test_closed_client_refuses_operations(self):
        self.client.closed = True
        with self.assertRaises(RuntimeError):
            await self.client.count_unread_chats()


class PortsMockContractTests(unittest.TestCase):
    """Правило проекта: новый метод порта = Protocol + client + mock + регрессионный тест."""

    @staticmethod
    def port_methods() -> dict[str, list[str]]:
        methods: dict[str, list[str]] = {}
        for protocol in (PlayerokReadPort, PlayerokWritePort):
            for name, value in vars(protocol).items():
                if name.startswith("_") or not callable(value):
                    continue
                methods.setdefault(name, []).append(protocol.__name__)
        return methods

    def test_every_port_method_exists_in_client_and_mock(self):
        missing_client, missing_mock = [], []
        for name in self.port_methods():
            if not callable(getattr(PlayerokClient, name, None)):
                missing_client.append(name)
            if not callable(getattr(MockPlayerokClient, name, None)):
                missing_mock.append(name)
        self.assertEqual(missing_client, [])
        self.assertEqual(missing_mock, [])

    def test_every_port_method_is_mentioned_in_tests(self):
        text = "\n".join(path.read_text(encoding="utf-8") for path in TESTS_DIR.glob("test_*.py"))
        untested = [name for name in self.port_methods()
                    if not re.search(rf"\b{re.escape(name)}\b", text)]
        self.assertEqual(untested, [], "У метода порта нет ни одного упоминания в тестах")

    def test_mock_signatures_accept_same_parameters_as_protocol(self):
        problems = []
        for name in self.port_methods():
            protocol = next(p for p in (PlayerokReadPort, PlayerokWritePort) if hasattr(p, name))
            expected = [p for p in inspect.signature(getattr(protocol, name)).parameters][1:]
            actual = [p for p in inspect.signature(getattr(MockPlayerokClient, name)).parameters][1:]
            if expected[:len(actual)] != actual[:len(expected)] and actual != ["self", "*args", "**kwargs"]:
                problems.append((name, expected, actual))
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
