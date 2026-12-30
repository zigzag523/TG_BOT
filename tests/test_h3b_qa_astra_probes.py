"""H3b: узкие offline-прообы для QA Astra по #28 (30.12.2026).

База: 089a5af6097334ec773fc60a907aa3d7f963f4ca. Только синтетика, fake
clients и временная SQLite (через тестовые base-фикстуры, если понадобится).
Production-код не меняется. Red-тесты на базе фиксируют дефекты; они не
повод менять policy вслепую: для каждого случая ниже зафиксирована
ожидаемая семантика и условие разрешения.
"""
from __future__ import annotations

import contextlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.connections import ClientTransientError
from core.permissions import Feature
from modules.auto_confirm import AutoConfirm


def _cleanup_fake_library():
    sys.modules.pop("PlayerokAPI", None)
    sys.modules.pop("PlayerokAPI.types", None)
    sys.modules.pop("PlayerokAPI.enums", None)
    sys.modules.pop("PlayerokAPI.transport", None)


class _FakeDealClient:
    """Записывает вызовы и переводит сделку PAID -> SENT -> CONFIRMED."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.status = "PAID"

    async def get_deal(self, deal_id):
        self.calls.append(("get_deal", self.status))
        return {"id": deal_id, "direction": "OUT", "status": self.status, "item_id": "item-1"}

    async def mark_deal_sent(self, deal_id):
        self.calls.append(("mark_deal_sent", self.status))
        self.status = "SENT"
        return {"status": "SENT"}

    async def confirm_deal(self, deal_id):
        self.calls.append(("confirm_deal", self.status))
        self.status = "CONFIRMED"
        return {"status": "CONFIRMED"}


def _auto_confirm_ctx(scope_settings, *, delivery_status=None, verified_events=None):
    events = verified_events or {}

    def has_event(event, key):
        return bool(events.get(event))

    scope = SimpleNamespace(
        get_settings=lambda: dict(scope_settings),
        has_event=has_event,
        claim_event=lambda event, key: True,
        claim_event_with_ttl=lambda event, key, ttl: True,
        release_event=lambda *args: None,
        log=lambda *args: None,
        customer_delivery_status=lambda deal_id: delivery_status,
    )
    ctx = SimpleNamespace(
        enabled_features={Feature.AUTO_CONFIRM},
        scope=scope,
    )
    return ctx


class H3bAutoConfirmProofTests(unittest.IsolatedAsyncioTestCase):
    """QA #1: PAID без фактического proof не должен вызывать mark_sent/confirm."""

    def setUp(self):
        self.client = _FakeDealClient()
        self.deal = {"id": "d1", "direction": "OUT", "status": "PAID", "item_id": "item-1"}

    async def test_1a_external_required_without_proof_never_mutates(self):
        """Внешняя выдача (лицензия/pool) без proof -> delivery_pending, без мутаций."""
        ctx = _auto_confirm_ctx(
            {"auto_confirm_enabled": True, "delivery_enabled": True, "delivery_items": {"item-1": {}}},
        )
        with patch("modules.auto_confirm.resolve_template", new=AsyncMock(return_value=None)):
            result = await AutoConfirm().handle(ctx, self.client, self.deal)
        self.assertEqual(result, "delivery_pending")
        self.assertEqual(self.client.calls, [], "для внешней выдачи без proof нельзя mark_sent/confirm")

    async def test_1b_ordinary_paid_without_proof_must_not_mark_sent_or_confirm(self):
        """QA #1: обычная карточка без proof тоже не должна автоматически подтверждать.

        Текущая база трактует «нет внешнего метода» как доказательство и вызывает
        оба перехода. Это policy-разрыв, а не повод молча запрещать всё: ниже
        test_1c фиксирует, что реальный proof разрешает переход.
        """
        ctx = _auto_confirm_ctx(
            {"auto_confirm_enabled": True, "delivery_enabled": False, "delivery_items": None},
        )
        with patch("modules.auto_confirm.resolve_template", new=AsyncMock(return_value=None)):
            result = await AutoConfirm().handle(ctx, self.client, self.deal)
        self.assertNotIn(("mark_deal_sent", "PAID"), self.client.calls,
                         "PAID без proof не должен вызывать mark_deal_sent")
        self.assertNotIn(("confirm_deal", "SENT"), self.client.calls,
                         "PAID без proof не должен вызывать confirm_deal")
        self.assertEqual(result, "delivery_pending")

    async def test_1c_actual_delivery_proof_allows_confirmed_transition(self):
        """Разрешённое условие: фактическая выдача/подтверждение позволяет переход."""
        ctx = _auto_confirm_ctx(
            {"auto_confirm_enabled": True, "delivery_enabled": True, "delivery_items": {"item-1": {}}},
            delivery_status="sent",
        )
        with patch("modules.auto_confirm.resolve_template", new=AsyncMock(return_value=None)):
            result = await AutoConfirm().handle(ctx, self.client, self.deal)
        self.assertEqual(result, "confirmed")
        self.assertIn(("mark_deal_sent", "PAID"), self.client.calls)
        self.assertIn(("confirm_deal", "SENT"), self.client.calls)


