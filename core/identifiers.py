"""Shared identifier validators and normalizers for provider contracts."""
from __future__ import annotations

import re
from uuid import UUID

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def is_uuid(value: object) -> bool:
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def normalize_buyer_id(value: object) -> str | None:
    """Canonicalize UUID buyer IDs; keep non-UUID provider IDs case-sensitive."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return str(UUID(raw))
    except (AttributeError, TypeError, ValueError):
        return raw[:128]
