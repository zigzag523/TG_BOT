"""Telegram button colors and optional Premium custom emoji support."""
from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from aiogram.types import MessageEntity

# Telegram custom emoji IDs are optional. Empty values keep ordinary Unicode emoji.
CUSTOM_EMOJI_ENV: dict[str, str] = {
    "🎁": "TG_EMOJI_GIFT_ID",
    "🔥": "TG_EMOJI_FIRE_ID",
    "⚡": "TG_EMOJI_LIGHTNING_ID",
    "🎟️": "TG_EMOJI_TICKET_ID",
}


def _custom_emoji_ids(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    result: dict[str, str] = {}
    for emoji, env_name in CUSTOM_EMOJI_ENV.items():
        value = str(source.get(env_name, "")).strip()
        if value.isdigit():
            result[emoji] = value
    return result


def custom_emoji_entities(text: str, environ: Mapping[str, str] | None = None) -> list[MessageEntity]:
    """Build correct UTF-16 Telegram entities for configured custom emoji IDs."""
    ids = _custom_emoji_ids(environ)
    if not text or not ids:
        return []

    entities: list[MessageEntity] = []
    matches = sorted(ids.items(), key=lambda item: len(item[0]), reverse=True)
    index = 0
    while index < len(text):
        for emoji, emoji_id in matches:
            if text.startswith(emoji, index):
                offset = len(text[:index].encode("utf-16-le")) // 2
                length = len(emoji.encode("utf-16-le")) // 2
                entities.append(MessageEntity(
                    type="custom_emoji", offset=offset, length=length, custom_emoji_id=emoji_id,
                ))
                index += len(emoji)
                break
        else:
            index += 1
    return entities


def button_visuals(
    text: str,
    *,
    style: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return Telegram button text/style/icon fields without changing callbacks."""
    label = text
    icon_custom_emoji_id: str | None = None
    ids = _custom_emoji_ids(environ)
    for emoji in sorted(ids, key=len, reverse=True):
        if label.startswith(emoji):
            icon_custom_emoji_id = ids[emoji]
            label = label[len(emoji):].lstrip()
            break
    selected_style = style or button_style(text)
    values: dict[str, Any] = {"text": label, "style": selected_style}
    if icon_custom_emoji_id:
        values["icon_custom_emoji_id"] = icon_custom_emoji_id
    return values


def button_style(text: str) -> str:
    """Pick a consistent Telegram color for dynamic menu buttons."""
    lowered = text.casefold()
    danger = ("⛔", "🚫", "🗑", "отключить", "удалить", "заблокировать", "остановить", "отменить")
    success = (
        "✅", "🟢", "активировать", "подключить", "создать", "добавить", "сохранить",
        "применить", "подтвердить", "запустить", "включить", "выгрузить", "экспорт",
        "продлить", "пересоздать", "импорт новых",
    )
    if any(marker in lowered for marker in danger):
        return "danger"
    if any(marker in lowered for marker in success):
        return "success"
    return "primary"


async def answer_text(message: Any, text: str, **kwargs: Any) -> Any:
    """Send a text message, attaching configured custom emoji entities when available."""
    if "entities" not in kwargs and kwargs.get("parse_mode") is None:
        entities = custom_emoji_entities(text)
        if entities:
            kwargs["entities"] = entities
    return await message.answer(text, **kwargs)


async def edit_text(message: Any, text: str, **kwargs: Any) -> Any:
    """Edit a text message, attaching configured custom emoji entities when available."""
    if "entities" not in kwargs and kwargs.get("parse_mode") is None:
        entities = custom_emoji_entities(text)
        if entities:
            kwargs["entities"] = entities
    return await message.edit_text(text, **kwargs)


async def answer_document(message: Any, document: Any, *, caption: str = "", **kwargs: Any) -> Any:
    """Send a document with optional Premium custom emoji entities in its caption."""
    if "caption_entities" not in kwargs and kwargs.get("parse_mode") is None and caption:
        entities = custom_emoji_entities(caption)
        if entities:
            kwargs["caption_entities"] = entities
    return await message.answer_document(document, caption=caption, **kwargs)
