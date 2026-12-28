"""Фильтр логов: вырезает токены и ключи, если они всё же попали в сообщение."""
from __future__ import annotations

import logging
import re

PATTERNS = (
    re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}"),                         # токен Telegram-бота
    re.compile(r"\b[A-Za-z0-9_-]{43}=(?![A-Za-z0-9])"),                    # ключ Fernet
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(
        r"(?i)([\"']?(?:token|password|passwd|secret|cookie|api[_-]?key|pepper)[\"']?\s*[=:]\s*)"
        r"(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
    ),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),   # JWT
)


def redact(text: str) -> str:
    text = re.sub(r"plk_[^\s\x22\x27]+", "[скрыто]", text)
    text = PATTERNS[0].sub("[скрыто]", text)
    text = PATTERNS[1].sub("[скрыто]", text)
    text = PATTERNS[2].sub(r"\1 [скрыто]", text)
    def hide_labeled_secret(match: re.Match[str]) -> str:
        value = match.group(2)
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            marker = value[0]
            hidden = f"{marker}[скрыто]{marker}"
        else:
            hidden = "[скрыто]"
        return f"{match.group(1)}{hidden}"

    text = PATTERNS[3].sub(hide_labeled_secret, text)
    return PATTERNS[4].sub("[скрыто]", text)


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:   # noqa: BLE001 — при ошибке форматирования не выпускаем исходные args
            record.msg, record.args = "[log message suppressed: formatting failed]", None
            return True
        clean = redact(message)
        if clean != message:
            record.msg, record.args = clean, None
        return True


def install(root: logging.Logger | None = None) -> None:
    root = root or logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, RedactFilter) for f in handler.filters):
            handler.addFilter(RedactFilter())
