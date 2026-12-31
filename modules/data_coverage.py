"""Conservative read-only projection of persisted shop synchronization evidence."""
from __future__ import annotations

from datetime import datetime, timezone


def _stamp(value, now: datetime) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            return None
        moment = moment.astimezone(timezone.utc)
        return moment if moment <= now else None
    except (ValueError, OverflowError):
        return None


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z") if moment else None


def build_data_coverage(settings: dict, now: datetime, domains: set[str], connection_status: str) -> list[dict]:
    """Only emit allowlisted metadata, never payloads or external queries.

    A historical success marker is not proof that the current dataset is complete.
    For sources without a trustworthy last-attempt marker, leave it unknown.
    """
    now = now.astimezone(timezone.utc)
    settings = settings if isinstance(settings, dict) else {}
    rows: list[dict] = []

    def add(domain, basis, *, success=None, attempt=None, partial=False, age_limit=3600,
            error=None, unknown=False):
        last_success, last_attempt = _stamp(success, now), _stamp(attempt, now)
        if connection_status != "active":
            status = "blocked"
            error = {
                "auth_failed": "auth", "disabled": "disabled", "pending": "not_connected",
            }.get(connection_status, "connection")
        elif error in ("auth", "forbidden", "rate_limited"):
            status = "blocked"
        elif partial:
            status = "partial"
        elif last_success and (now - last_success).total_seconds() > age_limit:
            status = "stale"
        elif error or unknown or last_attempt:
            # An attempt, even if recent, does not establish a complete scan.
            status = "unknown"
        elif last_success:
            status = "fresh"
        else:
            status = "never" if success is None and attempt is None else "unknown"
        rows.append({
            "domain": domain, "status": status, "basis": basis,
            "last_success": _iso(last_success), "last_attempt": _iso(last_attempt),
            "error": error,
        })

    if "sales" in domains:
        sync = settings.get("sales_sync")
        sync = sync if isinstance(sync, dict) else {}
        state = sync.get("state")
        partial = bool(settings.get("sales_sync_cursor")) or state in ("partial", "running")
        add("sales", "history_scan", success=sync.get("at") if state == "done" else None,
            partial=partial,
            unknown=bool(sync and state not in ("done", "partial", "running")))
    if "catalog" in domains:
        # Existing marker proves a full past pass only. Subsequent failed/short
        # passes don't clear it, so even a recent marker cannot prove freshness.
        add("catalog", "last_full_catalog_scan", success=settings.get("own_items_catalog_synced_at"),
            unknown=settings.get("own_items_catalog_synced_at") is not None)
    if "wallet" in domains:
        cache = settings.get("seller_transactions_cache")
        cache = cache if isinstance(cache, dict) else {}
        # Only first page is cached. Don't infer completion from has_next=False.
        add("wallet", "first_wallet_page", success=cache.get("cached_at"),
            partial=bool(cache.get("has_next") or cache.get("incomplete")),
            unknown=bool(cache), age_limit=3600)
    if "reviews" in domains:
        err = settings.get("seller_review_sync_error")
        error = {
            "ClientAuthError": "auth", "ClientForbidden": "forbidden",
            "ClientRateLimited": "rate_limited", "ClientTransientError": "transient",
        }.get(err if isinstance(err, str) else "", "unknown" if err else None)
        add("reviews", "last_review_scan", success=settings.get("seller_review_sync_at"),
            partial=bool(settings.get("seller_review_sync_cursor")
                         or settings.get("seller_review_sync_partial") is True),
            error=error)
    if "buyers" in domains:
        # The CRM marker is a bounded enrichment pass (possibly empty), not
        # sales history or full profile coverage.
        add("buyers", "buyer_enrichment_attempt", attempt=settings.get("buyer_crm_sync_at"))
    return rows
