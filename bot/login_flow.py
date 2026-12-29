"""Private Telegram login state. Never keep the submitted key here."""
from dataclasses import dataclass
from datetime import datetime, timedelta

LOGIN_TTL = timedelta(minutes=10)
CONNECT_MAX_FAILURES, CONNECT_WINDOW = 5, timedelta(minutes=10)


@dataclass(frozen=True)
class LoginState:
    expires: datetime
    reauth_id: int | None = None
