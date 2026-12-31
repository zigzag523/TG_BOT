"""Безопасная нормализация и валидация значений из внешних API.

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


def safe_observed_counter(value) -> int | None:
    """A negative observed counter is invalid/unknown, not a real zero."""
    normalized = safe_metric_int(value)
    if normalized is None:
        return None
    try:
        return normalized if Decimal(str(value).strip()) >= 0 else None
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None


def exact_positive_price(value) -> int:
    """Цена Playerok должна быть положительным целым числом; дроби не обрезаем молча."""
    try:
        amount = Decimal(str(value).replace(" ", "").replace(",", "."))
        if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value() or amount > 10**9:
            raise InvalidOperation
        return int(amount)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        raise ValueError("Цена должна быть положительным целым числом.") from None