"""Отчёты по валовой прибыли из пользовательской базы данных."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from core.sale_amounts import SaleAmounts, sale_amounts, verified_credit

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



def net_summary(rows: list[dict], settings: dict, *, estimate_fees: bool = False) -> dict:
    """Costed credits only. Estimates are opt-in for hypothetical gross prices."""
    cost = credit = fees = gross = Decimal(0)
    actual = estimated = net_only = unknown = 0
    receipt_count = estimated_cost_count = actual_contribution_count = 0
    actual_contribution = Decimal(0)
    for row in rows:
        if row["cost_price"] is None:
            continue
        price, fee, received = sale_amounts(row)
        receipt_minor = row.get("receipt_minor")
        receipt = (row.get("cost_basis") == "receipt" and type(receipt_minor) is int
                   and 0 <= receipt_minor <= 9999999999)
        row_cost = Decimal(receipt_minor) / 100 if receipt else Decimal(str(row["cost_price"]))
        if receipt:
            receipt_count += 1
            confirmed_credit = verified_credit(row)
            # A local send receipt is cost evidence, never refund/settlement proof.
            if row.get("intact_sale") == 1 and confirmed_credit is not None:
                actual_contribution += confirmed_credit - row_cost
                actual_contribution_count += 1
        else:
            estimated_cost_count += 1
        if received is None and estimate_fees and price is not None:
            rate = commission_rate(settings, row.get("item_id"))
            if rate is not None:
                fee = price * rate / 100
                received = price - fee
                estimated += 1
        elif fee is not None:
            actual += 1
        if received is None:
            unknown += 1
            continue
        if fee is None:
            net_only += 1
        else:
            fees += fee
            gross += price
        credit += received
        cost += row_cost
    count = actual + estimated + net_only
    # Gross and fee totals must cover the same sales as the reported credit.
    return {
        "commission": float(fees) if count and not net_only else None,
        "revenue_for_net": float(gross) if count and not net_only else None,
        "net_profit": float(credit - cost) if count else None,
        "revenue_net": float(credit) if count else None,
        "cost_for_net": float(cost) if count else None,
        "net_count": count, "no_commission": unknown, "net_only_count": net_only,
        "actual_fee_count": actual, "estimated_fee_count": estimated,
        "receipt_cost_count": receipt_count, "estimated_cost_count": estimated_cost_count,
        "actual_contribution_count": actual_contribution_count,
        "actual_contribution": float(actual_contribution) if actual_contribution_count else None,
    }


def profit_net_breakdown(net: dict, settings: dict) -> dict:
    """Only same-deal, costed totals; withdrawal is explicitly an estimate."""
    count = int(net["net_count"])
    rate = settings.get("withdraw_fee_percent")
    valid_rate = isinstance(rate, (int, float)) and not isinstance(rate, bool) and 0 <= rate < 100
    withdrawal = net["revenue_net"] * rate / 100 if count and valid_rate else None
    return {
        "commission": round(net["commission"], 2) if net["commission"] is not None else None,
        "net_only_count": net["net_only_count"],
        "net_profit": round(net["net_profit"], 2) if count else None,
        "net_count": count,
        "no_commission": int(net["no_commission"]),
        "actual_fee_count": int(net["actual_fee_count"]),
        "estimated_fee_count": int(net["estimated_fee_count"]),
        "receipt_cost_count": int(net["receipt_cost_count"]),
        "estimated_cost_count": int(net["estimated_cost_count"]),
        "actual_contribution_count": int(net["actual_contribution_count"]),
        "actual_contribution": (round(net["actual_contribution"], 2)
                                if net["actual_contribution"] is not None else None),
        "revenue_for_net": round(net["revenue_for_net"], 2) if net["revenue_for_net"] is not None else None,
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
        f"✅ Подтверждённые продажи: {totals['sales_count']}" +
        (f" на {_money(totals['revenue'])}" if totals["revenue"] is not None else " (общая сумма до комиссии неизвестна)"),
        f"📦 Себестоимость указана: {totals['costed_count']} из {totals['sales_count']} "
        f"(всего {_money(totals['recorded_cost'])})",
    ]
    if totals.get("receipt_cost_count") or totals.get("estimated_cost_count"):
        lines.append(f"Склад по актам выдачи: {totals.get('receipt_cost_count', 0)}; "
                     f"ручная/плановая себестоимость (оценка): {totals.get('estimated_cost_count', 0)}.")
    if totals["gross_profit"] is not None:
        lines.append(f"📈 Валовая прибыль по учтённым сделкам: {_money(totals['gross_profit'])}")
    if net["net_count"]:
        if net["net_only_count"]:
            lines.append(f"💸 Известно только зачисление, без размера комиссии: {net['net_only_count']}")
        else:
            lines.append(f"💸 Комиссия Playerok: {_money(net['commission'])} (по {net['net_count']} сделкам)")
        lines.append(f"Зачислено по {net['net_count']} сделкам: {_money(net['revenue_net'])}")
        lines.append(f"✅ Чистая прибыль: {_money(net['net_profit'])} (по учтённым затратам, до сверки возвратов)")
        if isinstance(wd_fee, (int, float)) and 0 < wd_fee < 100:
            lines.append(f"🏦 После комиссии вывода {wd_fee:g}% (оценка): ≈{_money(net['net_profit'] - net['revenue_net'] * wd_fee / 100)}")
    if net["actual_contribution_count"]:
        lines.append(f"Подтверждённый вклад после комиссии и фактической себестоимости склада: "
                     f"{_money(net['actual_contribution'])} "
                     f"({net['actual_contribution_count']} из {totals['sales_count']} продаж)")
    if totals["sales_count"] and net["actual_contribution_count"] < totals["sales_count"]:
        lines.append("⚠️ Фактическая прибыль подтверждена не по всем продажам: "
                     "ручная себестоимость, неизвестное зачисление или возврат не являются точным расчётом.")
    if net["no_commission"]:
        lines.append(f"⚠️ Без подтверждённого зачисления: {net['no_commission']} — чистая прибыль не рассчитана.")
    if totals["missing_cost"]:
        lines.append(f"⚠️ Без себестоимости: {totals['missing_cost']} — прибыль по ним не рассчитана")
    if totals["missing_price"]:
        lines.append(f"⚠️ Без цены Playerok: {totals['missing_price']} — не вошли в денежные суммы")
    lines += [
        f"↩️ Сделки с возвратом за период: {refunds[0]} · сохранённая сумма {_money(refunds[1])}",
        f"🚫 Неудачные/отменённые: {cancelled[0]} на {_money(cancelled[1])}",
        "",
        "Прибыль учитывает только подтверждённые продажи с известной себестоимостью. "
        "Фактическая сумма возврата покупателю и возврат комиссии не подтверждены; возвраты показаны отдельно и автоматически не вычитаются.",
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
