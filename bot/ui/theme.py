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

# Dark Mini App palette (ADR-0003). Telegram renders its own supported button styles.
COLORS: dict[str, str] = {
    "background": "#080B12",
    "surface": "#121823",
    "surface_elevated": "#1B2434",
    "electric_blue": "#69AFFF",
    "cyber_cyan": "#5EE8FF",
    "neon_violet": "#B6BEFF",
    "success": "#62E5AE",
    "warning": "#FFC571",
    "danger": "#FF8896",
    "text_primary": "#F6F9FF",
    "text_secondary": "#ACBAD1",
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
