"""Форматирование чисел и времени для сообщений пользователю.

Вынесено из bot/service.py, чтобы вынесенные application services показывали деньги и время
одинаково: «1 234 ₽» и «2026-12-20 10:00 UTC».
"""
from __future__ import annotations


def fmt_money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").rstrip("0").rstrip(".") + " ₽"


def fmt_time(value: str | None) -> str:
    return value.replace("T", " ").replace("Z", " UTC") if value else "—"
