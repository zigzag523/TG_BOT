"""Bounded, ephemeral references to local notification records.

A reference is never authority. The caller must re-authorize the Telegram
identity and exact account on each resolution. Restart/eviction is fail closed.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import re
import secrets
from threading import Lock
import time
from urllib.parse import urlencode, urlsplit, urlunsplit

_REF = re.compile(r"[A-Za-z0-9_-]{24}")


def valid_ref(value: object) -> bool:
    return isinstance(value, str) and _REF.fullmatch(value) is not None


def credential_binding(ref: str) -> str:
    return sha256(ref.encode("utf-8")).hexdigest()


def notification_url(base: str, ref: str) -> str | None:
    """Only an opaque locator in the configured HTTPS origin, never raw IDs."""
    if not valid_ref(ref) or not isinstance(base, str) or any(char.isspace() for char in base):
        return None
    try:
        parsed = urlsplit(base)
        _ = parsed.port  # Reject malformed/out-of-range port before emitting a link.
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or
                parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
            return None
        return urlunsplit((parsed.scheme, parsed.netloc, "/", urlencode({"tg_ref": ref}), ""))
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class NotificationTarget:
    user_id: int
    telegram_id: int
    connection_id: int
    account_id: str
    binding: str
    deal_id: str


class NotificationTargets:
    """24h TTL, fixed global and per-user cap; no secrets, no DB migration."""
    def __init__(self, clock=time.monotonic, *, ttl=86400, capacity=4096, per_user=128):
        self._clock, self._ttl, self._capacity, self._per_user = clock, ttl, capacity, per_user
        self._rows: OrderedDict[str, tuple[float, NotificationTarget]] = OrderedDict()
        self._lock = Lock()

    def _prune(self, now: float):
        while self._rows and next(iter(self._rows.values()))[0] <= now:
            self._rows.popitem(last=False)

    def issue(self, target: NotificationTarget) -> str:
        with self._lock:
            now = self._clock()
            self._prune(now)
            own = [key for key, (_, row) in self._rows.items() if row.user_id == target.user_id]
            if len(own) >= self._per_user:
                self._rows.pop(own[0])
            while len(self._rows) >= self._capacity:
                self._rows.popitem(last=False)
            token = secrets.token_urlsafe(18)
            while token in self._rows:
                token = secrets.token_urlsafe(18)
            self._rows[token] = (now + self._ttl, target)
            return token

    def get(self, token: str, actor: int) -> NotificationTarget | None:
        if not valid_ref(token):
            return None
        with self._lock:
            self._prune(self._clock())
            row = self._rows.get(token)
            return row[1] if row and row[1].telegram_id == actor else None
