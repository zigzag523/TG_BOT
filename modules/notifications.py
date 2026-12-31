"""Уведомления владельцу ПРОФИЛЯ о новых продажах и сообщениях (START).

Уведомление уходит только пользователю, на чьём подключении пришло событие (ctx.telegram_id): чужой чат
или чужая продажа другому клиенту показаны быть не могут. Повторы гасятся через processed_events:
пока Telegram не принял сообщение, отметка снимается — следующее событие по сделке повторит попытку.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Awaitable, Callable

Action = tuple[str, str, str]

from core.deal_safety import QUANTITY_NOTICE
from core.permissions import UserContext

log = logging.getLogger(__name__)
PAID_LIKE = {"PAID": "оплачена", "SENT": "товар передан", "CONFIRMED": "подтверждена"}
ATTENTION_LIKE = {"ROLLED_BACK": "возврат средств", "FAILED": "сделка завершилась неуспешно"}
MAX_TEXT = 300


class EventNotifier:
    def __init__(
        self,
        send: Callable[[int, str], Awaitable[None]],
        send_actions: Callable[[int, str, list[Action]], Awaitable[None]] | None = None,
        issue_deal_ref: Callable[[UserContext, str], Awaitable[str | None]] | None = None,
    ):
        self.send = send
        self.send_actions = send_actions
        self.issue_deal_ref = issue_deal_ref

    async def _once(
        self, ctx: UserContext, event_type: str, key: str, text: str, actions: list[Action] | None = None,
        silent: bool = False, deal_ref_id: str | None = None,
    ) -> str:
        if not await asyncio.to_thread(ctx.scope.claim_event, event_type, key):
            return "duplicate"
        try:
            tag = await asyncio.to_thread(ctx.scope.account_tag)     # при нескольких аккаунтах — какой именно
            if tag:
                text = f"[{tag}]\n{text}"
            if deal_ref_id and self.issue_deal_ref and self.send_actions:
                try:
                    reference = await self.issue_deal_ref(ctx, deal_ref_id)
                    if reference:
                        actions = [*(actions or []), ("Открыть сделку", "open_deal", reference)]
                except Exception as error:  # missing local link must not suppress the existing notification
                    log.debug("notification link unavailable: %s", type(error).__name__)
            extra = {"silent": True} if silent else {}     # старые отправщики без параметра продолжают работать
            if actions and self.send_actions:
                await self.send_actions(ctx.telegram_id, text, actions, **extra)
            else:
                await self.send(ctx.telegram_id, text, **extra)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.release_event, event_type, key)
            raise
        except Exception as error:   # noqa: BLE001 — Telegram не принял: повторим при следующем событии
            log.warning("notify %s: %s", event_type, type(error).__name__)
            await asyncio.to_thread(ctx.scope.release_event, event_type, key)
            return "failed"
        return "sent"

    async def on_deal(self, ctx: UserContext, deal: dict) -> str:
        status, deal_id = str(deal.get("status") or "").upper(), str(deal.get("id") or "")
        if deal.get("direction") != "OUT" or not deal_id:
            return "skipped"
        prefs = ctx.scope.get_settings()
        price = deal.get("item_price")
        shown = f"{float(price):g} ₽" if isinstance(price, (int, float)) else "цена неизвестна"
        if status in ATTENTION_LIKE:
            if prefs.get("notify_refunds", True) is False:
                return "off"
            text = (f"⚠️ Изменение статуса сделки\nТовар: {deal.get('item_name') or 'без названия'}\n"
                    f"Сумма: {shown}\nСтатус: {ATTENTION_LIKE[status]}\nСделка: {deal_id}\n"
                    "Проверьте подробности и дальнейшие действия в Playerok.")
            return await self._once(ctx, "deal_attention_notify", f"{deal_id}:{status}", text,
                                    silent=prefs.get("notify_refunds_silent") is True, deal_ref_id=deal_id)
        if status not in PAID_LIKE:
            return "skipped"                                   # неоплаченные события не уведомляются
        if prefs.get("notify_sales", True) is False:
            return "off"
        text = (f"💰 Новая продажа\nТовар: {deal.get('item_name') or 'без названия'}\nСумма: {shown}\n"
                f"Статус: {PAID_LIKE[status]}\nСделка: {deal_id}")
        if status == "PAID" and deal.get("quantity") is not None:
            text += "\n" + QUANTITY_NOTICE
        actions: list[Action] = []
        chat_id = str(deal.get("chat_id") or "")
        if chat_id:
            actions.append(("✉️ Ответить покупателю", "reply", chat_id))
        # Кнопка доступна в уведомлении о PAID/SENT; сервис ещё раз сверит актуальный статус.
        actions.append(("✅ Подтвердить получение", "confirm", deal_id))
        actions.append(("↩️ Оформить возврат", "refund", deal_id))
        return await self._once(ctx, "sale_notify", deal_id, text, actions, silent=prefs.get("notify_sales_silent") is True, deal_ref_id=deal_id)

    async def on_message(self, ctx: UserContext, message: dict) -> str:
        chat_id = str(message.get("chat_id") or "")
        if not chat_id:
            return "skipped"                                   # чат не определён — не гадаем, чтобы не показать чужое
        prefs = ctx.scope.get_settings()
        if prefs.get("notify_messages", True) is False:
            return "off"
        body = str(message.get("text") or "").strip()
        key = str(message.get("id") or "") or hashlib.sha1(f"{chat_id}|{body}".encode()).hexdigest()
        shown = (body[:MAX_TEXT] + "…") if len(body) > MAX_TEXT else (body or "[без текста]")
        return await self._once(
            ctx, "msg_notify", key, f"✉️ Новое сообщение Playerok\nЧат: {chat_id}\nТекст: {shown}",
            [("✉️ Ответить покупателю", "reply", chat_id)],
            silent=prefs.get("notify_messages_silent") is True,
        )
