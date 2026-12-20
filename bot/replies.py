"""Нейтральные ответы BotService и общие сообщения.

Вынесены отдельно, чтобы application services (bot/services/*) могли возвращать Reply,
не импортируя bot.service (иначе получается циклический импорт).
"""
from __future__ import annotations

from dataclasses import dataclass

GENERIC_ERROR = "⚠️ Не удалось выполнить операцию. Повторите позже."
DENIED_OWNER = "🚫 Команда доступна только владельцу."
CANCEL_BUTTONS = (("❌ Отмена", "m:dlg:cancel:"),)   # единая кнопка отмены диалога


@dataclass(frozen=True)
class Reply:
    text: str
    menu: tuple[tuple[str, str], ...] = ()      # (подпись кнопки, callback-идентификатор)
    delete_source: bool = False                  # попросить обвязку удалить сообщение пользователя
    document: bytes | None = None                # готовый файл для отправки пользователю
    document_name: str = "export.xlsx"
    photo: bytes | str | None = None              # bytes из загрузки Telegram или URL фото Playerok
    photo_name: str = "listing-preview.jpg"
