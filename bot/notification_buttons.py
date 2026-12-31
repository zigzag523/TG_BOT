"""Telegram-only rendering of an opaque, strictly open-only Mini App link."""
from core.notification_targets import notification_url


def notification_deal_button(label: str, base: str, ref: str, enabled: bool):
    from aiogram.types import InlineKeyboardButton, WebAppInfo

    url = notification_url(base, ref) if enabled else None
    return InlineKeyboardButton(text=str(label), web_app=WebAppInfo(url=url)) if url else None
