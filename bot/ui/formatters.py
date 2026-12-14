"""Text formatters for the Cyber Premium Telegram interface."""
from __future__ import annotations

from bot.ui.theme import BRAND_LINE, DIVIDER, SECTION_LABELS, SUBDIVIDER


def _clean_lines(text: str) -> list[str]:
    lines = [line.rstrip() for line in str(text or "").strip().splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) > 1 and lines[1].strip() and set(lines[1].strip()) <= {"━", "─", "—", "-", " "}:
        del lines[1]
    return lines


def format_screen(text: str, *, section: str, footer: str = "PLAYEROK • SELLER CONTROL") -> str:
    """Apply one consistent visual hierarchy without changing business wording."""
    lines = _clean_lines(text)
    if not lines:
        lines = [SECTION_LABELS.get(section, section.replace("_", " ").upper())]
    title = lines[0]
    body = "\n".join(lines[1:]).strip()
    label = SECTION_LABELS.get(section, section.replace("_", " ").upper())
    parts = [BRAND_LINE, f"{label}  /  WORKSPACE", "", title, DIVIDER]
    if body:
        parts.extend((body, ""))
    parts.extend((SUBDIVIDER, f"⌁ {footer}"))
    return "\n".join(parts)


def format_main_screen(*, plan: str | None, is_owner: bool, feature_count: int) -> str:
    if is_owner:
        profile = "OWNER CONSOLE  •  ALL FEATURES"
        plan_line = "Роль: владелец сервиса"
    elif plan:
        profile = f"SUBSCRIPTION  •  {plan.upper()}"
        plan_line = f"Тариф: {plan}"
    else:
        profile = "ACCESS REQUIRED"
        plan_line = "Подписка: не активирована"

    return "\n".join((
        BRAND_LINE,
        "CONTROL CENTER  /  COMMAND DECK",
        "",
        "ПАНЕЛЬ УПРАВЛЕНИЯ",
        DIVIDER,
        profile,
        plan_line,
        f"Доступных функций: {feature_count}",
        "",
        "Выберите рабочую область ниже.",
        "Магазин · аналитика · автоматизация · настройки",
        "",
        SUBDIVIDER,
        "⌁ YOUR STORE. UNDER CONTROL.",
    ))


def format_blocked_screen() -> str:
    return "\n".join((
        BRAND_LINE,
        "SECURITY GATE  /  ACCESS DENIED",
        "",
        "🚫 ДОСТУП ЗАБЛОКИРОВАН",
        DIVIDER,
        "Доступ к функциям Playerok Assistant ограничен.",
        "Для уточнения статуса обратитесь к владельцу сервиса.",
    ))


def format_action_result(text: str, *, context: str = "OPERATION RESULT") -> str:
    """Brand ordinary operation responses while preserving their original wording."""
    value = str(text or "").strip()
    if not value:
        value = "Операция завершена."
    if value.startswith(BRAND_LINE):
        return value
    return "\n".join((BRAND_LINE, context, "", value, "", SUBDIVIDER, "⌁ PLAYEROK • ACTION CENTER"))
