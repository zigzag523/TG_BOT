"""Состояние пошагового ввода (в памяти).

Вынесено из bot/service.py, чтобы application services (bot/services/*) могли создавать
диалоговое состояние без циклического импорта. Права проверяются при старте диалога и
повторно при выполнении действия; здесь хранится только ввод пользователя.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

DIALOG_TTL = timedelta(minutes=10)


@dataclass
class DialogState:
    """Пошаговый ввод вместо /cmd арг…; только в памяти, живёт DIALOG_TTL."""

    kind: str
    step: str
    expires: object
    data: dict
