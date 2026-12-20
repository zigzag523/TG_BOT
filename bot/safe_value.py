"""Безопасная нормализация значений из внешних API.

Playerok возвращает счётчики как числа, строки или null. Молчаливое усечение дроби или
выдача отсутствующего значения за ноль искажает статистику, поэтому такой helper живёт
отдельно от сервисов: им пользуются и Telegram-, и Mini App-сценарии.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

MAX_SQLITE_INT = 9_223_372_036_854_775_807


def safe_metric_int(value) -> int | None:
    """Безопасно нормализует целочисленные счётчики Playerok без усечения дробей."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
        if (not number.is_finite() or number != number.to_integral_value()
                or number > MAX_SQLITE_INT):
            return None
        return max(0, int(number))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
