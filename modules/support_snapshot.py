"""Pure allowlist for a seller-reviewed, manually copied support snapshot."""
from __future__ import annotations

from datetime import datetime, timezone
import re

DOMAINS = {"sales": "deals", "catalog": "catalog", "wallet": "wallet_first_page",
           "reviews": "reviews", "buyers": "buyer_enrichment"}
STATES = {"fresh", "stale", "partial", "blocked", "unknown", "never"}
ERRORS = {"auth", "forbidden", "rate_limited", "transient", "disabled", "not_connected", "connection", "unknown"}
CONNECTION = {"active", "auth_failed", "error", "disabled", "pending"}


def _timestamp(value, now):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None or dt > now:
            return None
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError):
        return None


def support_snapshot(now: datetime, reference: str, connection_status: str, rows: list[dict], version: str) -> str:
    """Never serialize arbitrary payloads, raw errors, IDs, names or financial values."""
    now = now.astimezone(timezone.utc)
    ref = reference if isinstance(reference, str) and re.fullmatch(r"[a-f0-9]{12}", reference) else "unknown"
    version = version if isinstance(version, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", version) else "unknown"
    status = connection_status if isinstance(connection_status, str) and connection_status in CONNECTION else "unknown"
    lines = ["TG_BOT support snapshot v1", f"ref: {ref}", f"app_version: {version}",
             f"generated_utc: {now.strftime('%Y-%m-%dT%H:%M:%SZ')}",
             f"local_connection_state: {status}", "source: saved_local_metadata (not live verification)"]
    by_domain = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        key = row.get("domain")
        if isinstance(key, str) and key in DOMAINS and key not in by_domain:
            by_domain[key] = row
    for key, label in DOMAINS.items():
        row = by_domain.get(key)
        if row is None:
            continue
        raw = row.get("status")
        state = raw if isinstance(raw, str) and raw in STATES else "unknown"
        parts = [f"{label}: {state}"]
        for field in ("last_success", "last_attempt"):
            stamp = _timestamp(row.get(field), now)
            if stamp:
                parts.append(f"{field}={stamp}")
        error = row.get("error")
        if isinstance(error, str) and error in ERRORS:
            parts.append(f"error={error}")
        lines.append("; ".join(parts))
    lines.append("No raw logs, credentials, account identifiers, personal data or amounts.")
    return "\n".join(lines)
