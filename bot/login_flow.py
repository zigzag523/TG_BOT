"""Состояние подключения аккаунта Playerok (email → код → 2FA).

Живёт только в памяти процесса: пароль не сохраняется, OTP не пишется в БД и логи.
Вынесено из bot/service.py, чтобы login-flow можно было развивать отдельно от BotService.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta

LOGIN_TTL = timedelta(minutes=10)
CONNECT_MAX_FAILURES, CONNECT_WINDOW = 5, timedelta(minutes=10)
OTP_SEND_MAX = 3          # запросов кода за окно CONNECT_WINDOW на пользователя


@dataclass
class LoginState:
    step: str                 # "email" -> "code" -> (при 2FA) "twofactor"
    expires: object
    session: object = None    # OtpSession; живёт только в памяти
    reauth_id: int | None = None   # подключение с отклонённым доступом, которое нужно заменить


def schedule_close(session) -> None:
    """Закрывает сессию OTP после ответа, не блокируя обработчик."""
    if session is None:
        return
    try:
        asyncio.get_running_loop().create_task(session.close())
    except RuntimeError:
        pass
