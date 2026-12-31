"""Legacy schedules remain inspectable. Never acquire a client for recreation."""
from __future__ import annotations

import asyncio
import dataclasses
from datetime import timedelta
from typing import Awaitable, Callable

from core.listing_safety import ListingPolicyError
from core.permissions import Feature, UserContext
from database.models import Plan
from database.repository import iso
from modules.recreate import RecreateService

TASK_TYPE = "recreate_auto"
MIN_INTERVAL, MAX_INTERVAL = 60, 10080            # минуты
MAX_PER_RUN, MAX_PER_DAY = 5, 15                 # базовые (START); по тарифам — PLAN_LIMITS
PLAN_LIMITS = {Plan.START: (5, 15), Plan.PRO: (15, 60), Plan.ULTRA: (30, 200)}   # (за запуск, за сутки)


def limits_for(ctx: UserContext) -> tuple[int, int]:
    return (30, 500) if ctx.is_owner else PLAN_LIMITS.get(ctx.plan, (MAX_PER_RUN, MAX_PER_DAY))
DEFAULT_PER_RUN, DEFAULT_PER_DAY, DEFAULT_QUARANTINE_H, MAX_QUARANTINE_H = 1, 3, 24, 168


class RecreateSchedule:
    def __init__(self, recreate: RecreateService, repo, notify: Callable[[int, str], Awaitable[None]] | None = None,
                 busy: Callable[[int], bool] | None = None):
        self.recreate, self.repo, self.notify = recreate, repo, notify
        self.busy = busy or (lambda telegram_id: False)    # идёт ли у пользователя ручное пересоздание

    @staticmethod
    def _require(ctx: UserContext) -> None:
        for feature in (Feature.RECREATE_ITEMS, Feature.AUTOMATION_REPEAT):
            if feature not in ctx.enabled_features:
                raise PermissionError("Нужны возможности «Пересоздание» и «Повторная автоматизация».")

    async def is_active(self, ctx: UserContext) -> bool:
        return False

    async def _task(self, ctx: UserContext):
        tasks = await asyncio.to_thread(ctx.scope.list_tasks)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            return None
        for task in tasks:
            if task.task_type != TASK_TYPE:
                continue
            task_connection_id = task.settings.get("connection_id")
            if task_connection_id is None:
                if not await asyncio.to_thread(ctx.scope.bind_legacy_task_to_active_connection, task.id):
                    continue
                task_connection_id = connection_id
                task = dataclasses.replace(task, settings={**task.settings, "connection_id": int(connection_id)})
            try:
                if int(task_connection_id) == int(connection_id):
                    return task
            except (TypeError, ValueError):
                continue
        return None

    async def create(self, ctx: UserContext, interval_minutes, per_run=DEFAULT_PER_RUN, per_day=DEFAULT_PER_DAY,
                     quarantine_hours=DEFAULT_QUARANTINE_H):
        self._require(ctx)
        raise ListingPolicyError()

    async def release_quarantine(self, ctx: UserContext) -> bool:
        self._require(ctx)
        raise ListingPolicyError()

    async def status(self, ctx: UserContext) -> dict:
        self._require(ctx)
        task = await self._task(ctx)
        now = self.repo.clock()
        done_24h = await asyncio.to_thread(ctx.scope.recreate_done_count, iso(now - timedelta(hours=24)))
        blocking = await asyncio.to_thread(ctx.scope.recreate_blocking)
        return {"task": task, "done_24h": done_24h, "blocking": blocking}

    async def run_due(self, ctx: UserContext, client) -> int:
        return 0
