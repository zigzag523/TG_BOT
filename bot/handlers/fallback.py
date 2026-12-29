"""Подключать ПОСЛЕДНИМ: ловит всё, что не обработали остальные роутеры (защита от «молчащего» бота)."""
from __future__ import annotations

import difflib
import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from bot.handlers.menu import main_screen, safe_edit
from bot.service import BotService
from bot.telegram_style import answer_text

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")

KNOWN = ("start", "help", "admin", "recreate", "recreate_old", "recreate_items", "items", "relist", "excel", "profit",
         "sales", "cost", "digest", "emoji_ids", "recreate_age", "recreate_auto_status", "connect", "disconnect", "status", "profile", "duplicates", "price_queue", "automation_list", "health", "operations", "operation_log", "oplog")


@router.message(F.text.startswith("/"))
async def unknown_command(message: Message, service: BotService) -> None:
    if not message.from_user:
        return
    name = (message.text or "").split()[0].lstrip("/").split("@")[0].lower()
    log.info("unknown command: %s", name[:40])
    near = difflib.get_close_matches(name, KNOWN, n=1, cutoff=0.7)
    text, markup = await main_screen(service, message.from_user.id)
    hint = f" Возможно, вы имели в виду /{near[0]}." if near else ""
    await answer_text(message, f"❓ Не понял команду.{hint}\nВсе разделы доступны в меню ниже.\n\n{text}", reply_markup=markup)


@router.message()
async def unknown_message(message: Message, service: BotService) -> None:
    if message.from_user:
        text, markup = await main_screen(service, message.from_user.id)
        await answer_text(message, f"❓ Не понял сообщение. Откройте меню ниже.\n\n{text}", reply_markup=markup)


@router.callback_query()
async def stale_button(call: CallbackQuery, service: BotService) -> None:
    await call.answer("Кнопка устарела")
    if isinstance(call.message, Message):
        text, markup = await main_screen(service, call.from_user.id)
        await safe_edit(call.message, text, markup)
