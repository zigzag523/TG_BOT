"""Cyber Premium design tokens shared by Telegram screens.

Telegram does not allow bots to set arbitrary message backgrounds or inline-button
colors. Hex tokens are therefore intended for Mini App/web surfaces, while the
Telegram UI uses the textual hierarchy and supported button styles.
"""
from __future__ import annotations

BRAND = "PLAYEROK ASSISTANT"
EDITION = "CYBER PREMIUM"
BRAND_LINE = "⚡ PLAYEROK ASSISTANT  /  CYBER PREMIUM"
DIVIDER = "━━━━━━━━━━━━━━━━━━━━"
SUBDIVIDER = "────────────────────"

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
    "main": "CONTROL CENTER",
    "shop": "STORE MANAGEMENT",
    "items": "INVENTORY",
    "listing": "LISTING WORKSPACE",
    "price": "PRICE CONTROL",
    "excel": "DATA WORKSPACE",
    "relist": "EXPIRED MANAGEMENT",
    "recreate": "LISTING REBUILD",
    "competitors": "COMPETITOR MONITOR",
    "analytics": "BUSINESS INTELLIGENCE",
    "stats": "STATISTICS",
    "profit": "FINANCIAL ANALYTICS",
    "auto": "AUTOMATION CENTER",
    "auto_replies": "SMART REPLIES",
    "delivery": "DELIVERY CENTER",
    "automation_tasks": "SCHEDULED AUTOMATION",
    "settings": "SYSTEM SETTINGS",
    "profile": "ACCOUNT PROFILE",
    "accounts": "CONNECTED ACCOUNTS",
    "notifications": "NOTIFICATION CENTER",
    "timezone": "REGIONAL SETTINGS",
    "digest": "DAILY DIGEST",
    "subscription": "SUBSCRIPTION CENTER",
    "conn": "ACCOUNT CONNECTION",
    "admin": "OWNER CONSOLE",
    "operations": "OPERATIONS HEALTH",
    "feedback": "FEEDBACK CENTER",
    "help": "KNOWLEDGE BASE",
}

BUTTON_STYLES = {
    "primary": "primary",
    "success": "success",
    "danger": "danger",
}
