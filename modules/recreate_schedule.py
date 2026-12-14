"""Пересоздание по расписанию: суточный лимит, карантин после ошибки, блокировка при неясном исходе.

Работает поверх RecreateService.run_older_items (те же шаги: копия → публикация → APPROVED → сверка → удаление старой).
Правила остановки (удаление необратимо, поэтому любая неясность — стоп):
- создать расписание можно только после хотя бы одного успешного ручного пересоздания у пользователя;
- не стартует, пока есть операции started/unknown/created/published/approved (возможна копия-дубль на Playerok);
  такие операции разбирает /recreate_retry либо владелец вручную (/recreate_ack);
- суточный лимит считается по завершённым (done) пересозданиям за 24 ч, включая ручные;
- любая ошибка записи (failed) → карантин: base * 2^(подряд−1) часов, максимум 168; во время карантина запусков нет;
- ошибки только чтения и лимит запросов Playerok карантин не включают (ничего не записывалось).
НЕ ПРОВЕРЕНО на живом Playerok: сначала проверьте ручное пересоздание на одной карточке.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import timedelta
from typing import Any, Awaitable, Callable

from core.connections import ClientAuthError, ClientError, ClientRateLimited
from core.permissions import Feature, UserContext
from database.models import Plan
from database.repository import iso, parse_iso
from modules.recreate import RecreateInputError, RecreateService, age_days_from_settings

log = logging.getLogger(__name__)
TASK_TYPE = "recreate_auto"
MIN_INTERVAL, MAX_INTERVAL = 60, 10080            # минуты
MAX_PER_RUN, MAX_PER_DAY = 5, 15                 # базовые (START); по тарифам — PLAN_LIMITS
PLAN_LIMITS = {Plan.START: (5, 15), Plan.PRO: (15, 60), Plan.ULTRA: (30, 200)}   # (за запуск, за сутки)


def limits_for(ctx: UserContext) -> tuple[int, int]:
    return (30, 500) if ctx.is_owner else PLAN_LIMITS.get(ctx.plan, (MAX_PER_RUN, MAX_PER_DAY))
DEFAULT_PER_RUN, DEFAULT_PER_DAY, DEFAULT_QUARANTINE_H, MAX_QUARANTINE_H = 1, 3, 24, 168


def _int_in(value: Any, low: int, high: int, name: str) -> int:
    text = str(value).strip()
    if not text.isdigit() or not low <= int(text) <= high:
        raise RecreateInputError(f"{name}: целое число от {low} до {high}.")
    return int(text)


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

    async def _tell(self, ctx: UserContext, text: str, dedup_key: str | None = None) -> None:
        if self.notify is None:
            return
        if dedup_key and not await asyncio.to_thread(ctx.scope.claim_event, "recreate_auto_notice", dedup_key):
            return
        try:
            await self.notify(ctx.telegram_id, text)
        except asyncio.CancelledError:
            raise
        except Exception:   # noqa: BLE001 — уведомление не должно ломать расписание
            if dedup_key:
                await asyncio.to_thread(ctx.scope.release_event, "recreate_auto_notice", dedup_key)

    async def is_active(self, ctx: UserContext) -> bool:
        """Есть включённое расписание (дёшево, без обращения к Playerok)."""
        task = await self._task(ctx)
        return task is not None and task.enabled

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
        interval = _int_in(interval_minutes, MIN_INTERVAL, MAX_INTERVAL, "Интервал (мин)")
        max_run, max_day = limits_for(ctx)
        per_run = _int_in(per_run, 1, max_run, "За запуск")
        per_day = _int_in(per_day, 1, max_day, "За сутки")
        hours = _int_in(quarantine_hours, 1, MAX_QUARANTINE_H, "Карантин (ч)")
        if per_run > per_day:
            raise RecreateInputError("Лимит за запуск не может быть больше лимита за сутки.")
        if await self._task(ctx) is not None:
            raise RecreateInputError("Расписание уже есть (/recreate_auto_status). Удалите его: /automation_del ID.")
        if await asyncio.to_thread(ctx.scope.recreate_done_count) == 0:
            raise RecreateInputError("Сначала выполните вручную хотя бы одно пересоздание (/recreate 1) и проверьте результат на Playerok.")
        settings = {"connection_id": ctx.scope.connection_id, "interval_minutes": interval,
                    "per_run": per_run, "per_day": per_day, "quarantine_hours": hours,
                    "consecutive_failures": 0, "quarantine_until": None,
                    "next_run_at": iso(self.repo.clock() + timedelta(minutes=interval))}
        task = await asyncio.to_thread(ctx.scope.create_task, TASK_TYPE, settings, True)
        await asyncio.to_thread(ctx.scope.log, "recreate_auto_create", "ok", f"task={task.id}")
        return task

    async def release_quarantine(self, ctx: UserContext) -> bool:
        """Снять карантин вручную (после проверки причины). Блокировка по незавершённым операциям остаётся."""
        self._require(ctx)
        task = await self._task(ctx)
        if task is None:
            return False
        settings = dict(task.settings, quarantine_until=None, consecutive_failures=0)
        await asyncio.to_thread(ctx.scope.update_task_settings, task.id, settings)
        await asyncio.to_thread(ctx.scope.log, "recreate_auto_release", "ok", f"task={task.id}")
        return True

    async def status(self, ctx: UserContext) -> dict:
        self._require(ctx)
        task = await self._task(ctx)
        now = self.repo.clock()
        done_24h = await asyncio.to_thread(ctx.scope.recreate_done_count, iso(now - timedelta(hours=24)))
        blocking = await asyncio.to_thread(ctx.scope.recreate_blocking)
        return {"task": task, "done_24h": done_24h, "blocking": blocking}

    async def run_due(self, ctx: UserContext, client) -> int:
        """1 — запуск выполнен (с любым итогом), 0 — не пора/заблокировано/карантин."""
        if Feature.RECREATE_ITEMS not in ctx.enabled_features or Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
            return 0
        task = await self._task(ctx)
        if task is None or not task.enabled:
            return 0
        st, now = dict(task.settings), self.repo.clock()
        try:
            if parse_iso(str(st.get("next_run_at"))) > now:
                return 0
            quarantined = bool(st.get("quarantine_until")) and parse_iso(str(st["quarantine_until"])) > now
        except ValueError:
            return 0
        if quarantined or self.busy(ctx.telegram_id):
            return 0
        interval = max(MIN_INTERVAL, min(int(st.get("interval_minutes", 360)), MAX_INTERVAL))
        st.update(next_run_at=iso(now + timedelta(minutes=interval)), last_run_at=iso(now))
        await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)     # сдвиг до вызова API: нет параллельного старта

        blocking = await asyncio.to_thread(ctx.scope.recreate_blocking)
        if blocking:
            st["last_result"] = {"blocked": len(blocking)}
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
            await self._tell(ctx, f"⏸ Авто-пересоздание приостановлено: незавершённых операций {len(blocking)}. "
                                  "Проверьте /recreate_retry и черновики на Playerok; если копии нет — /recreate_ack ID.",
                             f"blocked:{now.date()}")
            return 0
        left = int(st.get("per_day", DEFAULT_PER_DAY)) - await asyncio.to_thread(
            ctx.scope.recreate_done_count, iso(now - timedelta(hours=24)))
        if left <= 0:
            st["last_result"] = {"daily_limit": True}
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
            return 0
        age = age_days_from_settings(await asyncio.to_thread(ctx.scope.get_settings))
        take = min(int(st.get("per_run", DEFAULT_PER_RUN)), left)
        try:
            protected = {str(r["item_id"]) for r in await asyncio.to_thread(ctx.scope.list_customer_delivery_items)
                         if str(r["item_id"]) != "*"}
            candidates, _checked, _trunc = await self.recreate.find_older_than(client, take, protected, age, ctx=ctx)
        except ClientAuthError:
            raise
        except ClientRateLimited:
            st["last_result"] = {"rate_limited": True}
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
            return 0
        except ClientError as error:                                       # чтение: записей не было → без карантина
            st["last_result"] = {"read_error": type(error).__name__}
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
            await self._tell(ctx, "⚠️ Авто-пересоздание: не удалось прочитать список товаров, повторю в следующий запуск.",
                             f"read:{now.date()}")
            return 0
        if not candidates:
            st["last_result"] = {"found": 0}
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
            return 1
        rep = await self.recreate.run_older_items(ctx, client, [c["id"] for c in candidates], age_days=age)
        rate_limited = "ограничил" in rep.get("stopped", "")
        st["last_result"] = {"done": len(rep["done"]), "failed": len(rep["failed"]), "skipped": len(rep["skipped"]),
                             "stopped": str(rep.get("stopped", ""))[:120]}
        if rep["failed"]:
            fails = int(st.get("consecutive_failures", 0)) + 1
            hours = min(MAX_QUARANTINE_H, int(st.get("quarantine_hours", DEFAULT_QUARANTINE_H)) * 2 ** (fails - 1))
            st.update(consecutive_failures=fails, quarantine_until=iso(now + timedelta(hours=hours)))
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
            await asyncio.to_thread(ctx.scope.log, "recreate_auto", "fail", f"done={len(rep['done'])};failed={len(rep['failed'])}")
            reasons = "\n".join(f"• {old}: {why}"[:160] for old, why in rep["failed"][:3])
            await self._tell(ctx, f"⛔ Авто-пересоздание остановлено: карантин {hours} ч.\n{reasons}\n"
                                  "Проверьте карточки на Playerok. Снять карантин: /recreate_unquarantine")
        else:
            if not rate_limited:
                st["consecutive_failures"] = 0
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
            await asyncio.to_thread(ctx.scope.log, "recreate_auto", "ok", f"done={len(rep['done'])};skipped={len(rep['skipped'])}")
        return 1
