"""Перевыставление EXPIRED: publish ТОЙ ЖЕ карточки бесплатным тарифом (без создания копий и удаления оригинала).

Защиты (ТЗ этапа 5): предпросмотр и подтверждение выше по стеку; лимит за запуск; первый успешный запуск пользователя —
только 1 товар; перед публикацией статус перечитывается (должен быть EXPIRED); платный тариф не выбирается никогда;
после publish статус перечитывается и сверяется; любая неясность (ошибка, статус не изменился) останавливает весь запуск;
повторная операция по товару невозможна, пока предыдущая в состоянии started/unknown (нужна проверка результата).
НЕ ПРОВЕРЕНО на настоящем Playerok: publish для EXPIRED-карточки нужно проверить на одном реальном товаре.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Awaitable, Callable

from core.listing_safety import QUANTITY_ITEM_NOTICE, is_quantity_item
from core.connections import ClientAuthError, ClientError, ClientRateLimited
from core.permissions import UserContext
from database.repository import parse_iso

PAGE_SIZE, MAX_PAGES = 20, 5
DEFAULT_LIMIT, FIRST_RUN_LIMIT = 5, 1
WRITE_PAUSE, READ_PAUSE = 5.0, 1.0
VERIFY_POLLS, VERIFY_DELAY = 6, 5.0
STALE_AFTER = timedelta(minutes=30)


class RelistService:
    def __init__(self, repo, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.repo, self._sleep = repo, sleep

    async def find_expired(self, client) -> tuple[list[dict], bool]:
        """До MAX_PAGES страниц по PAGE_SIZE; второй результат — список усечён."""
        found, cursor, seen = [], None, set()
        for page_no in range(MAX_PAGES):
            page = await client.list_my_items("EXPIRED", cursor, PAGE_SIZE)
            found += [i for i in page["items"] if i["status"] == "EXPIRED"]
            nxt = page["end_cursor"]
            if not page["has_next"]:
                return found, False
            # Если API говорит, что есть следующая страница, но курсор
            # отсутствует или зациклился, результат неполный.
            if not nxt or nxt in seen or nxt == cursor:
                return found, True
            seen.add(nxt)
            cursor = nxt
            if page_no + 1 >= MAX_PAGES:
                return found, True
            await self._sleep(READ_PAUSE)
        return found, True

    def effective_limit(self, ctx: UserContext, requested: int) -> int:
        """Пока у пользователя нет ни одной подтверждённой операции — только один товар (проверка на живых данных)."""
        limit = max(1, min(int(requested), 20))
        return min(limit, FIRST_RUN_LIMIT) if ctx.scope.relist_verified_count() == 0 else limit

    async def _verify_pending(self, ctx: UserContext, client, item_id: str) -> bool:
        """Можно ли начинать новую операцию по товару? Незавершённую сначала проверяем по актуальному статусу."""
        op = ctx.scope.relist_get(item_id)
        if op is None or op["status"] in ("verified", "failed"):
            return True
        if self.repo.clock() - parse_iso(op["updated_at"]) < STALE_AFTER:
            return False                                                   # возможно, ещё обрабатывается
        item = await client.get_item(item_id)
        if item["status"] != "EXPIRED":
            ctx.scope.relist_finish(item_id, "verified", "checked_later")
            return False                                                   # уже перевыставлен, повтор не нужен
        ctx.scope.relist_finish(item_id, "failed", "still_expired_after_unknown")
        return True

    async def recover_pending(self, ctx: UserContext, client, limit: int = 20) -> dict:
        """После перезапуска только сверяет статус; не публикует карточку повторно автоматически."""
        cutoff = self.repo.clock().strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = await asyncio.to_thread(ctx.scope.relist_recovery_pending, cutoff, limit)
        report = {"verified": 0, "retryable": 0, "waiting": 0, "unknown": 0}
        for row in rows:
            item_id = str(row["item_id"])
            attempt_id = await asyncio.to_thread(ctx.scope.operation_attempt_begin, "relist", item_id)
            try:
                fresh = await client.get_item(item_id)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — при недоступности Playerok состояние не меняем
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "unknown", type(error).__name__)
                report["unknown"] += 1
                if type(error).__name__ in {"ClientAuthError", "ClientRateLimited"}:
                    break
                continue
            if str(fresh.get("status") or "").upper() != "EXPIRED":
                await asyncio.to_thread(ctx.scope.relist_finish, item_id, "verified", "checked_after_restart")
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "succeeded")
                report["verified"] += 1
                continue
            age = self.repo.clock() - parse_iso(row["updated_at"])
            if age >= STALE_AFTER:
                # Товар всё ещё EXPIRED после периода ожидания: следующая штатная задача
                # может начать новую попытку, но recovery сам не отправляет publish.
                await asyncio.to_thread(ctx.scope.relist_finish, item_id, "failed", "still_expired_after_unknown")
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "succeeded")
                report["retryable"] += 1
            else:
                # Сохраняем исходный updated_at: grace period не должен продлеваться каждый цикл.
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "unknown", "grace_period")
                report["waiting"] += 1
        return report

    async def run(
        self,
        ctx: UserContext,
        client,
        requested: int,
        should_stop: Callable[[], bool] = lambda: False,
        *,
        selected_item_ids: set[str] | None = None,
    ) -> dict:
        limit = self.effective_limit(ctx, requested)
        selected = {str(item_id) for item_id in selected_item_ids} if selected_item_ids is not None else None
        rep = {"limit": limit, "verified": [], "skipped": [], "failed": [], "stopped": "", "found": 0}
        try:
            expired, _ = await self.find_expired(client)
        except ClientRateLimited:
            rep["stopped"] = "Playerok ограничил запросы. Повторите позже."
            return rep
        # Mini App подтверждает конкретную карточку из preview. Не подменяем её
        # другой EXPIRED-карточкой, если состояние списка изменилось между кликами.
        if selected is not None:
            expired = [item for item in expired if str(item.get("id") or "") in selected]
        rep["found"] = len(expired)
        done = 0
        for item in expired:
            if done >= limit:
                break
            if should_stop():
                rep["stopped"] = "Остановлено по вашей команде."
                break
            item_id, name = item["id"], item["name"] or item["id"]
            try:
                if not await self._verify_pending(ctx, client, item_id):
                    rep["skipped"].append((name, "предыдущая операция ещё не подтверждена или товар уже активен"))
                    continue
                fresh = await client.get_item(item_id)                     # статус перед записью
                if is_quantity_item(item) or is_quantity_item(fresh):
                    rep["skipped"].append((name, QUANTITY_ITEM_NOTICE))
                    continue
                if fresh["status"] != "EXPIRED" or fresh["price"] is None:
                    rep["skipped"].append((name, "статус уже не EXPIRED или не известна цена"))
                    continue
                free_id = await client.free_priority_status(item_id, fresh["price"])
                if free_id is None:
                    rep["skipped"].append((name, "бесплатный тариф не найден — платный не выбираю"))
                    continue
                if not ctx.scope.relist_begin(item_id):
                    rep["skipped"].append((name, "операция по товару уже идёт"))
                    continue
            except ClientAuthError:
                raise
            except ClientRateLimited:
                rep["stopped"] = "Playerok ограничил запросы. Повторите позже."
                break
            except ClientError as error:
                rep["failed"].append((name, f"чтение: {type(error).__name__}"))
                rep["stopped"] = "Остановлено из-за ошибки чтения."
                break
            outcome = await self._publish_and_verify(ctx, client, item_id, free_id)
            done += 1
            if outcome == "verified":
                rep["verified"].append(name)
                await self._sleep(WRITE_PAUSE)
                continue
            rep["failed"].append((name, outcome))
            rep["stopped"] = "Остановлено: результат публикации не подтверждён, остальные товары не тронуты."
            break
        return rep

    async def _publish_and_verify(self, ctx: UserContext, client, item_id: str, free_id: str) -> str:
        try:
            await client.publish_item(item_id, free_id)
        except ClientAuthError:
            ctx.scope.relist_finish(item_id, "unknown", "auth")
            raise
        except ClientRateLimited:
            ctx.scope.relist_finish(item_id, "failed", "rate_limited")
            return "лимит запросов Playerok (публикация не выполнена)"
        except Exception as error:   # noqa: BLE001 — исход неизвестен (сеть/сбой): повтор только после проверки
            ctx.scope.relist_finish(item_id, "unknown", type(error).__name__)
            return f"исход публикации неизвестен ({type(error).__name__})"
        for _ in range(VERIFY_POLLS):
            await self._sleep(VERIFY_DELAY)
            try:
                if (await client.get_item(item_id))["status"] != "EXPIRED":
                    ctx.scope.relist_finish(item_id, "verified")
                    ctx.scope.log("relist", "ok", f"item={item_id}")
                    return "verified"
            except ClientRateLimited:
                break
            except ClientError:
                continue
        ctx.scope.relist_finish(item_id, "unknown", "status_unchanged")
        ctx.scope.log("relist", "fail", f"item={item_id} status_unchanged")
        return "publish принят, но статус не изменился (проверьте карточку на Playerok)"
