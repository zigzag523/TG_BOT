"""Безопасная диагностика ошибок: без email, кодов, токенов и cookie.

Вынесено из bot/service.py, чтобы любой сервис (включая вынесенные application services)
логировал и объяснял ошибки одинаково и без риска утечки секретов в чат или консоль.
"""
from __future__ import annotations

import logging
import re

from bot.replies import GENERIC_ERROR

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


def safe_traceback(error: BaseException) -> str:
    """Только файлы/строки/функции: без текста ошибки и локальных значений (email/OTP/cookies)."""
    import traceback

    frames = traceback.extract_tb(error.__traceback__)
    return " <- ".join(f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}"
                       for frame in frames[-8:]) or "no-traceback"


def safe_error_detail(error: BaseException) -> str:
    """Короткая диагностическая деталь без email, OTP и значений секретов."""
    status = getattr(error, "status_code", None)
    code = str(getattr(error, "code", "") or "")
    if isinstance(status, int):
        code = re.sub(r"[^A-Za-z0-9_.-]", "", code)[:48]
        return f"HTTP_{status}" + (f"_{code}" if code else "")
    if isinstance(error, (TypeError, AttributeError, ImportError, ModuleNotFoundError,
                          OSError, RuntimeError)):
        detail = str(error)[:180]
        detail = re.sub(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", "[email]", detail, flags=re.I)
        detail = re.sub(r"\b\d{4,8}\b", "[code]", detail)
        detail = re.sub(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", "[credential]", detail)
        detail = re.sub(r"(?i)\b(token|access|refresh|cookie|secret|password|authorization)\b\s*[:=]\s*[^\s,;]+",
                        r"\1=[hidden]", detail)
        detail = re.sub(r"[A-Za-z0-9_-]{32,}", "[credential]", detail)
        return re.sub(r"\s+", " ", detail).strip()[:140] or type(error).__name__
    return type(error).__name__


def otp_reason(error: Exception) -> str:
    """Безопасная причина для пользователя и консоли: без email, кода и текста исходной ошибки."""
    text = str(error)
    code = getattr(error, "code", "")
    if text.startswith("HTTP "):
        return text + (f", {code}" if code else "")
    name = type(error).__name__ if not text else text
    if "Connect" in name or "Network" in name:
        return "нет соединения с Playerok (сервер недоступен из вашей сети)"
    if "Timeout" in name:
        return "нет ответа от Playerok (таймаут)"
    return name[:60]


def connect_error_reply(stage, error: BaseException):
    """Безопасный код ошибки виден в чате, даже если пользователь не видит консоль."""
    from bot.replies import Reply

    safe_stage = re.sub(r"[^a-z0-9_]", "_", str(stage).casefold())[:32].upper()
    error_name = re.sub(r"[^A-Za-z0-9_]", "", type(error).__name__)[:32].upper() or "ERROR"
    return Reply(f"{GENERIC_ERROR}\nКод диагностики: CONNECT_{safe_stage}_{error_name}", delete_source=True)


def log_connect_failure(stage, error: BaseException) -> None:
    log.error("Playerok connect failed stage=%s exception=%s detail=%s traceback=%s",
              stage, type(error).__name__, safe_error_detail(error), safe_traceback(error))
