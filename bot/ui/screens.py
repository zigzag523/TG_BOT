"""Composable Cyber Premium screen renderers."""
from __future__ import annotations

from bot.ui.formatters import format_action_result, format_blocked_screen, format_main_screen, format_screen


def main_screen(*, plan: str | None, is_owner: bool, feature_count: int) -> str:
    return format_main_screen(plan=plan, is_owner=is_owner, feature_count=feature_count)


def hub_screen(section: str, text: str) -> str:
    return format_screen(text, section=section)


def help_screen(text: str) -> str:
    return format_screen(text, section="help", footer="HELP CENTER • /START")


def blocked_screen() -> str:
    return format_blocked_screen()


def action_result_screen(text: str) -> str:
    return format_action_result(text)


def reply_screen(text: str) -> str:
    """Choose a consistent workspace renderer for catalog, automation and settings screens."""
    value = str(text or "").lstrip()
    # Notes from successful actions may precede the actual screen title, so
    # classify against the whole message rather than only its first line.
    if value.startswith(("📦 МОИ ТОВАРЫ", "⭐ ИЗБРАННЫЕ ТОВАРЫ", "🏷️ КАТЕГОРИИ ТОВАРОВ")):
        return format_screen(value, section="items", footer="INVENTORY • PLAYEROK CATALOG")
    if value.startswith("📊 АНАЛИТИКА КАРТОЧЕК"):
        return format_screen(value, section="analytics", footer="CARD INTELLIGENCE • READ ONLY")
    if value.startswith("📊 Статистика"):
        return format_screen(value, section="stats", footer="SALES PERFORMANCE • PLAYEROK")
    if value.startswith("💰 Финансовый отчёт"):
        return format_screen(value, section="profit", footer="FINANCIAL CONTROL • PLAYEROK")
    if value.startswith("🧾 Последние продажи"):
        return format_screen(value, section="profit", footer="COST MANAGEMENT • PLAYEROK")

    # Automation workspaces. The overview check comes first because it also
    # contains the words "Автоответы" in its status summary.
    if "🤖 Автоматизация\n" in value or value.startswith("🤖 АВТОМАТИЗАЦИЯ"):
        return format_screen(value, section="auto", footer="AUTOMATION CENTER • LIVE STATUS")
    if "💬 Автоответы" in value or value.startswith("💬 АВТООТВЕТЫ"):
        return format_screen(value, section="auto_replies", footer="SMART REPLIES • RULES & FALLBACKS")
    if "📦 Автовыдача" in value or value.startswith("📦 АВТОВЫДАЧА"):
        return format_screen(value, section="delivery", footer="DELIVERY CENTER • ENCRYPTED TEMPLATES")
    if "🤖 Автоматизации" in value or value.startswith("🤖 Задачи"):
        return format_screen(value, section="automation_tasks", footer="SCHEDULED AUTOMATION • TASK CONTROL")

    # Account and settings workspaces.
    if "🔗 Аккаунты Playerok" in value:
        return format_screen(value, section="accounts", footer="CONNECTED ACCOUNTS • ACCOUNT SCOPE")
    if "👤 Профиль" in value or value.startswith("👤 ПРОФИЛЬ"):
        return format_screen(value, section="profile", footer="ACCOUNT PROFILE • PREFERENCES")
    if "🔔 Уведомления" in value or value.startswith("🔔 УВЕДОМЛЕНИЯ"):
        return format_screen(value, section="notifications", footer="NOTIFICATION CENTER • EVENT ROUTING")
    if "🕒 Часовой пояс" in value or value.startswith("🕒 ЧАСОВОЙ ПОЯС"):
        return format_screen(value, section="timezone", footer="REGIONAL SETTINGS • LOCAL TIME")
    if "☀️ Дайджест" in value or value.startswith("☀️ ДАЙДЖЕСТ"):
        return format_screen(value, section="digest", footer="DAILY DIGEST • SCHEDULE")
    if ("Тариф:" in value or value.startswith(("📭 У вас нет активной подписки", "👑 Владелец:"))):
        return format_screen(value, section="subscription", footer="SUBSCRIPTION • PLAN & ACCESS")
    if value.startswith(("🔗 ПОДКЛЮЧЕНИЕ PLAYEROK", "🔗 Статус подключения")) or "Подключение Playerok:" in value:
        return format_screen(value, section="conn", footer="ACCOUNT CONNECTION • PLAYEROK")
    return action_result_screen(value)
