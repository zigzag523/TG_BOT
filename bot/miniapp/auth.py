"""Server-side verification of Telegram Mini App initData."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl


class MiniAppAuthError(Exception):
    """Invalid, expired, or malformed Telegram Mini App initData."""


@dataclass(frozen=True)
class TelegramWebAppIdentity:
    telegram_id: int
    first_name: str
    last_name: str = ""
    username: str = ""
    language_code: str = ""
    auth_date: int = 0


def validate_init_data(
    raw_init_data: str,
    bot_token: str,
    *,
    max_age_seconds: int = 3600,
    now: int | None = None,
) -> TelegramWebAppIdentity:
    """Validate raw ``Telegram.WebApp.initData`` using Telegram's bot-token HMAC scheme.

    Never accept a Telegram ID from a separate request field. The ID returned here is
    sourced only from the user object covered by the verified signature.
    """
    if not isinstance(raw_init_data, str) or not raw_init_data or len(raw_init_data.encode("utf-8")) > 8192:
        raise MiniAppAuthError("invalid_init_data")
    if not isinstance(bot_token, str) or not bot_token:
        raise MiniAppAuthError("auth_unavailable")

    try:
        pairs = parse_qsl(raw_init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=50)
    except (ValueError, UnicodeError):
        raise MiniAppAuthError("invalid_init_data") from None
    data: dict[str, str] = {}
    for key, value in pairs:
        if not key or key in data:
            raise MiniAppAuthError("invalid_init_data")
        data[key] = value

    received_hash = data.pop("hash", "")
    if len(received_hash) != 64:
        raise MiniAppAuthError("signature_missing")
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash.lower()):
        raise MiniAppAuthError("signature_invalid")

    try:
        auth_date = int(data.get("auth_date", ""))
        user = json.loads(data.get("user", ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        raise MiniAppAuthError("invalid_user") from None
    if not isinstance(user, dict):
        raise MiniAppAuthError("invalid_user")
    raw_telegram_id = user.get("id")
    if isinstance(raw_telegram_id, bool) or not isinstance(raw_telegram_id, int) or raw_telegram_id <= 0:
        raise MiniAppAuthError("invalid_user")
    telegram_id = raw_telegram_id

    current = int(time.time()) if now is None else int(now)
    age = current - auth_date
    if auth_date <= 0 or age < -60 or age > int(max_age_seconds):
        raise MiniAppAuthError("init_data_expired")

    def _text(name: str, limit: int) -> str:
        value = user.get(name, "")
        return value[:limit] if isinstance(value, str) else ""

    return TelegramWebAppIdentity(
        telegram_id=telegram_id,
        first_name=_text("first_name", 128),
        last_name=_text("last_name", 128),
        username=_text("username", 64),
        language_code=_text("language_code", 16),
        auth_date=auth_date,
    )
