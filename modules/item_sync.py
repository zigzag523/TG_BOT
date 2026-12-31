from __future__ import annotations

import asyncio
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable

from core.connections import ClientTransientError
from core.permissions import UserContext

log = logging.getLogger(__name__)
ALL_STATUSES = ("APPROVED", "EXPIRED", "DRAFT", "SOLD")
PAGE_DELAY = 0.15
APPROVAL_CONCURRENCY = 3
MAX_PAGES = 60               # защита от бесконечного курсора

# Details are opt-in only for fresh metric snapshots, never ordinary catalog pages.
METRIC_DETAIL_LIMIT = 8
METRIC_DETAIL_TIMEOUT = 12
_METRIC_ITEM_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def _observed_metric(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        count = Decimal(str(value).strip())
        if not count.is_finite() or count < 0 or count != count.to_integral_value() or count > 2**63 - 1:
            return None
        return int(count)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None


async def enrich_missing_metric_pairs(client, items: list[dict]) -> None:
    """Bounded enrichment of a *fresh* own-catalog pass; no guesses or cache backfill.

    SDK list profiles may omit counters while full owned-item reads expose them.
    Both counters must be observed together on the exact same detail. No public
    slug searches, no retry here, no new reads for complete rows. Every run is
    bounded even if every card lacks counters or Playerok is unavailable.
    """
    detail = getattr(client, "get_item", None)
    if not callable(detail):
        return
    missing = [row for row in items if isinstance(row, dict)
               and _METRIC_ITEM_ID.fullmatch(str(row.get("id") or ""))
               and any(_observed_metric(row.get(key)) is None
                       for key in ("views_counter", "deals_counter"))]
    # Active cards are the most relevant to sellers; avoid starting with
    # drafts/sold cards where the fields may legitimately be unavailable.
    missing.sort(key=lambda row: row.get("status") != "APPROVED")
    seen = set()
    attempts = 0
    try:
        async with asyncio.timeout(METRIC_DETAIL_TIMEOUT):
            for row in missing:
                item_id = str(row["id"])
                if item_id in seen:
                    continue
                seen.add(item_id)
                attempts += 1
                fresh = await detail(item_id)
                if isinstance(fresh, dict) and str(fresh.get("id")) == item_id:
                    views = _observed_metric(fresh.get("views_counter"))
                    deals = _observed_metric(fresh.get("deals_counter"))
                    if views is not None and deals is not None:
                        row.update(views_counter=views, deals_counter=deals)
                if attempts >= METRIC_DETAIL_LIMIT:
                    break
    except Exception as error:  # noqa: BLE001 — retain genuinely observed partial data
        log.debug("item_metric_details: %s", type(error).__name__)


class ItemSync:
    def __init__(self, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self._sleep = sleep
        self._locks: dict[int, asyncio.Lock] = {}

    async def run(self, ctx: UserContext, client, statuses: tuple[str, ...] = ALL_STATUSES,
                  progress: Callable[[str], Awaitable[None]] | None = None) -> int:
        """Обновляет кэш. Неполная пагинация не приводит к очистке старых записей."""
        lock = self._locks.setdefault(ctx.user_id, asyncio.Lock())
        async with lock:
            known = await asyncio.to_thread(ctx.scope.items_cache_known)
            total = 0
            all_completed = True
            complete_catalog: dict[str, dict] = {}
            for status in statuses:
                started = await asyncio.to_thread(ctx.scope.items_cache_clock)
                cursor, complete, pages = None, False, 0
                seen_ids: set[str] = set()
                seen_cursors: set[str] = set()
                status_total: int | None = None
                for _ in range(MAX_PAGES):
                    page = await client.list_my_items(status, cursor, 24)
                    if not isinstance(page, dict):
                        raise ClientTransientError("Playerok вернул некорректную страницу товаров.")
                    page_rows = page.get("items")
                    page_rows = page_rows if isinstance(page_rows, list) else []
                    rows = [dict(row) for row in page_rows if isinstance(row, dict) and row.get("id")]
                    for row in rows:
                        complete_catalog[str(row["id"])[:128]] = row
                    page_ids = {str(row["id"]) for row in rows}
                    seen_ids.update(page_ids)
                    next_total = page.get("total")
                    try:
                        status_total = max(0, int(next_total)) if next_total is not None else status_total
                    except (TypeError, ValueError, OverflowError):
                        pass

                    need_dates = [row for row in rows if status == "APPROVED"
                                  and not row.get("approval_date") and not known.get(str(row["id"]))]
                    if need_dates:
                        semaphore = asyncio.Semaphore(APPROVAL_CONCURRENCY)
                        resolved = 0

                        async def get_date(row: dict) -> tuple[str, str | None]:
                            nonlocal resolved
                            async with semaphore:
                                value = await client.get_item_approval_date(str(row["id"]))
                            resolved += 1
                            if progress and (resolved % 5 == 0 or resolved == len(need_dates)):
                                await progress(
                                    f"⏳ Читаю товары {status}: {total + len(rows)}…\n"
                                    f"Даты новых карточек: {resolved}/{len(need_dates)}"
                                )
                            return str(row["id"]), value

                        dates = await asyncio.gather(*(get_date(row) for row in need_dates), return_exceptions=True)
                        for result in dates:
                            if isinstance(result, BaseException):
                                raise result
                            item_id, approval_date = result
                            row = next(row for row in rows if str(row["id"]) == item_id)
                            row["approval_date"] = approval_date

                    await asyncio.to_thread(ctx.scope.items_cache_upsert, rows)
                    total += len(rows)
                    pages += 1
                    if progress:
                        await progress(f"⏳ Читаю товары {status}: {total}… · страниц: {pages}")

                    next_cursor = page.get("end_cursor")
                    has_next = bool(page.get("has_next"))
                    cursor_returned = (isinstance(next_cursor, str) and bool(next_cursor)
                                       and len(next_cursor) <= 512)
                    cursor_is_valid = (cursor_returned and next_cursor != cursor
                                       and next_cursor not in seen_cursors)
                    if (not has_next and cursor_returned and not cursor_is_valid and len(rows) >= 24):
                        raise ClientTransientError("Playerok не продвинул курсор каталога.")
                    # Иногда API отдаёт hasNextPage=False, хотя totalCount и курсор
                    # однозначно указывают на следующую страницу.
                    if (not has_next and cursor_is_valid
                            and ((status_total is not None and len(seen_ids) < status_total)
                                 or len(rows) >= 24)):
                        has_next = True
                    if not has_next:
                        if status_total is not None and len(seen_ids) < status_total:
                            raise ClientTransientError(
                                "Playerok сообщил о дополнительных товарах, но не вернул новый курсор."
                            )
                        complete = True
                        break
                    if not cursor_is_valid:
                        raise ClientTransientError("Playerok вернул некорректный курсор каталога.")
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                    await self._sleep(PAGE_DELAY)

                if complete:
                    await asyncio.to_thread(ctx.scope.items_cache_prune, status, started)
                else:
                    all_completed = False
                    log.warning("Синхронизация товаров неполная: status=%s pages=%s", status, pages)

            # Этот маркер используется только для полного набора всех статусов.
            # Короткий или частичный проход не должен выдавать кэш за полный каталог.
            if all_completed and tuple(statuses) == ALL_STATUSES:
                # The same complete pass feeds a fresh metrics snapshot. This lets
                # Mini App analytics reuse catalog data instead of replaying every
                # Playerok page on each open.
                if complete_catalog:
                    try:
                        items = list(complete_catalog.values())
                        await enrich_missing_metric_pairs(client, items)
                        await asyncio.to_thread(ctx.scope.save_item_metric_snapshots, items)
                    except Exception as error:  # noqa: BLE001 — cache warming must not fail item sync
                        log.warning("item_sync_metric_snapshot: %s", type(error).__name__)
                synced_at = await asyncio.to_thread(ctx.scope.items_cache_clock)
                await asyncio.to_thread(ctx.scope.update_settings, {
                    "own_items_catalog_synced_at": synced_at,
                })
            return total
