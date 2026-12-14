"""Координатор восстановления фоновых операций после сбоев.

Восстановление всегда привязано к UserContext/UserScope. Для каждого пользователя и аккаунта
используется SQLite lease, поэтому два scheduler-прохода не могут восстанавливать одну область параллельно.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import uuid4

from core.permissions import Feature, UserContext
from database.repository import Repository, iso
from playerok.ports import PlayerokWritePort

LOCK_NAME = "operations_recovery"
LOCK_LEASE = timedelta(minutes=20)
RECOVERY_BATCH = 10


class RecoveryService:
    def __init__(self, repo: Repository, *, pricing=None, relist=None, recreate=None,
                 customer_delivery=None, auto_delivery=None):
        self.repo = repo
        self.pricing = pricing
        self.relist = relist
        self.recreate = recreate
        self.customer_delivery = customer_delivery
        self.auto_delivery = auto_delivery

    async def _renew(self, ctx: UserContext, token: str) -> bool:
        lease = iso(self.repo.clock() + LOCK_LEASE)
        return await asyncio.to_thread(ctx.scope.recovery_lock_renew, LOCK_NAME, token, lease)

    async def _attempt(self, ctx: UserContext, kind: str, key: str, action) -> tuple[Any, str]:
        attempt_id = await asyncio.to_thread(ctx.scope.operation_attempt_begin, kind, key)
        try:
            result = await action()
        except asyncio.CancelledError:
            # Оставляем started: следующий запуск увидит прерывание после перезапуска.
            raise
        except Exception as error:  # noqa: BLE001 — наружу не попадают тексты ответов и секреты
            await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "failed", type(error).__name__)
            return None, type(error).__name__
        await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "succeeded")
        return result, ""

    async def recover(self, ctx: UserContext, client: PlayerokWritePort, *, startup: bool = False) -> dict[str, Any]:
        """Проверяет зависшие записи и безопасно продолжает только идемпотентные этапы."""
        report: dict[str, Any] = {
            "status": "ok", "pricing": {}, "relist": {}, "recreate": {},
            "customer_delivery": {}, "service_delivery": 0, "errors": [],
        }
        token = uuid4().hex
        lease = iso(self.repo.clock() + LOCK_LEASE)
        acquired = await asyncio.to_thread(ctx.scope.recovery_lock_acquire, LOCK_NAME, token, lease)
        if not acquired:
            report["status"] = "busy"
            return report

        # При старте единственный экземпляр процесса уже захватил instance lock:
        # все оставшиеся sending/applying принадлежат завершившемуся процессу.
        cutoff = iso(self.repo.clock() if startup else self.repo.clock() - timedelta(minutes=30))
        try:
            if Feature.EDIT_ITEMS in ctx.enabled_features and self.pricing is not None:
                if not await self._renew(ctx, token):
                    report["status"] = "lock_lost"
                    return report
                result, error = await self._attempt(
                    ctx, "pricing", "stale_applying",
                    lambda: self.pricing.recover_stale(ctx, client, RECOVERY_BATCH, stale_before=cutoff),
                )
                report["pricing"] = result or {}
                if error:
                    report["errors"].append(f"pricing:{error}")

            if Feature.RELIST_EXPIRED in ctx.enabled_features and self.relist is not None:
                if not await self._renew(ctx, token):
                    report["status"] = "lock_lost"
                    return report
                result, error = await self._attempt(
                    ctx, "relist", "stale_operations",
                    lambda: self.relist.recover_pending(ctx, client, RECOVERY_BATCH),
                )
                report["relist"] = result or {}
                if error:
                    report["errors"].append(f"relist:{error}")

            if Feature.RECREATE_ITEMS in ctx.enabled_features and self.recreate is not None:
                if not await self._renew(ctx, token):
                    report["status"] = "lock_lost"
                    return report
                result, error = await self._attempt(
                    ctx, "recreate", "pending_operations",
                    lambda: self.recreate.recover_pending(ctx, client, RECOVERY_BATCH, force=startup),
                )
                report["recreate"] = result or {}
                if error:
                    report["errors"].append(f"recreate:{error}")

            if Feature.AUTO_DELIVERY in ctx.enabled_features and self.customer_delivery is not None:
                if not await self._renew(ctx, token):
                    report["status"] = "lock_lost"
                    return report
                result, error = await self._attempt(
                    ctx, "customer_delivery", "failed_deliveries",
                    lambda: self.customer_delivery.recover(ctx, client, force_stale=startup),
                )
                report["customer_delivery"] = result or {}
                if error:
                    report["errors"].append(f"customer_delivery:{error}")

            # Лицензии самого сервиса — отдельная owner-only выдача, не пользовательские шаблоны.
            if ctx.is_owner and self.auto_delivery is not None:
                if startup:
                    await asyncio.to_thread(self.repo.recover_stale_sending, iso(self.repo.clock()))
                due = await asyncio.to_thread(self.repo.due_deliveries, 5, RECOVERY_BATCH)
                if due:
                    if not await self._renew(ctx, token):
                        report["status"] = "lock_lost"
                        return report
                    result, error = await self._attempt(
                        ctx, "service_delivery", "due_license_deliveries",
                        lambda: self.auto_delivery.retry_due(ctx, client),
                    )
                    report["service_delivery"] = int(result or 0)
                    if error:
                        report["errors"].append(f"service_delivery:{error}")
            if report["errors"]:
                report["status"] = "partial"
            await asyncio.to_thread(ctx.scope.log, "operation_recovery", "ok" if not report["errors"] else "fail",
                                    f"startup={int(startup)};errors={len(report['errors'])}")
            return report
        finally:
            await asyncio.to_thread(ctx.scope.recovery_lock_release, LOCK_NAME, token)
