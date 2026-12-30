"""Отчёты по валовой прибыли из пользовательской базы данных."""
from __future__ import annotations

from datetime import datetime, timezone

from database.repository import UserScope, iso
from modules.statistics import _timezone_for
from sales_stats import CURRENCY, KIND_TITLES, period_bounds


def _money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").rstrip("0").rstrip(".") + f" {CURRENCY}"


COMMISSION_RATES = (10, 20)          # комиссия Playerok зависит от товара: только 10% или 20%


def commission_rate(settings: dict, item_id: str | None) -> int | None:
    """Ставка комиссии товара в процентах; None — не задана (ни для товара, ни по умолчанию)."""
    by_item = settings.get("commission_by_item")
    if item_id and isinstance(by_item, dict) and by_item.get(str(item_id)) in COMMISSION_RATES:
        return int(by_item[str(item_id)])
    default = settings.get("commission_default")
    return int(default) if default in COMMISSION_RATES else None


def net_summary(rows: list[dict], settings: dict) -> dict:
    """Чистая прибыль = цена × (1 − комиссия) − себестоимость; только там, где известны все три величины."""
    out = {"commission": 0.0, "net_profit": 0.0, "net_count": 0, "no_commission": 0, "revenue_net": 0.0, "actual_fee_count": 0, "estimated_fee_count": 0, "cost_for_net": 0.0, "revenue_for_net": 0.0}
    for row in rows:
        if row["cost_price"] is None:
            continue
        fee = row.get("transaction_fee")
        if fee is None:
            rate = commission_rate(settings, row["item_id"])
            if rate is None:
                out["no_commission"] += 1
                continue
            fee = row["price"] * rate / 100
            out["estimated_fee_count"] += 1
        else:
            out["actual_fee_count"] += 1
        out["cost_for_net"] += row["cost_price"]
        out["revenue_for_net"] += row["price"]
        out["commission"] += fee
        out["net_profit"] += row["price"] - fee - row["cost_price"]
        out["revenue_net"] += row["price"] - fee      # сумма, которая реально приходит на баланс и выводится
        out["net_count"] += 1
    return out


def profit_net_breakdown(net: dict, settings: dict) -> dict:
    """Only same-deal, costed totals; withdrawal is explicitly an estimate."""
    count = int(net["net_count"])
    rate = settings.get("withdraw_fee_percent")
    valid_rate = isinstance(rate, (int, float)) and not isinstance(rate, bool) and 0 <= rate < 100
    withdrawal = net["revenue_net"] * rate / 100 if count and valid_rate else None
    return {
        "commission": round(net["commission"], 2),
        "net_profit": round(net["net_profit"], 2) if count else None,
        "net_count": count,
        "no_commission": int(net["no_commission"]),
        "actual_fee_count": int(net["actual_fee_count"]),
        "estimated_fee_count": int(net["estimated_fee_count"]),
        "revenue_for_net": round(net["revenue_for_net"], 2) if count else None,
        "cost_for_net": round(net["cost_for_net"], 2) if count else None,
        "revenue_net": round(net["revenue_net"], 2) if count else None,
        "withdraw_fee_percent": rate if valid_rate else None,
        "estimated_withdraw_fee": round(withdrawal, 2) if withdrawal is not None else None,
        "profit_after_withdrawal_estimate": round(net["net_profit"] - withdrawal, 2) if withdrawal is not None else None,
    }


def build_profit_report(scope: UserScope, kind: str, now: datetime) -> str:
    if kind not in KIND_TITLES:
        raise ValueError("Неизвестный период.")
    tz, tz_name = _timezone_for(scope)
    start, end = period_bounds(kind, now.astimezone(tz))
    start_utc = iso(start.astimezone(timezone.utc))
    end_utc = iso(end.astimezone(timezone.utc))

    totals = scope.period_profit_summary(start_utc, end_utc)
    refunds = scope.period_summary("refund_at", start_utc, end_utc)
    cancelled = scope.period_summary("cancel_at", start_utc, end_utc)
    settings = scope.get_settings()
    net = net_summary(scope.period_profit_rows(start_utc, end_utc), settings)
    wd_fee = settings.get("withdraw_fee_percent")

    lines = [
        f"💰 Финансовый отчёт {KIND_TITLES[kind]}",
        f"Период: {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M} ({tz_name})",
        "",
        f"✅ Подтверждённые продажи: {totals['sales_count']} на {_money(totals['revenue'])}",
        f"📦 Себестоимость указана: {totals['costed_count']} из {totals['sales_count']} "
        f"(всего {_money(totals['recorded_cost'])})",
        f"📈 Валовая прибыль по учтённым сделкам: {_money(totals['gross_profit'])}",
    ]
    if net["net_count"]:
        lines.append(f"💸 Комиссия Playerok: {_money(net['commission'])} (по {net['net_count']} сделкам)")
        lines.append(f"✅ Чистая прибыль: {_money(net['net_profit'])}")
        if isinstance(wd_fee, (int, float)) and 0 < wd_fee < 100:
            lines.append(f"🏦 После комиссии вывода {wd_fee:g}% (оценка): ≈{_money(net['net_profit'] - net['revenue_net'] * wd_fee / 100)}")
    if net["no_commission"]:
        lines.append(f"⚠️ Без комиссии: {net['no_commission']} — чистая прибыль не рассчитана. Задайте: /commission")
    if totals["missing_cost"]:
        lines.append(f"⚠️ Без себестоимости: {totals['missing_cost']} — прибыль по ним не рассчитана")
    if totals["missing_price"]:
        lines.append(f"⚠️ Без цены Playerok: {totals['missing_price']} — не вошли в денежные суммы")
    lines += [
        f"↩️ Возвраты за период: {refunds[0]} на {_money(refunds[1])}",
        f"🚫 Неудачные/отменённые: {cancelled[0]} на {_money(cancelled[1])}",
        "",
        "Важно: это валовая прибыль по подтверждённым продажам с указанной себестоимостью. "
        "Возвраты показаны отдельно и автоматически не вычитаются: возврат товара и восстановление его себестоимости нужно учитывать отдельно.",
        "Себестоимость: «🧾 Продажи и себестоимость» → нажмите продажу → введите число.",
    ]
    return "\n".join(lines)


def build_costing_sales_list(scope: UserScope, limit: int = 15) -> str:
    rows = scope.list_recent_confirmed_sales_for_costing(limit)
    if not rows:
        return "Подтверждённых продаж пока нет. Сначала дождитесь синхронизации истории сделок Playerok."
    lines = ["🧾 Последние продажи", "Нажмите кнопку продажи ниже и пришлите себестоимость — ID вводить не нужно."]
    for row in rows:
        deal_id = " ".join(str(row["playerok_deal_id"] or "").split())[:36]
        name = " ".join(str(row["item_name"] or "Без названия").split())[:36]
        price = "цена неизвестна" if row["price"] is None else _money(float(row["price"]))
        if row["cost_price"] is None:
            cost = "себестоимость не указана"
        else:
            cost = f"себестоимость {_money(float(row['cost_price']))}; прибыль {_money(float(row['profit']))}"
        lines.append(f"• {name} — {price}\n  {cost}")
    return "\n".join(lines)
