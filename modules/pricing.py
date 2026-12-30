"""Очередь изменения цен и автоматические скидки.

Цена меняется только через очередь (price_changes): запись применяется, если актуальная цена товара всё ещё равна
old_price (ручные правки на площадке не перезаписываются). Результат проверяется перечитыванием карточки; установка цены
идемпотентна, поэтому неудачные попытки повторяются с backoff, но не более MAX_ATTEMPTS. Скидки — задачи automation_tasks
типа auto_discount: шаг в процентах, не ниже минимальной цены, шаг пропускается, если товар недавно продавался.
НЕ ПРОВЕРЕНО на живом Playerok: изменение цены через edit_item.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Awaitable, Callable

from core.listing_safety import QUANTITY_ITEM_NOTICE, QuantityItemError, is_quantity_item, require_standard_item
from core.connections import ClientAuthError, ClientError, ClientRateLimited
from core.permissions import Feature, UserContext
from modules.profit import commission_rate
from database.repository import iso, parse_iso

MAX_ATTEMPTS, BATCH, STALE_APPLYING = 5, 10, timedelta(minutes=30)
WRITE_PAUSE = 2.0
MAX_STEP_PERCENT, MIN_INTERVAL_HOURS, MAX_INTERVAL_HOURS, MAX_RULES = 50, 1, 24 * 90, 50
DISCOUNT_TASK = "auto_discount"


class PricingInputError(ValueError):
    pass


def to_price(value) -> int:
    try:
        d = Decimal(str(value).replace(" ", "").replace(",", "."))
        if not d.is_finite() or d <= 0 or d != d.to_integral_value() or d > 10**9:
            raise InvalidOperation
        return int(d)
    except (InvalidOperation, ValueError, TypeError):
        raise PricingInputError("Цена должна быть положительным целым числом.") from None


def discounted_price(price: int, percent: int, floor: int) -> int | None:
    """Следующая цена или None, если ниже floor опускаться некуда."""
    if price <= floor:
        return None
    new = max(floor, price * (100 - percent) // 100)
    return new if new < price else max(floor, price - 1)


def _same(a, b) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except (InvalidOperation, ValueError):
        return False


class PricingService:
    def __init__(self, repo, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.repo, self._sleep = repo, sleep

    @staticmethod
    def _need(ctx: UserContext, *features: Feature) -> None:
        for f in features:
            if f not in ctx.enabled_features:
                raise PermissionError("Функция не включена для вашей подписки.")

    # --- очередь ---
    async def enqueue(self, ctx: UserContext, client, item_id: str, price, reason: str = "manual") -> int:
        self._need(ctx, Feature.EDIT_ITEMS)
        new = to_price(price)
        item = await client.get_item(str(item_id))                    # owner-check
        if is_quantity_item(item):
            raise PricingInputError(QUANTITY_ITEM_NOTICE)
        if item.get("price") is None:
            raise PricingInputError("Не известна текущая цена товара.")
        old = to_price(item["price"])
        if str(item.get("status") or "").upper() == "APPROVED" and new > old:
            raise PricingInputError(
                "Playerok не поддерживает повышение цены опубликованной карточки через редактирование. "
                "Измените цену вручную в интерфейсе Playerok; бот не будет обходить это ограничение."
            )
        if old == new:
            raise PricingInputError("Цена уже такая.")
        change_id = await asyncio.to_thread(ctx.scope.price_enqueue, str(item_id), old, new, reason)
        if change_id is None:
            raise PricingInputError("По товару уже есть изменение цены в очереди.")
        await asyncio.to_thread(ctx.scope.log, "price_enqueue", "ok", f"change={change_id};item={item_id};{old}->{new}")
        return change_id

    async def process_queue(self, ctx: UserContext, client, limit: int = BATCH) -> dict:
        self._need(ctx, Feature.EDIT_ITEMS)
        rep = {"applied": 0, "cancelled": 0, "retry": 0, "failed": 0, "stopped": ""}
        stale = iso(self.repo.clock() - STALE_APPLYING)
        rows = await asyncio.to_thread(ctx.scope.price_claim_due, limit, stale)
        for index, row in enumerate(rows):
            outcome = await self._apply(ctx, client, row)
            if outcome == "stop":
                rep["stopped"] = "Лимит запросов или сбой доступа; остальное — позже."
                for rest in rows[index + 1:]:                          # возвращаем невзятые в очередь без потери попытки
                    await asyncio.to_thread(ctx.scope.price_finish, rest["id"], "queued", "deferred",
                                            iso(self.repo.clock() + timedelta(minutes=15)))
                break
            rep[outcome] += 1
            await self._sleep(WRITE_PAUSE)
        return rep

    async def recover_stale(self, ctx: UserContext, client, limit: int = BATCH,
                            *, stale_before: str | None = None) -> dict:
        """Сверяет зависшие applying после аварии; повторная запись защищена read-before-write."""
        self._need(ctx, Feature.EDIT_ITEMS)
        cutoff = stale_before or iso(self.repo.clock() - STALE_APPLYING)
        rows = await asyncio.to_thread(ctx.scope.price_claim_stale, limit, cutoff)
        report = {"recovered": 0, "retry": 0, "failed": 0, "cancelled": 0, "unknown": 0}
        for row in rows:
            attempt_id = await asyncio.to_thread(ctx.scope.operation_attempt_begin, "pricing", str(row["id"]))
            try:
                outcome = await self._apply(ctx, client, row)
            except asyncio.CancelledError:
                # Незавершённая запись attempts='started' будет видна Seller Radar после рестарта.
                raise
            except Exception as error:  # noqa: BLE001 — неясный исход остаётся на повторную сверку
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "unknown", type(error).__name__)
                report["unknown"] += 1
                continue
            if outcome in ("applied", "cancelled"):
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "succeeded")
                report["recovered" if outcome == "applied" else "cancelled"] += 1
            elif outcome == "retry":
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "failed", "retry_scheduled")
                report["retry"] += 1
            elif outcome == "failed":
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "failed", "max_attempts")
                report["failed"] += 1
            else:
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "unknown", "stopped")
                report["unknown"] += 1
        return report

    def _backoff(self, attempts: int) -> str:
        return iso(self.repo.clock() + timedelta(minutes=min(5 * 2 ** max(0, attempts - 1), 360)))

    async def _retry_or_fail(self, ctx, row, why: str) -> str:
        if row["attempts"] >= MAX_ATTEMPTS:
            await asyncio.to_thread(ctx.scope.price_finish, row["id"], "failed", why)
            await asyncio.to_thread(ctx.scope.log, "price_change", "fail", f"change={row['id']};{why}")
            return "failed"
        await asyncio.to_thread(ctx.scope.price_finish, row["id"], "queued", why, self._backoff(row["attempts"]))
        return "retry"

    async def _apply(self, ctx, client, row: dict) -> str:
        item_id, old, new, cid = row["item_id"], row["old_price"], row["new_price"], row["id"]
        try:
            fresh = await client.get_item(item_id)
            require_standard_item(fresh)
            if _same(fresh.get("price"), new):
                await asyncio.to_thread(ctx.scope.price_finish, cid, "applied", "already")
                return "applied"
            if not _same(fresh.get("price"), old):
                await asyncio.to_thread(ctx.scope.price_finish, cid, "cancelled", "price_changed_externally")
                return "cancelled"
            await client.edit_item(item_id, {"price": new})
            after = await client.get_item(item_id)
            require_standard_item(after)
            if not _same(after.get("price"), new):
                return await self._retry_or_fail(ctx, row, "not_verified")
        except QuantityItemError:
            await asyncio.to_thread(ctx.scope.price_finish, cid, "cancelled", QUANTITY_ITEM_NOTICE)
            return "cancelled"
        except ClientAuthError:
            await asyncio.to_thread(ctx.scope.price_finish, cid, "queued", "auth", self._backoff(row["attempts"]))
            return "stop"
        except ClientRateLimited:
            await asyncio.to_thread(ctx.scope.price_finish, cid, "queued", "rate_limited",
                                    iso(self.repo.clock() + timedelta(minutes=15)))
            return "stop"
        except ClientError as error:
            return await self._retry_or_fail(ctx, row, type(error).__name__)
        await asyncio.to_thread(ctx.scope.price_finish, cid, "applied")
        await asyncio.to_thread(ctx.scope.log, "price_change", "ok", f"change={cid};item={item_id};{old}->{new}")
        return "applied"

    async def _task_belongs_to_connection(self, ctx: UserContext, task) -> bool:
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            return False
        task_connection_id = task.settings.get("connection_id")
        if task_connection_id is None:
            return await asyncio.to_thread(ctx.scope.bind_legacy_task_to_active_connection, task.id)
        try:
            return int(task_connection_id) == int(connection_id)
        except (TypeError, ValueError):
            return False

    # --- скидки ---
    @staticmethod
    def profit_floor(settings: dict, item_id: str, target_profit: int) -> int:
        """Минимальная цена, сохраняющая заданную прибыль после комиссии Playerok."""
        costs = settings.get("cost_by_item") or {}
        raw_cost = costs.get(str(item_id)) if isinstance(costs, dict) else None
        if raw_cost is None:
            raw_cost = settings.get("cost_default")
        try:
            cost = Decimal(str(raw_cost))
            target = Decimal(str(target_profit))
            if not cost.is_finite() or cost < 0 or not target.is_finite() or target <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError, TypeError):
            raise PricingInputError("Для расчёта защитной цены сначала задайте себестоимость товара или общую себестоимость.") from None
        rate = commission_rate(settings, str(item_id))
        if rate not in (10, 20):
            raise PricingInputError("Для расчёта защитной цены задайте комиссию Playerok: 10% или 20%.")
        net_rate = Decimal(100 - rate) / Decimal(100)
        return int(((cost + target) / net_rate).to_integral_value(rounding=ROUND_CEILING))

    async def add_discount(self, ctx: UserContext, client, item_id: str, percent, hours, min_price,
                           *, min_profit: int | None = None):
        self._need(ctx, Feature.EDIT_ITEMS, Feature.AUTOMATION_REPEAT)
        percent, hours, floor = int(percent), int(hours), to_price(min_price)
        if not 1 <= percent <= MAX_STEP_PERCENT:
            raise PricingInputError(f"Шаг скидки: 1–{MAX_STEP_PERCENT}%.")
        if not MIN_INTERVAL_HOURS <= hours <= MAX_INTERVAL_HOURS:
            raise PricingInputError(f"Интервал: {MIN_INTERVAL_HOURS}–{MAX_INTERVAL_HOURS} ч.")
        item = await client.get_item(str(item_id))
        if is_quantity_item(item):
            raise PricingInputError(QUANTITY_ITEM_NOTICE)
        if min_profit is not None:
            min_profit = to_price(min_profit)
            settings_for_floor = await asyncio.to_thread(ctx.scope.get_settings)
            floor = self.profit_floor(settings_for_floor, str(item_id), min_profit)
        if item.get("price") is None or to_price(item["price"]) <= floor:
            raise PricingInputError("Защитная минимальная цена должна быть ниже текущей цены товара.")
        tasks = [t for t in await asyncio.to_thread(ctx.scope.list_tasks)
                 if t.task_type == DISCOUNT_TASK and await self._task_belongs_to_connection(ctx, t)]
        if len(tasks) >= MAX_RULES or any(t.settings.get("item_id") == str(item_id) for t in tasks):
            raise PricingInputError("Правило для товара уже есть или достигнут лимит правил.")
        settings = {"connection_id": ctx.scope.connection_id, "item_id": str(item_id), "percent": percent,
                    "interval_hours": hours, "min_price": floor, "min_profit": min_profit,
                    "next_run_at": iso(self.repo.clock() + timedelta(hours=hours))}
        task = await asyncio.to_thread(ctx.scope.create_task, DISCOUNT_TASK, settings, True)
        await asyncio.to_thread(ctx.scope.log, "discount_add", "ok", f"task={task.id};item={item_id}")
        return task

    async def list_discounts(self, ctx: UserContext):
        self._need(ctx, Feature.EDIT_ITEMS, Feature.AUTOMATION_REPEAT)
        return [t for t in await asyncio.to_thread(ctx.scope.list_tasks)
                if t.task_type == DISCOUNT_TASK and await self._task_belongs_to_connection(ctx, t)]

    async def delete_discount(self, ctx: UserContext, task_id: int) -> bool:
        self._need(ctx, Feature.EDIT_ITEMS, Feature.AUTOMATION_REPEAT)
        task = await asyncio.to_thread(ctx.scope.get_task, int(task_id))
        if task is None or task.task_type != DISCOUNT_TASK:
            return False
        if not await self._task_belongs_to_connection(ctx, task):
            return False
        return await asyncio.to_thread(ctx.scope.delete_task, task.id)

    async def _sold_recently(self, ctx, item_id: str, since: str) -> bool:
        reader = getattr(ctx.scope, "has_recent_deal", None)
        if callable(reader):
            return bool(await asyncio.to_thread(reader, str(item_id), str(since)))
        deals = await asyncio.to_thread(ctx.scope.list_deals, None, 500)
        return any(getattr(d, "item_id", None) == item_id and (d.paid_at or "") >= since and d.category in ("active", "success")
                   for d in deals)

    async def run_discounts(self, ctx: UserContext, client) -> int:
        if Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
            return 0
        now, done = self.repo.clock(), 0
        for task in await asyncio.to_thread(ctx.scope.list_tasks):
            st = task.settings
            if not task.enabled or task.task_type != DISCOUNT_TASK:
                continue
            if not await self._task_belongs_to_connection(ctx, task):
                continue
            if not isinstance(st.get("next_run_at"), str):
                continue
            try:
                if parse_iso(st["next_run_at"]) > now:
                    continue
                hours, floor, pct, item_id = int(st["interval_hours"]), int(st["min_price"]), int(st["percent"]), str(st["item_id"])
            except (ValueError, KeyError, TypeError):
                continue
            new_settings = dict(st, connection_id=ctx.scope.connection_id,
                                next_run_at=iso(now + timedelta(hours=hours)), last_run_at=iso(now))
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, new_settings)   # сдвиг до обращения к API
            try:
                if await self._sold_recently(ctx, item_id, iso(now - timedelta(hours=hours))):
                    new_settings["last_result"] = "sold_recently"
                else:
                    item = await client.get_item(item_id)
                    require_standard_item(item)
                    if st.get("min_profit") is not None:
                        current_settings = await asyncio.to_thread(ctx.scope.get_settings)
                        # Если себестоимость/комиссия выросли, защитный порог растёт тоже.
                        # Снижение старого порога автоматически не происходит — только вручную.
                        floor = max(floor, self.profit_floor(current_settings, item_id, int(st["min_profit"])))
                        new_settings["min_price"] = floor
                    nxt = discounted_price(to_price(item["price"]), pct, floor) if item.get("price") is not None else None
                    if item.get("status") != "APPROVED":
                        new_settings["last_result"] = "not_active"
                    elif nxt is None:
                        new_settings["last_result"] = "floor_reached"
                        await asyncio.to_thread(ctx.scope.set_task_enabled, task.id, False)
                    else:
                        cid = await self.enqueue(ctx, client, item_id, nxt, "discount")
                        new_settings["last_result"] = f"queued:{cid}"
                        done += 1
            except QuantityItemError:
                new_settings["last_result"] = QUANTITY_ITEM_NOTICE
                await asyncio.to_thread(ctx.scope.set_task_enabled, task.id, False)
            except ClientAuthError:
                raise
            except Exception as error:   # noqa: BLE001 — ошибка одного правила не должна рвать остальные
                new_settings["last_result"] = f"error:{type(error).__name__}"
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, new_settings)
        return done

    async def run_due(self, ctx: UserContext, client) -> dict:
        queued = await self.run_discounts(ctx, client)
        rep = await self.process_queue(ctx, client)
        rep["discount_steps"] = queued
        return rep
