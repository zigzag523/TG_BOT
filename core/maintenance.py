"""Периодическое обслуживание БД: rollup метрик и ретенция журналов."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from database.repository import iso

log = logging.getLogger(__name__)

DEFAULT_METRIC_KEEP_DAYS = 7
DEFAULT_LOG_KEEP_DAYS = 180
DEFAULT_EVENT_KEEP_DAYS = 180
DEFAULT_BATCH = 5000
DEFAULT_MAX_BATCHES = 20


async def run_retention(
    repo,
    now: datetime,
    *,
    metric_keep_days: int = DEFAULT_METRIC_KEEP_DAYS,
    log_keep_days: int = DEFAULT_LOG_KEEP_DAYS,
    event_keep_days: int = DEFAULT_EVENT_KEEP_DAYS,
    batch: int = DEFAULT_BATCH,
    max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict:
    """Сворачивает старые снимки метрик и чистит старые журналы пакетами.

    Снимки метрик сначала агрегируются в ``item_metric_daily`` и только затем
    удаляются; история не пропадает. Журналы (operation_logs, processed_events)
    старше ретенции удаляются ограниченными пакетами, чтобы не держать
    длинную блокировку записи.
    """
    metric_cutoff = iso(now - timedelta(days=max(1, int(metric_keep_days))))
    rolled = 0
    for _ in range(max(1, int(max_batches))):
        count = await asyncio.to_thread(repo.rollup_item_metric_batch, metric_cutoff, batch)
        rolled += count
        if count < batch:
            break

    log_cutoff = iso(now - timedelta(days=max(1, int(log_keep_days))))
    logs_deleted = 0
    for _ in range(max(1, int(max_batches))):
        count = await asyncio.to_thread(repo.prune_operation_logs_batch, log_cutoff, batch)
        logs_deleted += count
        if count < batch:
            break

    event_cutoff = iso(now - timedelta(days=max(1, int(event_keep_days))))
    events_deleted = 0
    for _ in range(max(1, int(max_batches))):
        count = await asyncio.to_thread(repo.prune_processed_events_batch, event_cutoff, batch)
        events_deleted += count
        if count < batch:
            break
    report = {"metrics_rolled": rolled, "logs_deleted": logs_deleted, "events_deleted": events_deleted}
    if any(report.values()):
        log.info("retention: metrics_rolled=%d logs_deleted=%d events_deleted=%d",
                 rolled, logs_deleted, events_deleted)
    return report
