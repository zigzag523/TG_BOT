"""Text formatters for the Playerok Assistant Telegram interface."""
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


def format_screen(text: str, *, section: str, footer: str = "Playerok Assistant · интерфейс продавца") -> str:
    """Apply one consistent visual hierarchy without changing business wording."""
    lines = _clean_lines(text)
    label = SECTION_LABELS.get(section, section.replace("_", " "))
    if not lines:
        lines = [label]
    title = lines[0]
    body = "\n".join(lines[1:]).strip()
    parts = [BRAND_LINE, label, "", title, DIVIDER]
    if body:
        parts.extend((body, ""))
    parts.extend((SUBDIVIDER, footer))
    return "\n".join(parts)


def format_main_screen(*, plan: str | None, is_owner: bool, feature_count: int) -> str:
    if is_owner:
        profile = "Режим владельца · доступны все функции"
        plan_line = "Роль: владелец сервиса"
    elif plan:
        profile = f"Тариф: {plan}"
        plan_line = "Подписка активна"
    else:
        profile = "Подписка не активирована"
        plan_line = "Доступ появится после ввода ключа"

    return "\n".join((
        BRAND_LINE,
        "Главное меню · Обзор",
        DIVIDER,
        profile,
        plan_line,
        f"Доступных функций: {feature_count}",
        "",
        "Выберите раздел для работы с магазином." if plan or is_owner else "Введите ключ в разделе «Активировать подписку».",
        "",
        SUBDIVIDER,
        "Playerok Assistant · ассистент продавца",
    ))


def format_blocked_screen() -> str:
    return "\n".join((
        BRAND_LINE,
        "Доступ ограничен",
        "",
        "🚫 Доступ заблокирован",
        DIVIDER,
        "Доступ к функциям Playerok Assistant ограничен.",
        "Для уточнения статуса обратитесь к владельцу сервиса.",
    ))


def format_action_result(text: str, *, context: str = "Результат операции") -> str:
    """Frame ordinary operation responses while preserving their original wording."""
    value = str(text or "").strip()
    if not value:
        value = "Операция завершена."
    if value.startswith(BRAND_LINE):
        return value
    return "\n".join((BRAND_LINE, context, "", value, "", SUBDIVIDER, "Playerok Assistant · результат"))
