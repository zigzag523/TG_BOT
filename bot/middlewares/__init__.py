"""aiogram-middleware: ограничение частоты запросов пользователя."""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from core.ratelimit import RateLimiter

log = logging.getLogger(__name__)


class CommandCleanupMiddleware(BaseMiddleware):
    """Сообщение-команда пользователя (/auto_confirm_on и т.п.) удаляется после обработки: чат не копит служебный мусор."""

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        # /start не удаляем: Telegram использует его как признак начатого диалога.
        # Если обработчик меню завершится ошибкой, команда останется в чате и её
        # можно будет повторить, а не получить снова кнопку «Начать» без объяснения.
        text = getattr(event, "text", None) or ""
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
        result = await handler(event, data)  # при исключении ниже удаление не выполняется
        if (isinstance(event, Message) and event.chat.type == "private"
                and command.startswith("/") and command != "/start"):
            try:
                await event.delete()
            except Exception:   # noqa: BLE001 — старое/недоступное сообщение можно оставить
                pass
        return result


THROTTLED_TEXT = "⏳ Слишком много запросов. Подождите несколько секунд."


class RateLimitMiddleware(BaseMiddleware):
    def __init__(self, limiter: RateLimiter, owner_id: int | None = None):
        self.limiter, self.owner_id = limiter, owner_id
        self._warned: dict[int, float] = {}

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.id == self.owner_id or self.limiter.allow(user.id):
            return await handler(event, data)
        # Отвечаем на превышение не чаще раза в окно, чтобы не усиливать поток запросов.
        now = self.limiter.clock()
        if now - self._warned.get(user.id, -1e9) >= self.limiter.window:
            self._warned[user.id] = now
            try:
                if isinstance(event, CallbackQuery):
                    await event.answer(THROTTLED_TEXT)
                elif isinstance(event, Message):
                    await event.answer(THROTTLED_TEXT)
            except Exception as error:   # noqa: BLE001
                log.warning("throttle notice: %s", type(error).__name__)
        return None
