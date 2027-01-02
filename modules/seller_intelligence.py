"""Deterministic seller insights and conservative sales forecast built only from stored facts.

No external LLM, no fabricated metrics: recommendations include evidence and missing-data notes.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from typing import Any


def _recorded_scenario(last: float, previous: float) -> tuple[int, float]:
    trend = last / previous if previous > 0 else (1.15 if last > 0 else 0.75)
    factor = max(0.75, min(1.25, trend))
    return max(0, round(last * factor)), factor


def _observed_backtest(series: list[dict[str, Any]]) -> dict[str, Any]:
    """Rolling-origin diagnostic against recorded counts, NOT actual demand or coverage."""
    errors, naive_errors = [], []
    for origin in range(14, len(series) - 6):
        previous = sum(row["sales"] for row in series[origin-14:origin-7])
        last = sum(row["sales"] for row in series[origin-7:origin])
        if last + previous < 3:
            continue
        actual_records = sum(row["sales"] for row in series[origin:origin+7])
        estimate, _ = _recorded_scenario(last, previous)
        errors.append(abs(estimate - actual_records))
        naive_errors.append(abs(last - actual_records))
    windows = len(errors)
    # Overlapping seven-day windows are not independent; do not infer intervals/confidence.
    return {"target": "local_record_counts", "windows": windows,
            "available": windows >= 4,
            "model_mae": round(sum(errors) / windows, 2) if windows >= 4 else None,
            "naive_mae": round(sum(naive_errors) / windows, 2) if windows >= 4 else None,
            "overlapping_windows": True, "retrospective_current_snapshot": True}


def build_sales_forecast(rows: list[dict[str, Any]], today: date, *, history_days: int = 28) -> dict[str, Any]:
    """Heuristic scenario for persisted records, not a verified forecast of demand.

    `today` is the last closed UTC day selected by the caller. Missing days mean
    no recorded rows, not zero actual sales; no completeness or event-time proof.
    """
    days = max(14, min(int(history_days), 56))
    start = today - timedelta(days=days - 1)
    by_day: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            parsed = date.fromisoformat(str(row.get("day") or ""))
        except ValueError:
            continue
        if not start <= parsed <= today:
            continue
        sales = max(0, int(row.get("sales_count") or 0))
        priced = max(0, int(row.get("priced_count") or 0))
        gross = max(0, int(row.get("gross_count") or 0))
        raw_amount = row.get("revenue")
        amount_valid = type(raw_amount) in (int, float) and math.isfinite(raw_amount) and raw_amount >= 0
        by_day[parsed.isoformat()] = {"sales": sales, "revenue": float(raw_amount) if amount_valid else 0.0,
                                     "priced": priced, "gross": gross if amount_valid else 0,
                                     "observed": sales > 0}
    # Zero is only a count of rows in this local record series. Do not publish it
    # as sales for a day with no records; no coverage evidence exists.
    series = [by_day.get((start + timedelta(days=i)).isoformat(),
                         {"sales": 0, "revenue": 0.0, "priced": 0, "gross": 0, "observed": False})
              for i in range(days)]
    last, previous = series[-7:], series[-14:-7]
    last_sales = sum(day["sales"] for day in last)
    previous_sales = sum(day["sales"] for day in previous)
    total_sales = sum(day["sales"] for day in series)
    active_days = sum(day["sales"] > 0 for day in series)
    observed_days = sum(day["observed"] for day in series)
    result = {"coverage": "observed_only", "source": "local_success_records", "date_basis": "stored_success_at",
              "history_start": start.isoformat(), "history_end": today.isoformat(), "period_days": days,
              "history_days": days, "active_days": active_days, "observed_days": observed_days,
              "amount_basis": "gross_local_model_only",
              "sales_in_history": total_sales, "last_7_sales": last_sales, "previous_7_sales": previous_sales,
              "confidence": None, "backtest": _observed_backtest(series),
              "daily": [{"day": (start + timedelta(days=i)).isoformat(),
                         "sales": row["sales"] if row["observed"] else None,
                         "revenue": round(row["revenue"], 2) if row["observed"] and row["sales"] == row["priced"] == row["gross"] else None}
                        for i, row in enumerate(series)]}
    if total_sales < 3:
        return {**result, "available": False, "reason": "Для сценария нужно минимум 3 локальные записи о продажах за период."}
    predicted_sales, factor = _recorded_scenario(last_sales, previous_sales)
    # A stored price may be net or gross. Only known comparable gross rows enter
    # the amount scenario, never a mix or a zero substituted for an unknown value.
    last_revenue = sum(day["revenue"] for day in last)
    priced_last = sum(day["priced"] for day in last)
    gross_last = sum(day["gross"] for day in last)
    predicted_revenue = round(last_revenue * factor, 2) if last_sales > 0 and priced_last == gross_last == last_sales and math.isfinite(last_revenue * factor) else None
    raw_change = (last_sales - previous_sales) / previous_sales * 100 if previous_sales else None
    return {**result, "available": True, "forecast_days": 7,
            "sales_next_7_days": predicted_sales, "revenue_next_7_days": predicted_revenue,
            "change_percent": round(raw_change, 1) if raw_change is not None else None,
            "trend_factor": round(factor, 3),
            "disclaimer": "Сценарий по локальным записям и сохранённым датам (UTC). Полнота истории и точное время событий не подтверждены. Это не прогноз фактического спроса или выручки."}


def build_seller_insights(*, analytics: dict[str, Any], forecast: dict[str, Any],
                          profit: dict[str, Any] | None, expired_count: int,
                          commission_configured: bool) -> list[dict[str, str]]:
    """Rule-based recommendations with explicit metric evidence."""
    insights: list[dict[str, str]] = []
    raw_views = analytics.get("views_total")
    views = int(raw_views) if isinstance(raw_views, (int, float)) else None
    conversion = analytics.get("conversion_percent")
    raw_no_deals = analytics.get("high_views_no_deals_count")
    no_deals = int(raw_no_deals) if isinstance(raw_no_deals, (int, float)) else None
    if no_deals:
        insights.append({
            "kind": "conversion", "severity": "info",
            "title": "Проверьте наблюдаемые счётчики карточек",
            "message": f"{no_deals} карточек имеют счётчик просмотров от 30 и нулевой счётчик сделок. Период и смысл счётчиков не доказаны; проверьте данные вручную.",
            "evidence": f"Просмотров по каталогу: {views if views is not None else 'нет данных'}; наблюдаемых сделок на 100 просмотров: {conversion if conversion is not None else 'нет данных'}.",
        })
    if raw_views is None and analytics.get("items_count"):
        insights.append({
            "kind": "views_unavailable", "severity": "info",
            "title": "Playerok не вернул счётчики просмотров",
            "message": "Нельзя считать отсутствие счётчика нулём. Счётчики просмотров и сделок появятся, когда API Playerok вернёт эти поля.",
            "evidence": f"Карточек в каталоге: {analytics.get('items_count')}; просмотренных счётчиков: {analytics.get('views_known_count', 0)}.",
        })
    if expired_count:
        insights.append({
            "kind": "inventory", "severity": "warning", "title": "Есть истёкшие карточки",
            "message": f"Найдено {expired_count} карточек со статусом EXPIRED. Проверьте их актуальность перед перевыставлением.",
            "evidence": f"EXPIRED: {expired_count}.",
        })
    if profit and int(profit.get("missing_cost") or 0) > 0:
        insights.append({
            "kind": "profit", "severity": "info", "title": "Заполните себестоимость",
            "message": "Часть чистой прибыли не рассчитывается, потому что для продаж не указана себестоимость.",
            "evidence": f"Без себестоимости: {int(profit['missing_cost'])} продаж.",
        })
    if profit and not commission_configured:
        insights.append({
            "kind": "commission", "severity": "info", "title": "Настройте комиссию",
            "message": "Для точного расчёта чистой прибыли укажите ставку комиссии в настройках финансов.",
            "evidence": "Без известной комиссии чистая прибыль не рассчитывается.",
        })
    change = forecast.get("change_percent")
    if forecast.get("available") and change is not None and abs(change) >= 25:
        insights.append({
            "kind": "sales_trend", "severity": "info", "title": "Число записей о продажах изменилось",
            "message": "Сравниваются локально сохранённые записи за две недели UTC. Полнота истории не доказана; проверьте синхронизацию и фактические продажи перед решениями.",
            "evidence": f"Изменение числа записей к предыдущей неделе: {change:+.1f}%.",
        })
    if not insights:
        insights.append({
            "kind": "healthy", "severity": "info", "title": "Нет наблюдений для рекомендации",
            "message": "Это не подтверждает отсутствие проблем. Проверьте полноту истории, остатки и прибыль.",
            "evidence": "Доступны только локально сохранённые записи и снимки карточек.",
        })
    return insights[:8]
