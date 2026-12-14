"""Фабрика callback_data меню. Формат: m:<section>:<action>:<arg> (≤64 байт)."""
from __future__ import annotations

from aiogram.filters.callback_data import CallbackData


class MenuCb(CallbackData, prefix="m"):
    section: str
    action: str = "open"      # open — экран раздела; остальное — действие (см. RUN в handlers/menu.py)
    arg: str = ""


class BuyerActionCb(CallbackData, prefix="b"):
    """Действия из уведомления Playerok: ref всегда проверяется заново в сервисе."""
    action: str
    ref: str
