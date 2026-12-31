"""Статистика продаж Playerok Assistant (без внешних зависимостей).

Правила учёта:
- одна сделка = одна запись (по ID), повтор события ничего не меняет;
- «продажа» = сделка достигла CONFIRMED; период берётся по времени подтверждения;
- PAID/SENT = «оплачено, ждёт подтверждения» (в выручку не входит);
- возврат (ROLLED_BACK) и неудачные (FAILED) хранятся отдельно, период — по времени этого события;
- неоплаченные (PENDING и неизвестные статусы) не записываются;
- выручка != прибыль: себестоимость не хранится, прибыль не считается.
Этот модуль сохраняет совместимость со старым JSON-хранилищем. Новая БД использует completed_at из ItemDeal для времени подтверждения,
если Playerok вернул это поле; при его отсутствии остаётся время получения события.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_STATS_TZ_NAME = "Asia/Bishkek"
try:
    from zoneinfo import ZoneInfo

    STATS_TZ = ZoneInfo(DEFAULT_STATS_TZ_NAME)
except Exception:  # если системная база часовых поясов отсутствует
    STATS_TZ = timezone(timedelta(hours=6))
STATS_TZ_LABEL = "Бишкек (UTC+6)"
CURRENCY = "₽"

# Статусы сделки из PlayerokAPI (enums.py, ItemDealStatus): PENDING, PAID, SENT,
# CONFIRMED, ROLLED_BACK, FAILED. PENDING не оплачен и не записывается.
# Прочие значения (библиотека допускает новые) игнорируются и пишутся в лог.
_CATEGORIES = {
    "PAID": "active",
    "SENT": "active",
    "CONFIRMED": "success",
    "ROLLED_BACK": "refund",
    "FAILED": "cancelled",  # неудачная сделка; в выручку не входит
}
_ALLOWED = {
    None: {"active", "success", "refund", "cancelled"},
    "active": {"success", "refund", "cancelled"},
    "success": {"refund"},
    "refund": set(),
    "cancelled": set(),
}
ALLOWED_TRANSITIONS = _ALLOWED  # публичный псевдоним для database.repository
KIND_TITLES = {"day": "за последние 1 день", "week": "за последние 7 дней", "month": "за последние 30 дней"}


def classify_status(status: Any) -> str | None:
    return _CATEGORIES.get(str(status or "").strip().upper())


def period_bounds(kind: str, now: datetime) -> tuple[datetime, datetime]:
    """Скользящие интервалы [now - N дней, now) в часовом поясе отчёта."""
    days_by_kind = {"day": 1, "week": 7, "month": 30}
    days = days_by_kind.get(kind)
    if days is None:
        raise ValueError(f"неизвестный период: {kind}")
    end = now.replace(microsecond=0)
    return end - timedelta(days=days), end


def _money(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".") + f" {CURRENCY}"


def _to_price(value: Any) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if price == price and price not in (float("inf"), float("-inf")) and price >= 0 else None


class SalesStats:
    def __init__(self, path: Path | str, tz: Any = STATS_TZ):
        self.path = Path(path)
        self.tz = tz
        self._lock = threading.RLock()
        self._deals: dict[str, dict[str, Any]] = {}
        self._load()

    # --- хранение ---
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            deals = data.get("deals") if isinstance(data, dict) else None
            if not isinstance(deals, dict):
                raise ValueError("нет раздела deals")
            self._deals = {str(k): v for k, v in deals.items() if isinstance(v, dict)}
        except (OSError, ValueError) as error:
            broken = self.path.with_suffix(f".corrupt-{int(time.time())}")
            logging.error("Файл статистики повреждён (%s); сохранён как %s", type(error).__name__, broken.name)
            try:
                os.replace(self.path, broken)
            except OSError:
                pass
            self._deals = {}

    def _save(self) -> bool:
        tmp = self.path.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as file:
                json.dump({"version": 1, "deals": self._deals}, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            return True
        except OSError as error:
            logging.error("Не удалось сохранить статистику: %s", type(error).__name__)
            return False

    # --- запись ---
    def record(self, deal_id: Any, name: Any, price: Any, status: Any, when: float | None = None) -> str:
        """Возвращает: new / updated / duplicate / ignored."""
        category = classify_status(status)
        deal_id = str(deal_id or "").strip()
        if not deal_id or category is None:
            if deal_id and str(status or "").strip().upper() not in ("", "PENDING"):
                logging.warning("Статистика: неизвестный статус сделки %s: %r", deal_id, status)
            return "ignored"
        ts = float(when) if when is not None else time.time()
        clean_name = " ".join(str(name or "").split())
        value = _to_price(price)
        with self._lock:
            rec = self._deals.get(deal_id)
            created = rec is None
            if created:
                rec = {"id": deal_id, "name": clean_name, "price": value, "cat": None,
                       "paid_ts": None, "success_ts": None, "refund_ts": None, "cancel_ts": None}
            current = rec.get("cat")
            if category not in _ALLOWED.get(current, set()):
                return "duplicate" if category == current else "ignored"
            rec["cat"] = category
            if category == "active":
                rec["paid_ts"] = rec.get("paid_ts") or ts
            elif category == "success":
                rec["success_ts"] = ts
                rec["paid_ts"] = rec.get("paid_ts") or ts
            elif category == "refund":
                rec["refund_ts"] = ts
            else:
                rec["cancel_ts"] = ts
            if not rec.get("name") and clean_name:
                rec["name"] = clean_name
            if rec.get("price") is None and value is not None:
                rec["price"] = value
            self._deals[deal_id] = rec
            self._save()
            return "new" if created else "updated"

    # --- отчёты ---
    def summary(self, kind: str, now: datetime | None = None) -> dict[str, Any]:
        now = now.astimezone(self.tz) if now else datetime.now(self.tz)
        start, end = period_bounds(kind, now)
        s, e = start.timestamp(), end.timestamp()

        def within(rec: dict, key: str) -> bool:
            value = rec.get(key)
            return isinstance(value, (int, float)) and s <= value < e

        with self._lock:
            recs = list(self._deals.values())
        sold = sorted((r for r in recs if within(r, "success_ts")), key=lambda r: r["success_ts"])
        waiting = [r for r in recs if r.get("cat") == "active" and within(r, "paid_ts")]
        refunds = [r for r in recs if within(r, "refund_ts")]
        cancelled = [r for r in recs if within(r, "cancel_ts")]

        def total(items: list[dict]) -> tuple[float, int]:
            return (sum(r["price"] for r in items if r.get("price") is not None),
                    sum(1 for r in items if r.get("price") is None))

        return {"kind": kind, "start": start, "end": end, "sold": sold, "waiting": waiting,
                "refunds": refunds, "cancelled": cancelled,
                "sold_total": total(sold), "waiting_total": total(waiting),
                "refund_total": total(refunds), "cancel_total": total(cancelled)}

    def format_report(self, kind: str, now: datetime | None = None, max_items: int = 40) -> str:
        data = self.summary(kind, now)
        start, end = data["start"], data["end"]
        lines = [
            f"📊 Статистика {KIND_TITLES[kind]}",
            f"Период: {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M} ({STATS_TZ_LABEL})",
            "",
        ]
        sold = data["sold"]
        lines.append(f"✅ Продано: {len(sold)} на {_money(data['sold_total'][0])}")
        for rec in sold[:max_items]:
            moment = datetime.fromtimestamp(rec["success_ts"], self.tz)
            price = _money(rec["price"]) if rec.get("price") is not None else "цена неизвестна"
            lines.append(f"• {(rec.get('name') or 'Без названия')[:60]} — {price} ({moment:%d.%m %H:%M})")
        if len(sold) > max_items:
            lines.append(f"… и ещё {len(sold) - max_items}")
        lines.append("")
        for icon, label, key, tkey in (
            ("⏳", "Оплачено, ждёт подтверждения", "waiting", "waiting_total"),
            ("↩️", "Возвраты (отдельно)", "refunds", "refund_total"),
            ("🚫", "Неудачные/отменённые — FAILED (отдельно)", "cancelled", "cancel_total"),
        ):
            if key == "refunds":
                lines.append(f"↩️ Сделки с возвратом: {len(data[key])} · сохранённая сумма {_money(data[tkey][0])}")
                lines.append("  Фактическая сумма возврата покупателю не подтверждена.")
            else:
                lines.append(f"{icon} {label}: {len(data[key])} на {_money(data[tkey][0])}")
        missing = sum(data[t][1] for t in ("sold_total", "waiting_total", "refund_total", "cancel_total"))
        if missing:
            lines.append(f"⚠️ Сделок без цены в данных: {missing} (в суммы не вошли)")
        lines += ["", "Это выручка, не прибыль: себестоимость не хранится."]
        return "\n".join(lines)
