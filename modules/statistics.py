"""Отчёты по продажам из БД (по одному пользователю). Правила как в sales_stats (этап 2):
продажа = CONFIRMED, период по времени подтверждения; оплачено/ждёт, возвраты и FAILED — отдельно;
границы [начало, конец) в часовом поясе пользователя; выручка, не прибыль."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from database.repository import UserScope, iso, parse_iso
from sales_stats import CURRENCY, DEFAULT_STATS_TZ_NAME, KIND_TITLES, period_bounds

MAX_ITEMS = 40


def _money(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".") + f" {CURRENCY}"


def _timezone_for(scope: UserScope):
    name = scope.get_settings().get("stats_timezone", DEFAULT_STATS_TZ_NAME)
    if not isinstance(name, str):
        name = DEFAULT_STATS_TZ_NAME
    try:
        return ZoneInfo(name), name
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_STATS_TZ_NAME), DEFAULT_STATS_TZ_NAME


def _balance_line(scope: UserScope, tz, tz_name: str) -> str:
    settings = scope.get_settings()
    snap = settings.get("balance")
    if not isinstance(snap, dict) or "at" not in snap:
        return "💰 Баланс: ещё не получен"
    try:
        at = parse_iso(snap["at"]).astimezone(tz)
        num = lambda key: float(snap[key]) if snap.get(key) not in (None, "") else None
        total, avail, out = num("value"), num("available"), num("withdrawable")
        frozen = num("frozen")
        # Отсутствующее поле frozen — это «неизвестно», а не ноль: иначе «Всего»
        # оказалось бы выдуманной суммой, совпадающей с доступным балансом.
        if total is None and avail is not None and frozen is not None:
            total = avail + frozen
        lines = [f"💰 Баланс на {at:%d.%m %H:%M}"]
        if total is not None:
            lines.append(f"• Всего на балансе: {_money(total)}")
        if avail is not None:
            lines.append(f"• Доступно: {_money(avail)}")
        if out is not None:
            lines.append(f"• Можно вывести сейчас: {_money(out)}")
        fee = settings.get("withdraw_fee_percent")
        shown = out if out is not None else avail
        if isinstance(fee, (int, float)) and 0 < fee < 100 and shown:
            lines.append(f"• На карту после комиссии вывода {fee:g}%: ≈{_money(shown * (1 - fee / 100))}")
        if float(snap.get("pending_income", 0) or 0) > 0:
            lines.append(f"• Придёт позже: {_money(float(snap['pending_income']))} (покупатель ещё не подтвердил получение)")
        if float(snap.get("frozen", 0) or 0) > 0:
            lines.append(f"• Заморожено: {_money(float(snap['frozen']))}")
        return "\n".join(lines)
    except (ValueError, TypeError):
        return "💰 Баланс: ещё не получен"


def _sync_line(scope: UserScope) -> str | None:
    state = scope.get_settings().get("sales_sync")
    if not isinstance(state, dict) or not state:
        return "⏳ Загружаю историю сделок с Playerok — цифры ниже могут быть неполными. Обновите через минуту."
    if state.get("state") != "done":
        processed = int(state.get("processed") or 0)
        return (f"⏳ История сделок ещё загружается: страниц {int(state.get('pages') or 0)}, "
                f"сделок просмотрено {processed}. Цифры могут быть неполными.")
    return None


def build_report(scope: UserScope, kind: str, now: datetime) -> str:
    tz, tz_name = _timezone_for(scope)
    start, end = period_bounds(kind, now.astimezone(tz))
    s, e = iso(start.astimezone(timezone.utc)), iso(end.astimezone(timezone.utc))
    sold = scope.period_summary("success_at", s, e)
    items = scope.period_sold_items(s, e, MAX_ITEMS)
    sync = _sync_line(scope)
    lines = ([sync, ""] if sync else []) + [f"📊 Статистика {KIND_TITLES[kind]}",
             f"Период: {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M} ({tz_name})", "",
             _balance_line(scope, tz, tz_name), "",
             f"✅ Продано: {sold[0]} на {_money(sold[1])}"]
    for name, price, ts in items:
        moment = parse_iso(ts).astimezone(tz)
        shown = _money(price) if price is not None else "цена неизвестна"
        lines.append(f"• {(name or 'Без названия')[:60]} — {shown} ({moment:%d.%m %H:%M})")
    if sold[0] > len(items):
        lines.append(f"… и ещё {sold[0] - len(items)}")
    lines.append("")
    missing = sold[2]
    n, total, nop = scope.active_summary()          # «ждёт подтверждения» — всегда текущее состояние, не за период
    lines.append(f"⏳ Оплачено, ждёт подтверждения (сейчас): {n} на {_money(total)}")
    missing += nop
    for icon, label, column, category in (("↩️", "Возвраты (отдельно)", "refund_at", "refund"),
                                          ("🚫", "Неудачные — FAILED (отдельно)", "cancel_at", "cancelled")):
        n, total, nop = scope.period_summary(column, s, e)
        if category == "refund":
            lines.append(f"↩️ Сделки с возвратом: {n} · сохранённая сумма {_money(total)}")
            lines.append("  Фактическая сумма возврата покупателю не подтверждена.")
        else:
            lines.append(f"{icon} {label}: {n} на {_money(total)}")
        _all_count, _all_total, _all_missing_price, unknown_dates = scope.category_summary(category)
        if unknown_dates:
            lines.append(f"  ⚠️ Ещё {unknown_dates} событий без даты Playerok — не распределены по периоду")
        missing += nop
    if missing:
        lines.append(f"⚠️ Сделок без цены в данных: {missing} (в суммы не вошли)")
    lines += ["", "Это выручка, не прибыль: себестоимость не учтена."]
    return "\n".join(lines)
