"""Deterministic seller insights and conservative sales forecast built only from stored facts.

No external LLM, no fabricated metrics: recommendations include evidence and missing-data notes.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any


def build_sales_forecast(rows: list[dict[str, Any]], today: date, *, history_days: int = 28) -> dict[str, Any]:
    """Simple trend-adjusted 7-day baseline. It is a planning estimate, not a guarantee."""
    days = max(14, min(int(history_days), 56))
    start = today - timedelta(days=days - 1)
    by_day: dict[str, dict[str, float]] = {}
    for row in rows:
        raw_day = str(row.get("day") or "")
        try:
            parsed = date.fromisoformat(raw_day[:10])
        except ValueError:
            continue
        if not start <= parsed <= today:
            continue
        by_day[parsed.isoformat()] = {
            "sales": max(0.0, float(row.get("sales_count") or 0)),
            "revenue": max(0.0, float(row.get("revenue") or 0)),
            "priced": max(0.0, float(row.get("priced_count") or 0)),
        }
    series = [by_day.get((start + timedelta(days=i)).isoformat(),
                         {"sales": 0.0, "revenue": 0.0, "priced": 0.0})
              for i in range(days)]
    last = series[-7:]
    previous = series[-14:-7]
    last_sales = sum(day["sales"] for day in last)
    previous_sales = sum(day["sales"] for day in previous)
    last_revenue = sum(day["revenue"] for day in last)
    previous_revenue = sum(day["revenue"] for day in previous)
    total_sales = sum(day["sales"] for day in series)
    active_days = sum(day["sales"] > 0 for day in series)

    if total_sales < 3:
        return {
            "available": False, "reason": "Для прогноза нужно минимум 3 подтверждённые продажи за период.",
            "history_days": days, "sales_in_history": int(total_sales), "active_days": active_days,
            "daily": [{"day": (start + timedelta(days=i)).isoformat(), "sales": int(row["sales"]),
                       "revenue": round(row["revenue"], 2)} for i, row in enumerate(series)],
        }

    if previous_sales > 0:
        trend = last_sales / previous_sales
    elif last_sales > 0:
        trend = 1.15
    else:
        trend = 0.75
    # Ограничиваем влияние короткого периода, чтобы один большой заказ не раздул прогноз.
    factor = max(0.75, min(1.25, trend))
    predicted_sales = max(0, round((last_sales / 7) * 7 * factor))
    # Revenue forecast is shown only when every recent confirmed sale has a known price.
    # Partial historical pricing must not be presented as a complete revenue estimate.
    priced_last = sum(day["priced"] for day in last)
    revenue_available = last_sales > 0 and priced_last == last_sales
    predicted_revenue = round(last_revenue * factor, 2) if revenue_available else None
    raw_change = ((last_sales - previous_sales) / previous_sales * 100) if previous_sales else None
    confidence = "high" if days >= 28 and active_days >= 12 and total_sales >= 15 else \
        "medium" if active_days >= 6 and total_sales >= 7 else "low"
    return {
        "available": True, "period_days": days, "forecast_days": 7,
        "sales_next_7_days": predicted_sales, "revenue_next_7_days": predicted_revenue,
        "last_7_sales": int(last_sales), "previous_7_sales": int(previous_sales),
        "change_percent": round(raw_change, 1) if raw_change is not None else None,
        "trend_factor": round(factor, 3), "confidence": confidence,
        "active_days": active_days, "sales_in_history": int(total_sales),
        "daily": [{"day": (start + timedelta(days=i)).isoformat(), "sales": int(row["sales"]),
                   "revenue": round(row["revenue"], 2)} for i, row in enumerate(series)],
        "disclaimer": "Оценка по подтверждённым продажам; не учитывает будущий спрос и изменения рынка.",
    }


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
    if forecast.get("available") and change is not None and change <= -25:
        insights.append({
            "kind": "sales_trend", "severity": "warning", "title": "Продажи снизились",
            "message": "Количество подтверждённых продаж за последние 7 дней ниже предыдущей недели. Проверьте цены и активность карточек.",
            "evidence": f"Изменение к предыдущей неделе: {change:+.1f}%.",
        })
    elif forecast.get("available") and change is not None and change >= 25:
        insights.append({
            "kind": "sales_trend", "severity": "success", "title": "Продажи растут",
            "message": "Последние 7 дней лучше предыдущей недели. Проверьте остатки и готовность автовыдачи.",
            "evidence": f"Изменение к предыдущей неделе: {change:+.1f}%.",
        })
    if not insights:
        insights.append({
            "kind": "healthy", "severity": "success", "title": "Критичных рекомендаций нет",
            "message": "На доступных данных не найдено выраженных проблем. Продолжайте следить за счётчиками, остатками и прибылью.",
            "evidence": "Анализ основан на синхронизированных карточках и подтверждённых сделках.",
        })
    return insights[:8]
