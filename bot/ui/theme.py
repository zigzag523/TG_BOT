"""Design tokens shared by Telegram screens.

Telegram does not allow bots to set arbitrary message backgrounds or inline-button
colors. Hex tokens are therefore intended for Mini App/web surfaces, while the
Telegram UI uses the textual hierarchy and supported button styles.
"""
from __future__ import annotations

BRAND = "Playerok Assistant"
EDITION = "Ассистент продавца"
BRAND_LINE = "⚡ Playerok Assistant"
DIVIDER = "· · · · · · · · · · · · · · · ·"
SUBDIVIDER = "· · · · · · · · · ·"

# Design tokens for a future Telegram Mini App (CSS-compatible hex values).
COLORS: dict[str, str] = {
    "background": "#090D16",
    "surface": "#111827",
    "surface_elevated": "#182235",
    "electric_blue": "#3985E8",
    "cyber_cyan": "#48C8E8",
    "neon_violet": "#9270EF",
    "success": "#25A66A",
    "warning": "#D99A32",
    "danger": "#D94B55",
    "text_primary": "#F4F7FC",
    "text_secondary": "#9BA9BC",
}

SECTION_LABELS: dict[str, str] = {
    "main": "Обзор",
    "shop": "Магазин",
    "items": "Мои товары",
    "listing": "Выставление товаров",
    "price": "Цены и скидки",
    "excel": "Excel: товары и таблицы",
    "relist": "Истёкшие",
    "recreate": "Пересоздание",
    "competitors": "Конкуренты",
    "watch": "Наблюдения",
    "analytics": "Аналитика",
    "stats": "Статистика",
    "profit": "Прибыль",
    "auto": "Автоматизации",
    "auto_replies": "Автоответы",
    "delivery": "Автовыдача",
    "automation_tasks": "Задачи по расписанию",
    "settings": "Аккаунт и настройки",
    "profile": "Профиль",
    "accounts": "Аккаунты Playerok",
    "notifications": "Уведомления",
    "timezone": "Часовой пояс",
    "digest": "Дайджест",
    "subscription": "Подписка",
    "conn": "Подключение",
    "admin": "Админ",
    "operations": "Состояние операций",
    "feedback": "Обратная связь",
    "help": "Помощь",
}

BUTTON_STYLES = {
    "primary": "primary",
    "success": "success",
    "danger": "danger",
}
