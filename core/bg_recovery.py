"""Фоновый проход восстановления незавершённых операций.

Задача не должна блокировать запуск Telegram-бота: сетевой connect/recovery
по каждому подключению выполняется ограниченным пулом и общим дедлайном.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable

from core.permissions import AccessDenied, Feature

log = logging.getLogger(__name__)

RECOVERY_FEATURES: tuple[Feature, ...] = (
    Feature.EDIT_ITEMS,
    Feature.RELIST_EXPIRED,
    Feature.AUTO_DELIVERY,
)


async def recover_connections(
    repo,
    perms,
    manager,
    recovery,
    *,
    startup: bool = False,
    concurrency: int = 2,
    deadline_seconds: float | None = None,
    features: Iterable[Feature] = RECOVERY_FEATURES,
) -> int:
    """Восстанавливает операции по подключениям с ограниченной параллельностью.

    Возвращает число подключений, для которых recovery был вызван. При
    превышении ``deadline_seconds`` оставшиеся задачи отменяются; незавершённые
    доменные операции остаются в persisted state и будут сверены повторно.
    """
    rows = await asyncio.to_thread(repo.list_retryable_connections)
    if not rows:
        return 0
    allowed_features = tuple(f for f in features if f != Feature.RECREATE_ITEMS)
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    recovered = 0
    lock = asyncio.Lock()

    async def one(connection_id: int, _user_id: int, telegram_id: int) -> None:
        nonlocal recovered
        async with semaphore:
            ctx = None
            for feature in allowed_features:
                try:
                    candidate = await asyncio.to_thread(perms.authorize, telegram_id, feature, audit=False)
                except AccessDenied:
                    continue
                ctx = candidate.for_connection(connection_id)
                break
            if ctx is None or not any(f in ctx.enabled_features for f in allowed_features):
                return
            try:
                client = await manager.get_client(ctx, connection_id)
                report = await recovery.recover(ctx, client, startup=startup)
                if report.get("status") == "busy":
                    return
                async with lock:
                    recovered += 1
                if report.get("errors"):
                    log.warning("operation recovery partial user_id=%s connection_id=%s errors=%d",
                                ctx.user_id, connection_id, len(report["errors"]))
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — одно подключение не должно ронять проход
                log.warning("operation recovery failed connection_id=%s: %s",
                            connection_id, type(error).__name__)

    tasks = [asyncio.create_task(one(*row), name=f"recovery:{row[0]}") for row in rows]
    if deadline_seconds is None:
        await asyncio.gather(*tasks)
        return recovered

    deadline = max(0.0, float(deadline_seconds))
    done, pending = await asyncio.wait(tasks, timeout=deadline)
    for task in pending:
        task.cancel()
    if pending:
        log.warning("operation recovery deadline exceeded: completed=%d pending=%d", len(done), len(pending))
        await asyncio.gather(*pending, return_exceptions=True)
    for task in done:
        error = task.exception() if not task.cancelled() else None
        if error is not None:
            log.warning("operation recovery task failed: %s", type(error).__name__)
    return recovered
