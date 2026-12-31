"""Validation of seller-declared local calendar references. No external lookups."""
from datetime import date, timedelta
import re
import unicodedata
from urllib.parse import urlsplit

CALENDAR_SLOTS = 30
MAX_EVENT_DAYS = 366
_PRIVATE_PATH = {"token", "auth", "login", "session", "invite", "private", "apikey", "secret", "credentials", "password"}
_SECRETISH = re.compile(r"(?i)(?:\b(?:api[_ -]?key|password|access[_ -]?token|secret|otp)\b|пароль|[A-Za-z0-9_-]{32,})")


def _manual_text(value):
    if not isinstance(value, str) or any(unicodedata.category(ch).startswith("C") for ch in value):
        raise ValueError("invalid_calendar_text")
    text = " ".join(value.split())
    if (not 1 <= len(text) <= 80 or any(ch in text for ch in "<>@=")
            or "://" in text or _SECRETISH.search(text)):
        raise ValueError("invalid_calendar_text")
    return text


def _public_reference(value):
    if (not isinstance(value, str) or not 9 <= len(value) <= 200
            or any(not 33 <= ord(ch) <= 126 for ch in value)):
        raise ValueError("invalid_calendar_source")
    # URL is a plain, unresolved seller reference. Reject auth/query/fragment,
    # local addresses, encoded data and long/token-like path segments.
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        port = url.port
    except ValueError:
        raise ValueError("invalid_calendar_source") from None
    if (url.scheme != "https" or not host or url.username is not None or url.password is not None
            or port is not None or url.netloc.lower() != host.lower() or url.query or url.fragment or "?" in value or "#" in value
            or not re.fullmatch(r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}", host)
            or host.lower().endswith((".local", ".internal", ".localhost", ".test", ".invalid"))
            or not re.fullmatch(r"[A-Za-z0-9._~/-]*", url.path)
            or any(part in {".", ".."} or part.lower() in _PRIVATE_PATH or len(part) > 64 or _SECRETISH.search(part)
                   for part in url.path.split("/"))):
        raise ValueError("invalid_calendar_source")
    return f"https://{host.lower()}{url.path}"


def calendar_entry(value, today: date):
    """Calendar UTC date only, explicit human input; no event verification."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"title", "category", "event_date", "source_url"}:
        raise ValueError("invalid_calendar_entry")
    value_date = value["event_date"]
    if not isinstance(value_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value_date):
        raise ValueError("invalid_calendar_date")
    try:
        selected = date.fromisoformat(value_date)
    except ValueError:
        raise ValueError("invalid_calendar_date") from None
    if not today <= selected <= today + timedelta(days=MAX_EVENT_DAYS):
        raise ValueError("invalid_calendar_date")
    return {"title": _manual_text(value["title"]), "category": _manual_text(value["category"]),
            "event_date": value_date, "source_url": _public_reference(value["source_url"])}


def calendar_brief(rows, today: date):
    """Relevance by calendar date only; never an external fact or demand forecast."""
    slots = []
    for row in rows:
        event = row.get("event")
        if event is not None:
            try:
                delta = (date.fromisoformat(event["event_date"]) - today).days
                relevance = "past" if delta < 0 else "today" if delta == 0 else "upcoming"
            except (TypeError, ValueError):
                delta, relevance = None, "unknown"
            event = {**event, "relevance": relevance, "days_until": delta, "source_status": "seller_declared_unverified"}
        slots.append({**row, "event": event})
    return {"today_utc": today.isoformat(), "slots": slots, "coverage": "manual_only",
            "forecast": None, "max_days": MAX_EVENT_DAYS}
