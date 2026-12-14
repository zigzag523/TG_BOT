"""Снимок локального состояния очередей и незавершённых операций пользователя."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from core.permissions import Feature, UserContext
from database.models import Task
from database.repository import Repository, iso


@dataclass(frozen=True)
class OperationsHealthSnapshot:
    connection_label: str
    connection_status: str
    enabled_tasks: int = 0
    paused_tasks: int = 0
    task_errors: int = 0
    price_pending: int = 0
    price_failed: int = 0
    relist_attention: int = 0
    recreate_attention: int = 0
    delivery_attention: int = 0
    listing_attention: int = 0
    competitor_watches: int = 0
    failures_24h: int = 0
    failure_breakdown: tuple[tuple[str, int], ...] = ()
    recovery_failed: int = 0
    recovery_unknown: int = 0
    recovery_interrupted: int = 0


@dataclass(frozen=True)
class OperationsHistoryEntry:
    operation: str
    result: str
    created_at: str


@dataclass(frozen=True)
class RadarIncident:
    incident_key: str
    severity: str
    title: str
    description: str
    item_count: int
    status: str
    first_seen_at: str
    last_seen_at: str
    resolved_at: str | None = None


class OperationsHealthService:
    """Только чтение UserScope; не обращается к Playerok и не трогает секреты."""

    def __init__(self, repo: Repository):
        self.repo = repo

    @staticmethod
    def _task_matches_connection(task: Task, connection_id: int | None, active_count: int) -> bool:
        saved = task.settings.get("connection_id") if isinstance(task.settings, dict) else None
        if saved is None:
            # Старые задачи без привязки показываем только при одном аккаунте, чтобы не
            # приписать их произвольно выбранному магазину в multi-account профиле.
            return active_count <= 1
        try:
            return connection_id is not None and int(saved) == int(connection_id)
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _task_failed(settings: dict[str, Any]) -> bool:
        result = settings.get("last_result")
        if isinstance(result, dict):
            return bool(result.get("error") or result.get("failed") or result.get("read_error"))
        return isinstance(result, str) and result.startswith("error:")

    async def recent_history(self, ctx: UserContext, limit: int = 15) -> tuple[OperationsHistoryEntry, ...]:
        """Последние события без details: содержимое, токены и внутренние тексты ошибок не выдаются."""
        bounded = min(30, max(1, int(limit)))
        rows = await asyncio.to_thread(ctx.scope.recent_operation_summaries, bounded)
        return tuple(OperationsHistoryEntry(
            operation=str(row.get("operation") or "operation")[:64],
            result=str(row.get("result") or "fail")[:16],
            created_at=str(row.get("created_at") or "")[:32],
        ) for row in rows)

    async def refresh_radar(self, ctx: UserContext, snapshot: OperationsHealthSnapshot) -> tuple[RadarIncident, ...]:
        """Сверяет локальные агрегаты и сохраняет уникальные инциденты в UserScope."""
        candidates: list[dict[str, Any]] = []

        def add(key: str, severity: str, title: str, description: str, count: int) -> None:
            if count > 0:
                candidates.append({
                    "incident_key": key, "severity": severity, "title": title,
                    "description": description, "item_count": count,
                })

        if snapshot.connection_label and snapshot.connection_status.startswith("🔴"):
            add("playerok_connection", "critical", "Проблема подключения Playerok",
                "Проверьте авторизацию и состояние подключения перед запуском автоматизаций.", 1)
        add("delivery_attention", "critical", "Требует проверки автовыдача",
            "Есть выдачи с ошибкой или неизвестным результатом. Не повторяйте отправку без сверки сделки.",
            snapshot.delivery_attention)
        add("listing_unknown", "high", "Неизвестный результат публикации",
            "Проверьте карточки на Playerok перед повторной публикацией.", snapshot.listing_attention)
        add("relist_attention", "high", "Незавершённое перевыставление EXPIRED",
            "Сверьте фактический статус карточек на Playerok до повторного запуска.", snapshot.relist_attention)
        add("recreate_attention", "high", "Незавершённое пересоздание карточек",
            "Проверьте исходную и новую карточку; не запускайте повторно вслепую.", snapshot.recreate_attention)
        add("price_failed", "medium", "Ошибки изменения цены",
            "Откройте очередь цен и проверьте актуальную цену карточек.", snapshot.price_failed)
        add("automation_errors", "medium", "Ошибки автоматизаций",
            "Проверьте последние результаты задач и их настройки.", snapshot.task_errors)
        add("recovery_interrupted", "high", "Восстановление прервано",
            "После перезапуска остались незавершённые попытки. Проверьте состояние карточек и очередей.",
            snapshot.recovery_interrupted)
        add("recovery_unknown", "high", "Неизвестный результат восстановления",
            "Recovery не смог подтвердить исход. Не повторяйте отправки и публикации без сверки на Playerok.",
            snapshot.recovery_unknown)
        add("recovery_failed", "medium", "Не удалось восстановить операцию",
            "Проверьте доступность Playerok; новая попытка будет зафиксирована отдельно.",
            snapshot.recovery_failed)

        rows = await asyncio.to_thread(ctx.scope.sync_seller_radar_incidents, candidates)
        return tuple(RadarIncident(
            incident_key=str(row["incident_key"]), severity=str(row["severity"]),
            title=str(row["title"]), description=str(row["description"]),
            item_count=int(row["item_count"]), status=str(row["status"]),
            first_seen_at=str(row["first_seen_at"]), last_seen_at=str(row["last_seen_at"]),
            resolved_at=row.get("resolved_at"),
        ) for row in rows)

    async def snapshot(self, ctx: UserContext) -> OperationsHealthSnapshot:
        connections, tasks = await asyncio.gather(
            asyncio.to_thread(ctx.scope.list_connections),
            asyncio.to_thread(ctx.scope.list_tasks),
        )
        active = next((row for row in connections if row.id == ctx.scope.connection_id), None)
        if active is None and ctx.scope.connection_id is None and len(connections) == 1:
            active = connections[0]
        label = ""
        status = "не подключён"
        if active is not None:
            label = f"аккаунт #{active.id}"
            status = {
                "active": "🟢 активно",
                "pending": "🟡 ожидает подключения",
                "auth_failed": "🔴 доступ отклонён Playerok",
                "error": "🔴 ошибка подключения",
                "disabled": "⚪ отключён",
            }.get(active.status, "неизвестно")

        task_rows = [task for task in tasks if self._task_matches_connection(
            task, ctx.scope.connection_id, len(connections))]
        enabled_tasks = sum(1 for task in task_rows if task.enabled)
        paused_tasks = sum(1 for task in task_rows if not task.enabled)
        task_errors = sum(1 for task in task_rows if task.enabled and self._task_failed(task.settings))

        since = iso(self.repo.clock() - timedelta(hours=24))
        counts = await asyncio.to_thread(ctx.scope.operations_health_counts, since)
        failure_rows = await asyncio.to_thread(ctx.scope.operation_failure_breakdown, since, 8)
        recovery_counts = await asyncio.to_thread(
            ctx.scope.operation_attempts_attention, iso(self.repo.clock() - timedelta(minutes=15))
        )
        features = ctx.enabled_features
        return OperationsHealthSnapshot(
            connection_label=label,
            connection_status=status,
            enabled_tasks=enabled_tasks if Feature.AUTOMATION_REPEAT in features else 0,
            paused_tasks=paused_tasks if Feature.AUTOMATION_REPEAT in features else 0,
            task_errors=task_errors if Feature.AUTOMATION_REPEAT in features else 0,
            price_pending=counts["price_pending"] if Feature.EDIT_ITEMS in features else 0,
            price_failed=counts["price_failed"] if Feature.EDIT_ITEMS in features else 0,
            relist_attention=counts["relist_attention"] if Feature.RELIST_EXPIRED in features else 0,
            recreate_attention=counts["recreate_attention"] if Feature.RECREATE_ITEMS in features else 0,
            delivery_attention=counts["delivery_attention"] if Feature.AUTO_DELIVERY in features else 0,
            listing_attention=counts["listing_attention"] if Feature.EXCEL_IMPORT_LISTING in features else 0,
            competitor_watches=counts["competitor_watches"] if Feature.COMPETITOR_PRICES in features else 0,
            failures_24h=counts["failures_24h"],
            failure_breakdown=tuple((str(row["operation"]), int(row["count"])) for row in failure_rows),
            recovery_failed=recovery_counts["failed"],
            recovery_unknown=recovery_counts["unknown"],
            recovery_interrupted=recovery_counts["interrupted"],
        )