class H3bPublishKeepInSalePartialTests(unittest.IsolatedAsyncioTestCase):
    """QA #2: publish_item(keep_in_sale=True) при сбое publish — частичный результат."""

    async def _partial_publish(self):
        from playerok.client import PlayerokClientFactory
        from tests.test_playerok_client import install_fake_library

        lib = install_fake_library()
        self.addCleanup(_cleanup_fake_library)
        client = await PlayerokClientFactory().create("plk_test")
        account = lib.Account.instances[-1]
        account.items.current.status = "DRAFT"
        account.items.current.keepInSale = False
        calls: list[tuple[str, dict]] = []

        async def failing_publish(item_id, **kwargs):
            calls.append(("publish", dict(kwargs)))
            raise ClientTransientError("publish failed")

        account.items.publish = failing_publish
        with self.assertRaises(Exception) as raised:
            await client.publish_item("item-1", "free-default", keep_in_sale=True)
        return account, calls, raised.exception

    async def test_2a_partial_publish_leaves_residual_keep_in_sale_on_draft(self):
        """Документируем фактическое частичное состояние: update применился, publish нет."""
        account, calls, error = await self._partial_publish()
        self.assertEqual(account.items.current.keepInSale, True)
        self.assertEqual(account.items.current.status, "DRAFT")
        self.assertEqual([call[0] for call in calls], ["publish"])
        # Ошибка не несёт флага частичного результата: единственный след —
        # состояние самой карточки (keepInSale=True, статус DRAFT).
        self.assertIsInstance(error, ClientTransientError)

    async def test_2b_residual_keep_in_sale_must_be_reconciled_or_reported(self):
        """Ожидаемая семантика: незавершённая публикация не должна молча оставлять
        рекуррентную обязательность keepInSale. Либо сбрасывать, либо отдавать
        структурированный partial result/сообщение; базовый адаптер делает и того,
        и другого нет.
        """
        account, _calls, error = await self._partial_publish()
        residual = bool(getattr(account.items.current, "keepInSale", False))
        reported = any(
            token in f"{error}".lower()
            for token in ("keepinsale", "keep_in_sale", "частич", "partial")
        )
        self.assertFalse(
            residual and not reported,
            "keepInSale остался включённым на непубликованной карточке и не сообщён "
            "вызывающему: нельзя отличить «ничего не изменилось» от «keepInSale активен»",
        )


class H3bPromotionPriceRaceTests(unittest.IsolatedAsyncioTestCase):
    """QA #3: цена продвижения, изменённая после preview, не должна попадать в отчёт/списание."""

    async def _flow(self, prices: list[str]) -> dict:
        from playerok.client import PlayerokClientFactory
        from bot.service import BotService
        from tests.test_playerok_client import install_fake_library

        lib = install_fake_library()
        self.addCleanup(_cleanup_fake_library)
        client = await PlayerokClientFactory().create("plk_test")
        account = lib.Account.instances[-1]
        item = account.items.current
        item.priority = "DEFAULT"
        item.raw_price = 10
        item.price = 10

        async def get_balance():
            return SimpleNamespace(available=1000, value=1000, frozen=0, withdrawable=1000)

        account.get_balance = get_balance

        prices_iter = iter(prices)
        state = {"last_price": prices[0], "charged": None, "logs": []}

        async def priority_statuses(price, item_id=None):
            value = next(prices_iter, prices[-1])
            state["last_price"] = value
            return [SimpleNamespace(
                id="boost-1", name="Boost", type="PREMIUM", period=7,
                price=str(value), is_free=False,
                price_range=SimpleNamespace(min=0, max=10**9),
            )]

        async def promote(item_id, *, priority_statuses, transaction_provider_id, **kwargs):
            state["charged"] = state["last_price"]
            item.priority = "PREMIUM"
            return item

        account.items.priority_statuses = priority_statuses
        account.items.promote = promote

        service = object.__new__(BotService)
        service._miniapp_promotion_pending = {}

        def log(*args):
            state["logs"].append(args)

        ctx = SimpleNamespace(
            user_id=31,
            scope=SimpleNamespace(claim_event=lambda *args: True, log=log),
        )

        async def api(_telegram_id, _feature):
            return ctx, 8, client

        service._api = api
        preview = await service.miniapp_promotion_preview(777, "item-1", "boost-1")
        result = await service.miniapp_promotion_purchase(
            777, "item-1", preview["confirmation_token"], "a" * 32,
        )
        return {"preview": preview, "result": result, "charged": state["charged"], "logs": state["logs"]}

    async def test_3c_stable_price_reports_actual_charge(self):
        flow = await self._flow(["25", "25", "25"])
        self.assertEqual(flow["result"]["status"], "confirmed")
        self.assertEqual(flow["charged"], "25")
        self.assertIn("Списано 25", flow["result"]["message"])

    async def test_3b_price_changed_between_check_and_adapter_read_must_not_report_old_amount(self):
        """Preview 25, service-check 25, adapter re-read 40: фактически списано 40,
        но сервис отчитывается/логирует 25. Ожидается отказ или отчёт по фактической
        сумме, а не подтверждение старой цены.
        """
        flow = await self._flow(["25", "25", "40"])
        self.assertEqual(flow["charged"], "40")
        self.assertIn("Списано 40", flow["result"]["message"],
                      "в отчёте должна быть фактическая сумма списания, а не preview-цена")
        self.assertTrue(
            any("price=40" in str(arg) for args in flow["logs"] for arg in args),
            "в аудите должна быть фактическая сумма, а не preview-цена",
        )