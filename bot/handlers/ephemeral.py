"""Отслеживание активных подсказок диалога и явно временных уведомлений."""
from __future__ import annotations

import asyncio
import logging

from aiogram.types import Message

log = logging.getLogger(__name__)
NOTICE_TTL = 12         # короткие ответы и сообщения об отмене
_prompts: dict[int, list[Message]] = {}
_tasks: set[asyncio.Task] = set()


async def delete_quietly(message: Message | None) -> bool:
    if message is None:
        return False
    try:
        await message.delete()
        return True
    except Exception:   # noqa: BLE001 — уже удалено / нельзя удалить
        return False


def schedule_delete(message: Message | None, delay: float = NOTICE_TTL) -> None:
    if message is None:
        return

    async def _later() -> None:
        await asyncio.sleep(delay)
        await delete_quietly(message)

    task = asyncio.get_running_loop().create_task(_later())
    _tasks.add(task)                                  # без ссылки задачу может собрать GC
    task.add_done_callback(_tasks.discard)


def remember_prompt(telegram_id: int, message: Message | None) -> None:
    """Подсказка диалога: удалится при следующем вводе или явной отмене, но не сама по таймеру."""
    if message is not None:
        prompts = _prompts.setdefault(int(telegram_id), [])
        prompts.append(message)
        # Страхуемся от накопления ссылок при повторных callback-ах.
        del prompts[:-5]


def forget_prompts(telegram_id: int) -> None:
    """Забывает подсказки без удаления — например, когда экран уже заменён на «Отменено»."""
    _prompts.pop(int(telegram_id), None)


async def clear_prompts(telegram_id: int) -> None:
    for message in _prompts.pop(int(telegram_id), []):
        await delete_quietly(message)
