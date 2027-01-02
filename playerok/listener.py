"""Слушатели событий Playerok: по одному на пользователя; сделки пишутся в БД ТОЛЬКО этого пользователя.

Владелец события определяется подключением, на котором оно пришло, а не содержимым события.
Поведение переподключения взято из good37 (run_listener_forever): пауза 5 с, удвоение до 300 с,
отклонённая авторизация — остановка и просьба войти заново (/reauth).
"""
from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable

from core.deal_safety import explicit_payment_time, requires_manual_delivery
from core.connections import (ClientAuthError, ClientError, ClientRateLimited, ClientTransientError, ConnectionManager, ConnectionNotFound)
from modules.chat_resolver import resolve_chat_id
from core.permissions import AccessDenied, Feature, PermissionService, UserContext
from database.repository import Repository, UserScope
from datetime import datetime, timezone

log = logging.getLogger(__name__)
FIRST_DELAY, MAX_DELAY, RATE_LIMIT_DELAY, HEALTHY_SECONDS = 5.0, 300.0, 60.0, 60.0
BALANCE_TTL = 60.0          # не чаще раза в минуту на пользователя: Playerok не нужно долбить запросами
BALANCE_PARALLEL = 3
DEAL_SYNC_PAGE_SIZE = 20
DEAL_SYNC_PAGE_PAUSE = 0.2
HISTORY_PAGE_TIMEOUT = 30.0
HISTORY_RECONNECT_TTL = 900.0
RECENT_PAID_MAX_PAGES = 3
RECENT_PAID_EVERY = 120.0
RECENT_PAID_PAGE_TIMEOUT = 10.0
ITEMS_RECONNECT_TTL = 600.0
REVIEWS_RECONNECT_TTL = 600.0
CHAT_CACHE_POSITIVE_TTL = 3600.0
CHAT_CACHE_NEGATIVE_TTL = 120.0


def _safe_error_detail(error: Exception) -> str:
    """Сообщение наших ClientError безопасно нормализовано в Playerok-адаптере."""
    if isinstance(error, ClientError):
        return str(error).strip()[:240] or type(error).__name__
    return type(error).__name__


def ingest_deal(scope: UserScope, deal: dict, *, historical: bool = False,
                guard: Callable[[], bool] | None = None) -> str:
    """Исходящие сделки -> БД; у истории неизвестное время возврата не подменяется временем импорта."""
    if deal.get("direction") != "OUT":
        return "ignored"
    # completedAt is not a payment timestamp in the documented SDK contract.
    # Missing or invalid explicit payment evidence remains unknown.
    paid_at = explicit_payment_time(deal)
    result = scope.record_deal(
        deal.get("id"), deal.get("status"), deal.get("item_name", ""), deal.get("item_price"),
        item_id=deal.get("item_id"), success_at=deal.get("completed_at"), paid_at=paid_at,
        refund_at=deal.get("refund_at"), cancel_at=deal.get("cancel_at"), historical=historical,
        buyer_id=deal.get("buyer_id"), transaction_fee=deal.get("transaction_fee"),
        amount_basis=deal.get("amount_basis"),
        confirmed_at=deal.get("confirmed_at") if not deal.get("quantity") else None,
        guard=guard,
    )
    if guard is not None:
        # Guarded reconciliation needs only the deal event; do not do separate
        # profile writes after the proof transaction has completed.
        return result
    buyer_id = str(deal.get("buyer_id") or "").strip()
    if buyer_id and (deal.get("buyer_name") or deal.get("buyer_username")):
        # Имя/ник уже присутствуют в публичной модели сделки; отдельный запрос не нужен.
        scope.save_buyer_public_profile(
            buyer_id, username=deal.get("buyer_username"), display_name=deal.get("buyer_name")
        )
    return result


ITEMS_SYNC_EVERY = 1800
ONLINE_PING_EVERY = 120         # «Вечный онлайн»: лёгкий запрос get_me, пока включено и слушатель жив
AUTO_CONFIRM_RECOVERY_EVERY = 60.0
AUTO_CONFIRM_RECHECK_BASE = 120.0
AUTO_CONFIRM_RECHECK_MAX = 900.0
SELLER_REVIEW_SYNC_EVERY = 900.0
SELLER_REVIEW_SYNC_PAGE_SIZE = 24
SELLER_REVIEW_SYNC_MAX_PAGES = 8


class ListenerManager:
    def __init__(self, repo: Repository, connections: ConnectionManager, perms: PermissionService,
                 notify: Callable[[int, str], Awaitable[None]] | None = None, delivery=None, notifier=None,
                 auto_replies=None, customer_delivery=None, auto_confirm=None, item_sync=None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable[[], float] = time.monotonic,
                 sync_page_pause: float = DEAL_SYNC_PAGE_PAUSE, plugin_manager=None, event_workflows=None,
                 procurement_sandbox=None):
        self.repo, self.connections, self.perms = repo, connections, perms
        self.notify, self._sleep, self._clock = notify, sleep, clock
        self.notifier = notifier          # EventNotifier | None — уведомления о продажах и сообщениях
        self.delivery = delivery          # AutoDelivery | None — выдача лицензий сервиса
        self.auto_replies = auto_replies  # AutoReplies | None — пользовательские правила чата
        self.customer_delivery = customer_delivery  # CustomerDelivery | None — цифровые товары пользователя
        self._catalog_passes: dict[tuple[int, int], asyncio.Event] = {}
        self.item_sync = item_sync                  # ItemSync | None — кэш товаров при подключении
        self.auto_confirm = auto_confirm            # AutoConfirm | None — после статуса SENT и явного opt-in
        self.plugin_manager = plugin_manager        # PluginManager | None — external integrations/auto-fulfillment
        self.procurement_sandbox = procurement_sandbox
        self.event_workflows = event_workflows  # EventWorkflowRunner | None — безопасные сценарии событий
        self._tasks: dict[int, tuple[int, asyncio.Task, UserContext]] = {}   # connection_id -> (connection_id, задача, контекст)
        self._balance_at: dict[int, float] = {}                              # connection_id -> время последнего снимка
        self._chat_cache: dict[tuple[int, int, str], tuple[float, str | None]] = {}
        # (connection_id, deal_id) -> (next_check_at, attempts): не опрашивать зависшую сделку каждые 60 с.
        self._auto_confirm_backoff: dict[tuple[int, str], tuple[float, int]] = {}
        self._sync_page_pause = max(0.0, float(sync_page_pause))
        self._history_sync_sem = asyncio.Semaphore(2)  # FIFO: не более двух запросов страниц, не обходов
        self._recent_paid_sem = asyncio.Semaphore(2)  # bounded recent observations do not wait behind history

    async def start(self, ctx: UserContext, connection_id: int) -> bool:
        """Запускает слушатель; повторный вызов для работающего — ничего не делает."""
        if type(connection_id) is not int or connection_id <= 0 or ctx.scope.user_id != ctx.user_id:
            return False
        connection = await asyncio.to_thread(ctx.scope.get_connection, connection_id)
        if connection is None or connection.status not in ("pending", "active", "error"):
            return False
        current = self._tasks.get(connection_id)
        if current and not current[1].done():
            return False
        ctx = ctx.for_connection(connection_id)       # сделки и баланс пишутся именно в этот аккаунт
        self._tasks[connection_id] = (connection_id, asyncio.create_task(self._run(ctx, connection_id)), ctx)
        return True

    async def ensure_running(self, ctx: UserContext) -> bool:
        """Запускает слушатель, если он не работает (упал/не стартовал); вызывается при открытии статистики."""
        rows = [c for c in await asyncio.to_thread(ctx.scope.list_connections) if c.status in ("pending", "active", "error")]
        if not rows or not await asyncio.to_thread(self.perms.has_access, ctx.user_id):
            return False
        for row in rows:                              # слушатель нужен каждому аккаунту, а не только активному
            await self.start(ctx, row.id)
        return any(not t[1].done() for t in (self._tasks.get(r.id) for r in rows) if t)

    def _is_recent_iso(self, value, ttl: float) -> bool:
        if not isinstance(value, str) or not value:
            return False
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError):
            return False
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        age = (self.repo.clock() - moment.astimezone(timezone.utc)).total_seconds()
        return 0 <= age <= float(ttl)

    async def _recent_sync_timestamp(self, ctx: UserContext, key: str, ttl: float) -> bool:
        try:
            settings = await asyncio.to_thread(ctx.scope.get_settings)
        except Exception:  # noqa: BLE001 — ошибка чтения настроек не должна отключать sync
            return False
        if not isinstance(settings, dict):
            return False
        return self._is_recent_iso(settings.get(key), ttl)

    async def _history_sync_fresh(self, ctx: UserContext, ttl: float = HISTORY_RECONNECT_TTL) -> bool:
        try:
            settings = await asyncio.to_thread(ctx.scope.get_settings)
        except Exception:  # noqa: BLE001
            return False
        state = settings.get("sales_sync") if isinstance(settings, dict) else None
        if not isinstance(state, dict) or state.get("state") != "done":
            return False
        return self._is_recent_iso(state.get("at"), ttl)

    @staticmethod
    async def _sync_mark(ctx: UserContext, *, cursor, scanned, **fields) -> None:
        """Persist cursor and honest progress together, only after a complete page."""
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        state = dict(settings.get("sales_sync") or {})
        state.update(fields)
        await asyncio.to_thread(ctx.scope.update_settings, {
            "sales_sync": state, "sales_sync_cursor": cursor, "sales_sync_scanned": scanned,
        })

    async def start_all(self) -> int:
        """При запуске бота: слушатели для всех подключений с действующим доступом."""
        started = 0
        rows = await asyncio.to_thread(self.repo.list_retryable_connections)
        for connection_id, user_id, telegram_id in rows:
            try:
                ctx = await asyncio.to_thread(self.perms.authorize_basic, telegram_id)
            except Exception:   # noqa: BLE001 — заблокирован/удалён
                continue
            if await asyncio.to_thread(self.perms.has_access, user_id) and await self.start(ctx, connection_id):
                started += 1
        return started

    async def stop_connection(self, connection_id: int) -> None:
        entry = self._tasks.pop(connection_id, None)
        self._balance_at.pop(connection_id, None)
        if entry and not entry[1].done():
            entry[1].cancel()
            await asyncio.gather(entry[1], return_exceptions=True)

    async def stop(self, user_id: int) -> None:
        """Останавливает слушатели ВСЕХ аккаунтов пользователя."""
        for connection_id, (_cid, _task, ctx) in list(self._tasks.items()):
            if ctx.user_id == user_id:
                await self.stop_connection(connection_id)

    async def stop_all(self) -> None:
        for connection_id in list(self._tasks):
            await self.stop_connection(connection_id)

    async def sweep(self) -> list[int]:
        """Останавливает слушатели тех, у кого закончилась подписка или кто заблокирован."""
        stopped = []
        for cid, entry in list(self._tasks.items()):
            if not await asyncio.to_thread(self.perms.has_access, entry[2].user_id):
                stopped.append((cid, entry[2].user_id))
        for connection_id, _user_id in stopped:
            await self.stop_connection(connection_id)
        return [user_id for _cid, user_id in stopped]

    async def refresh_balance(self, ctx: UserContext, connection_id: int, force: bool = False) -> bool:
        """Снимок баланса в настройки пользователя. При ошибке/лимите остаётся прежний снимок (с его временем)."""
        ctx = ctx.for_connection(connection_id)
        if not force and self._clock() - self._balance_at.get(connection_id, -BALANCE_TTL) < BALANCE_TTL:
            return False
        # A failed upstream read also gets a short cooldown; otherwise every Mini App
        # bootstrap could immediately repeat a failing Playerok request.
        self._balance_at[connection_id] = self._clock()
        client = None
        try:
            client = await self.connections.get_client(ctx, connection_id)
            raw_balance = await client.get_balance()
            if (not isinstance(raw_balance, dict) or raw_balance.get("available") is None
                    or raw_balance.get("frozen") is None):
                log.warning("Баланс user_id=%s: неполный ответ (поля: %s)", ctx.user_id,
                            sorted(raw_balance) if isinstance(raw_balance, dict) else type(raw_balance).__name__)
                return False
            parsed_balance: dict[str, str] = {}
            for field in ("value", "available", "frozen", "withdrawable", "pending_income"):
                raw_value = raw_balance.get(field)
                if raw_value is None:
                    continue
                try:
                    amount = Decimal(str(raw_value))
                except (InvalidOperation, TypeError, ValueError):
                    log.warning("Баланс user_id=%s: поле %s не число", ctx.user_id, field)
                    if field == "available":
                        return False
                    continue
                if not amount.is_finite() or amount < 0:
                    if field in {"available", "frozen"}:
                        return False
                    continue
                parsed_balance[field] = format(amount, "f")
            if not {"available", "frozen"}.issubset(parsed_balance):
                return False
        except asyncio.CancelledError:
            raise
        except ClientAuthError:
            await self._safe_auth_failed(ctx, connection_id, client)
            return False
        except (InvalidOperation, KeyError, TypeError):
            return False
        except Exception as error:   # noqa: BLE001 — лимит/сеть: оставляем прежний снимок
            log.warning("Баланс user_id=%s connection_id=%s: %s",
                        ctx.user_id, connection_id, _safe_error_detail(error))
            return False
        parsed_balance["at"] = self.repo.now_iso()
        await asyncio.to_thread(ctx.scope.update_settings, {"balance": parsed_balance})
        self._balance_at[connection_id] = self._clock()
        return True

    async def refresh_all(self) -> int:
        """Резервный опрос (события могут потеряться): не более BALANCE_PARALLEL одновременно."""
        sem, done = asyncio.Semaphore(BALANCE_PARALLEL), 0

        async def one(connection_id: int, ctx: UserContext) -> None:
            nonlocal done
            async with sem:
                refreshed = await self.refresh_balance(ctx, connection_id)   # сначала ждём, потом прибавляем
                done += int(refreshed)

        await asyncio.gather(*(one(c, ctx) for c, task, ctx in list(self._tasks.values()) if not task.done()))
        return done

    async def _sync_sales_history(self, ctx: UserContext, client) -> tuple[int, int]:
        """Восстанавливает историю OUT-сделок из API с курсором, хранимым отдельно для каждого user_id.

        Возвращает (страниц, изменённых записей). При временной ошибке курсор остаётся в настройках,
        поэтому следующая попытка продолжит с последней успешно обработанной страницы.
        Исторический обход не запускает уведомления и автовыдачу повторно.
        """
        if not hasattr(client, "list_my_deals"):
            return 0, 0

        settings = await asyncio.to_thread(ctx.scope.get_settings)
        cursor = settings.get("sales_sync_cursor")
        cursor = cursor if isinstance(cursor, str) and cursor else None
        scanned = settings.get("sales_sync_scanned") if cursor else 0
        # Previous cursors may not have a trustworthy preceding row count.
        scanned = scanned if type(scanned) is int and scanned >= 0 else None
        previous = settings.get("sales_sync")
        coverage_unknown = bool(cursor and (scanned is None or
                                isinstance(previous, dict) and previous.get("coverage_unknown") is True))
        seen_cursors = {cursor} if cursor else set()
        pages = changed = processed = 0
        await self._sync_mark(ctx, cursor=cursor, scanned=scanned,
                              state="partial" if cursor else "running",
                              coverage_unknown=coverage_unknown, pages=0, changed=0, processed=0)

        while True:
            # FIFO queues waiters per bounded page, not per entire scan. No store
            # holds a slot across DB writes, pauses or the next network page.
            try:
                async with self._history_sync_sem:
                    page = await asyncio.wait_for(
                        client.list_my_deals(cursor=cursor, first=DEAL_SYNC_PAGE_SIZE),
                        timeout=HISTORY_PAGE_TIMEOUT,
                    )
            except asyncio.TimeoutError as error:
                raise ClientTransientError("Не удалось дождаться страницы истории сделок.") from error
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                raise ClientTransientError("Playerok вернул некорректную страницу сделок.")

            for deal in page["items"]:
                if not isinstance(deal, dict) or deal.get("direction") != "OUT":
                    continue
                result = await asyncio.to_thread(ingest_deal, ctx.scope, deal, historical=True)
                changed += int(result in ("new", "updated"))
                processed += 1

            pages += 1
            page_count = page.get("page_count", len(page["items"]))
            if type(page_count) is not int or page_count < len(page["items"]):
                page_count = len(page["items"])
            if scanned is not None:
                scanned += page_count
            total = page.get("total")
            has_next = bool(page.get("has_next")) or (scanned is not None and type(total) is int and total > scanned)
            next_cursor = page.get("end_cursor")
            # Fallback can only establish partial coverage, including when
            # subsequent pages come from deal list or after reconnect.
            page_coverage_unknown = coverage_unknown or page.get("history_source") == "chats"
            if not has_next:
                await self._sync_mark(ctx, cursor=None, scanned=None,
                                      state="partial" if page_coverage_unknown else "done",
                                      coverage_unknown=page_coverage_unknown,
                                      pages=pages, changed=changed, processed=processed,
                                      at=self.repo.now_iso())
                break
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                # Retain prior confirmed cursor/count; safely replay this page.
                prior_scanned = scanned - page_count if scanned is not None else None
                await self._sync_mark(ctx, cursor=cursor, scanned=prior_scanned,
                                      state="partial", coverage_unknown=coverage_unknown,
                                      pages=pages, changed=changed, processed=processed)
                raise ClientTransientError("Playerok не продвинул курсор истории сделок.")

            # Save only after successful ingestion of every row in this page.
            coverage_unknown = page_coverage_unknown
            await self._sync_mark(ctx, cursor=next_cursor, scanned=scanned,
                                  state="partial", coverage_unknown=coverage_unknown,
                                  pages=pages, changed=changed, processed=processed)
            cursor = next_cursor
            seen_cursors.add(cursor)
            if self._sync_page_pause:
                await asyncio.sleep(self._sync_page_pause)

        if pages:
            log.info("История сделок сверена (user_id=%s, pages=%s, changed=%s)",
                     ctx.user_id, pages, changed)
        return pages, changed

    def _recent_paid_binding(self, ctx: UserContext, client, connection_id: int):
        """Verify the exact authorized cached account on the worker, including commit-time."""
        try:
            fresh = self.perms.authorize(ctx.telegram_id, Feature.SALES_STATS, audit=False)
            if ((fresh.user_id, fresh.telegram_id, fresh.team_role)
                    != (ctx.user_id, ctx.telegram_id, ctx.team_role)
                    or ctx.scope.connection_id != connection_id):
                return None
            bound = fresh.for_connection(connection_id)
            row = bound.scope.get_connection(connection_id)
            if row is None or self.connections.verified_cached_client(bound, row) is not client:
                return None
            return row.id, row.playerok_account_id, row.credentials_ref
        except (AccessDenied, ConnectionNotFound):
            return None

    async def _sync_recent_paid(self, ctx: UserContext, client, connection_id: int, resume=None):
        """Observe recent OUT/PAID rows only; NEVER invoke the live event handler.

        Every pass starts at the head, occasionally continues a bounded tail
        cursor while the same WebSocket is healthy. A cursor is only local to
        that session; coverage is always explicitly limited, not global proof.
        """
        if not callable(getattr(client, "list_my_deals", None)):
            return None
        async with self._recent_paid_sem:
            binding = await asyncio.to_thread(self._recent_paid_binding, ctx, client, connection_id)
            if binding is None:
                return None

            def guard():
                return self._recent_paid_binding(ctx, client, connection_id) == binding

            cursor = None
            seen = set()
            pages = observed = changed = unknown_paid_at = scanned = 0
            coverage = "partial"
            reason = "interrupted"
            continuation = None
            try:
                for _ in range(RECENT_PAID_MAX_PAGES):
                    if not await asyncio.to_thread(guard):
                        return None
                    # On 3.11 wait_for can swallow listener cancellation when its
                    # inner task has just completed. Keep the deadline in this task.
                    async with asyncio.timeout(RECENT_PAID_PAGE_TIMEOUT):
                        page = await client.list_my_deals(cursor=cursor, first=DEAL_SYNC_PAGE_SIZE)
                    if not await asyncio.to_thread(guard):
                        return None
                    if (not isinstance(page, dict) or not isinstance(page.get("items"), list)
                            or len(page["items"]) > DEAL_SYNC_PAGE_SIZE):
                        coverage, reason = "partial", "invalid_page"
                        break
                    for deal in page["items"]:
                        if (not isinstance(deal, dict) or deal.get("direction") != "OUT"
                                or deal.get("status") != "PAID"):
                            continue
                        # Never infer paid time, and never treat a future time
                        # as verified. Unknown payment time stays visible for review.
                        paid = explicit_payment_time(deal)
                        if paid is None or paid > self.repo.clock():
                            unknown_paid_at += 1
                            deal = {**deal, "paid_at": None}
                        result = await asyncio.to_thread(
                            ingest_deal, ctx.scope, deal, historical=True, guard=guard)
                        if result == "binding_changed":
                            return None
                        observed += int(result != "ignored")
                        changed += int(result in ("new", "updated"))
                    pages += 1
                    count = page.get("page_count", len(page["items"]))
                    scanned += count if type(count) is int and count >= len(page["items"]) else len(page["items"])
                    total = page.get("total")
                    more = bool(page.get("has_next")) or (
                        (pages == 1 or resume is None) and type(total) is int and total > scanned)
                    if page.get("history_source") == "chats":
                        coverage, reason = "partial", "chat_source"
                    if not more:
                        continuation = None
                        if reason == "interrupted":
                            coverage, reason = "bounded_end", None
                        break
                    next_cursor = page.get("end_cursor")
                    if (not isinstance(next_cursor, str) or not next_cursor or len(next_cursor) > 512
                            or next_cursor == cursor or next_cursor in seen):
                        coverage, reason = "partial", "invalid_cursor"
                        break
                    # The first page is always fetched; a prior bounded pass can
                    # continue deeper without starving pages after a busy prefix.
                    if pages == 1 and isinstance(resume, str) and 0 < len(resume) <= 512:
                        next_cursor = resume
                        coverage, reason = "partial", "continued_session"
                    seen.add(next_cursor)
                    cursor = continuation = next_cursor
                else:
                    coverage, reason = "partial", "page_limit"
            except (ClientTransientError, ClientRateLimited, asyncio.TimeoutError):
                coverage, reason = "partial", "read_failed"
                continuation = None
                raise
            finally:
                if await asyncio.to_thread(guard):
                    await asyncio.to_thread(ctx.scope.update_settings, {
                        "sales_recent_observation": {
                            "state": coverage, "reason": reason, "at": self.repo.clock().isoformat(),
                            "pages": pages, "observed": observed, "changed": changed,
                            "unknown_paid_at": unknown_paid_at, "scope": "recent_paid_observation_only",
                        },
                    }, guard=guard)
            return continuation

    async def _recent_paid_loop(self, ctx: UserContext, client, connection_id: int) -> None:
        resume = None
        while True:
            try:
                resume = await self._sync_recent_paid(ctx, client, connection_id, resume)
            except asyncio.CancelledError:
                raise
            except ClientAuthError:
                raise
            except Exception as error:  # Keep the live stream independent of the bounded read.
                resume = None
                log.warning("Recent PAID observation user_id=%s: %s", ctx.user_id, type(error).__name__)
            await asyncio.sleep(RECENT_PAID_EVERY)

    async def _sync_sales_history_until_success(self, ctx: UserContext, client) -> tuple[int, int]:
        """Повторяет временно неудачную сверку, пока WebSocket работает или задачу не отменили."""
        delay = FIRST_DELAY
        while True:
            try:
                return await self._sync_sales_history(ctx, client)
            except ClientAuthError:
                raise
            except ClientRateLimited as error:
                wait = max(RATE_LIMIT_DELAY, delay, error.retry_after or 0.0)
                log.warning("Playerok ограничил сверку истории (user_id=%s)", ctx.user_id)
            except ClientTransientError as error:
                wait = delay
                log.warning("Временная ошибка сверки истории user_id=%s: %s", ctx.user_id, str(error)[:240] or type(error).__name__)
            await self._sleep(wait)
            delay = min(max(delay * 2, FIRST_DELAY), MAX_DELAY)

    async def _sync_seller_reviews_loop(self, ctx: UserContext, client, connection_id: int) -> None:
        """Периодически забирает отзывы в локальное хранилище; уникальность обеспечивает БД."""
        while True:
            try:
                review_ctx = self.perms.authorize(
                    ctx.telegram_id, Feature.SALES_STATS, audit=False
                ).for_connection(connection_id)
                # A bounded cycle must resume where the previous one stopped. The
                # explicit partial flag makes old/unknown cursor values fail closed:
                # only cursors written by this resumable sync are reused.
                settings = await asyncio.to_thread(review_ctx.scope.get_settings)
                settings = settings if isinstance(settings, dict) else {}
                saved_cursor = settings.get("seller_review_sync_cursor")
                cursor = (
                    saved_cursor
                    if settings.get("seller_review_sync_partial") is True
                    and isinstance(saved_cursor, str)
                    and 1 <= len(saved_cursor) <= 512
                    else None
                )
                pages = inserted = 0
                completed = False
                if (settings.get("seller_review_sync_partial") is not True
                        and self._is_recent_iso(settings.get("seller_review_sync_at"), REVIEWS_RECONNECT_TTL)):
                    await self._sleep(SELLER_REVIEW_SYNC_EVERY)
                    continue
                while pages < SELLER_REVIEW_SYNC_MAX_PAGES:
                    page = await client.list_my_reviews(
                        cursor=cursor if isinstance(cursor, str) and cursor else None,
                        first=SELLER_REVIEW_SYNC_PAGE_SIZE,
                    )
                    rows = page.get("items") if isinstance(page, dict) else []
                    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
                    inserted += await asyncio.to_thread(review_ctx.scope.upsert_seller_reviews, rows)
                    pages += 1
                    has_next = bool(page.get("has_next")) if isinstance(page, dict) else False
                    next_cursor = page.get("end_cursor") if isinstance(page, dict) else None
                    reported_total = page.get("total") if isinstance(page, dict) else None
                    try:
                        reported_total = max(0, int(reported_total)) if reported_total is not None else None
                    except (TypeError, ValueError, OverflowError):
                        reported_total = None
                    stored_count = await asyncio.to_thread(review_ctx.scope.seller_review_count)

                    # Playerok может вернуть hasNextPage=False при наличии следующего
                    # курсора. Продолжаем, если totalCount больше числа сохранённых
                    # уникальных отзывов; если totalCount отсутствует — полный пакет
                    # вместе с новым курсором также указывает на следующую страницу.
                    cursor_returned = (isinstance(next_cursor, str) and bool(next_cursor)
                                       and len(next_cursor) <= 512)
                    cursor_is_valid = cursor_returned and next_cursor != cursor
                    if (not has_next and cursor_returned and not cursor_is_valid
                            and len(rows) >= SELLER_REVIEW_SYNC_PAGE_SIZE):
                        raise ClientTransientError("Playerok не продвинул курсор отзывов.")
                    if (not has_next and cursor_is_valid
                            and ((reported_total is not None and stored_count < reported_total)
                                 or len(rows) >= SELLER_REVIEW_SYNC_PAGE_SIZE)):
                        has_next = True
                    if not has_next:
                        if reported_total is not None and stored_count < reported_total:
                            raise ClientTransientError(
                                "Playerok сообщил об оставшихся отзывах, но не вернул новый курсор."
                            )
                        cursor = None
                        completed = True
                        break
                    if (not isinstance(next_cursor, str) or not next_cursor
                            or len(next_cursor) > 512 or next_cursor == cursor):
                        raise ClientTransientError("Playerok вернул некорректный курсор отзывов.")
                    cursor = next_cursor
                    # Save progress after every successful page. If the process is
                    # stopped or the next API call fails, the next cycle can resume
                    # without repeatedly downloading the same first 192 reviews.
                    await asyncio.to_thread(review_ctx.scope.update_settings, {
                        "seller_review_sync_cursor": cursor,
                        "seller_review_sync_partial": True,
                        "seller_review_sync_error": None,
                    })
                    await self._sleep(0.25)
                if completed:
                    await asyncio.to_thread(review_ctx.scope.update_settings, {
                        "seller_review_sync_cursor": None,
                        "seller_review_sync_partial": False,
                        "seller_review_sync_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "seller_review_sync_error": None,
                    })
                if pages:
                    log.info("Синхронизация отзывов user_id=%s pages=%s new=%s complete=%s",
                             review_ctx.user_id, pages, inserted, completed)
            except asyncio.CancelledError:
                raise
            except ClientAuthError:
                return
            except Exception as error:  # noqa: BLE001 — сбой синхронизации не роняет WebSocket
                try:
                    await asyncio.to_thread(ctx.scope.update_settings, {
                        "seller_review_sync_error": type(error).__name__[:80]
                    })
                except Exception:
                    pass
                log.warning("Синхронизация отзывов user_id=%s: %s", ctx.user_id, type(error).__name__)
            await self._sleep(SELLER_REVIEW_SYNC_EVERY)

    def catalog_pass(self, user_id: int, connection_id: int) -> asyncio.Event | None:
        """Completion of the current sync only, scoped to one seller account."""
        return self._catalog_passes.get((user_id, connection_id))

    async def _sync_items_loop(self, ctx: UserContext, client, connection_id: int) -> None:
        """Сразу при подключении и далее раз в ITEMS_SYNC_EVERY секунд обновляет кэш товаров; сбой не рвёт слушатель."""
        while True:
            key = (ctx.user_id, connection_id)
            ready = self._catalog_passes[key] = asyncio.Event()
            try:
                if not await self._recent_sync_timestamp(ctx, "own_items_catalog_synced_at", ITEMS_RECONNECT_TTL):
                    await self.item_sync.run(ctx, client)
            except asyncio.CancelledError:
                raise
            except ClientAuthError:
                return                                        # вход обработает основной цикл
            except Exception as error:   # noqa: BLE001
                log.warning("Синхронизация товаров user_id=%s connection_id=%s: %s",
                            ctx.user_id, connection_id, _safe_error_detail(error))
            finally:
                ready.set()
                self._catalog_passes.pop(key, None)
            await self._sleep(ITEMS_SYNC_EVERY)

    async def _online_keepalive_loop(self, ctx: UserContext, client) -> None:
        """«Вечный онлайн»: пока слушатель жив и настройка включена, раз в ONLINE_PING_EVERY секунд вызывает whoami().
        Флаг читается каждый цикл — переключение действует без перезапуска; сбой пинга не рвёт слушатель."""
        while True:
            wait = float(ONLINE_PING_EVERY)
            try:
                settings = await asyncio.to_thread(ctx.scope.get_settings)
                if settings.get("eternal_online") is True:
                    self.perms.authorize(ctx.telegram_id, Feature.NEW_MESSAGES, audit=False)
                    await client.whoami()
            except asyncio.CancelledError:
                raise
            except ClientAuthError:
                return                                        # вход обработает основной цикл
            except ClientRateLimited:
                wait = RATE_LIMIT_DELAY
                log.warning("Пинг онлайна user_id=%s: лимит запросов", ctx.user_id)
            except Exception as error:   # noqa: BLE001 — доступ снят/временная ошибка: попробуем в следующий цикл
                log.warning("Пинг онлайна user_id=%s: %s", ctx.user_id, type(error).__name__)
            await self._sleep(wait)

    def _auto_confirm_allowed(self, connection_id: int, deal_id: str) -> bool:
        entry = self._auto_confirm_backoff.get((connection_id, deal_id))
        return entry is None or self._clock() >= entry[0]

    def _auto_confirm_mark(self, connection_id: int, deal_id: str, *, retry: bool) -> None:
        """Экспоненциальный backoff для сделки, которая остаётся открытой после проверки."""
        key = (connection_id, str(deal_id))
        if not retry or not deal_id:
            self._auto_confirm_backoff.pop(key, None)
            return
        previous = self._auto_confirm_backoff.get(key)
        attempts = (previous[1] + 1) if previous else 1
        delay = min(AUTO_CONFIRM_RECHECK_MAX, AUTO_CONFIRM_RECHECK_BASE * (2 ** (attempts - 1)))
        self._auto_confirm_backoff[key] = (self._clock() + delay, attempts)
        if len(self._auto_confirm_backoff) > 2000:
            oldest = min(self._auto_confirm_backoff, key=self._auto_confirm_backoff.get)
            self._auto_confirm_backoff.pop(oldest, None)

    async def _is_event_source(self, ctx: UserContext, client, connection_id: int | None) -> bool:
        if (connection_id is None or ctx.scope.connection_id != connection_id
                or ctx.scope.user_id != ctx.user_id):
            return False
        connection = await asyncio.to_thread(ctx.scope.get_connection, connection_id)
        return bool(connection and connection.status == "active" and connection.playerok_account_id
                    and self.connections.is_current_client(ctx, client))

    async def _authorize_event(self, ctx: UserContext, client, connection_id: int | None,
                               feature: Feature, *, audit: bool = True) -> UserContext:
        # authorize() follows the UI selection. Only the verified listener supplies the event's shop.
        fresh = await asyncio.to_thread(self.perms.authorize, ctx.telegram_id, feature, audit=audit)
        if fresh.user_id != ctx.user_id or fresh.telegram_id != ctx.telegram_id or connection_id is None:
            raise ConnectionNotFound("Изменился владелец подключения.")
        bound = fresh.for_connection(connection_id)
        if not await self._is_event_source(bound, client, connection_id):
            raise ConnectionNotFound("Подключение события недоступно.")
        return bound

    async def _authorize_fulfillment(self, ctx: UserContext, client, connection_id: int) -> UserContext:
        plugin_ctx = await self._authorize_event(ctx, client, connection_id, Feature.PLUGINS, audit=False)
        await self._authorize_event(ctx, client, connection_id, Feature.AUTO_DELIVERY, audit=False)
        return plugin_ctx

    async def _dispatch_fulfillment(self, ctx, client, connection_id, deal) -> tuple[bool, bool]:
        """Return (local receipt to verify, external/manual review required). Never retry a claim."""
        deal_id = str(deal.get("id") or "").strip()
        item_id = str(deal.get("item_id") or "").strip()
        if (not deal_id or not item_id or not str(deal.get("chat_id") or "").strip()
                or deal_id != str(deal["id"]) or item_id != str(deal["item_id"])):
            return False, False  # No complete dispatch identity yet.
        try:
            binding = await asyncio.to_thread(ctx.scope.get_connection, connection_id)
            if self.connections.verified_cached_client(ctx, binding) is not client:
                return False, True
            claim = await asyncio.to_thread(ctx.scope.claim_fulfillment, binding, deal_id)
            if claim is None:
                return False, False
            # The two handlers accept different aliases. Never let them act on
            # an identity different from the one claimed above.
            if any(deal.get(k) and str(deal[k]) != deal_id for k in ("playerok_deal_id", "deal_id")):
                return False, True
            if deal.get("itemId") and str(deal["itemId"]) != item_id:
                return False, True
            mapped = await self.plugin_manager.is_kosell_mapped(ctx, deal) if self.plugin_manager else False
            if mapped is True and deal["status"] == "PAID":
                authorized = await self._authorize_fulfillment(ctx, client, connection_id)
            elif mapped is False and self.customer_delivery is not None:
                authorized = await self._authorize_event(ctx, client, connection_id, Feature.AUTO_DELIVERY)
            else:
                return False, True
            route = await asyncio.to_thread(ctx.scope.decide_fulfillment, claim, binding,
                                            deal_id, item_id, deal["status"], mapped)
            if self.connections.verified_cached_client(authorized, binding) is not client:
                return False, True
            if route == "review":
                return True, False  # The caller independently checks the existing receipt.
            if route == "local":
                result = await self.customer_delivery.handle(authorized, client, deal)
                return result == "sent", False
            if route == "kosell":
                await asyncio.to_thread(ctx.scope.claim_event, "auto_confirm_external_required", deal_id)
                authorized = await self._authorize_fulfillment(ctx, client, connection_id)
                if self.connections.verified_cached_client(authorized, binding) is client:
                    await self.plugin_manager.kosell_auto_fulfill(authorized, client, deal)
            return False, True
        except asyncio.CancelledError:
            raise
        except Exception as error:  # A read failure or a lost acknowledgement requires reconciliation.
            log.warning("Fulfillment held user_id=%s connection_id=%s exception=%s",
                        ctx.user_id, connection_id, type(error).__name__)
            return False, True

    async def _sync_review(self, ctx: UserContext, client, deal_id: str, item_id: str, *, paid: bool) -> bool:
        """Read back one observed confirmation without trusting an earlier callback."""
        cid = ctx.scope.connection_id
        bound = await self._authorize_event(ctx, client, cid, Feature.AUTO_CONFIRM, audit=False)
        if (await asyncio.to_thread(bound.scope.get_settings)).get("auto_confirm_enabled") is not True:
            return False
        binding = await self.auto_confirm.review_snapshot(bound, client)
        if binding is None:
            return False
        if paid and await self.auto_confirm.current_candidate(bound, client, deal_id, item_id) is not True:
            return False
        fresh = await client.get_deal(deal_id)
        if (fresh.get("status") != "CONFIRMED" or fresh.get("direction") != "OUT"
                or str(fresh.get("id") or "") != deal_id or requires_manual_delivery(fresh)
                or (item_id and str(fresh.get("item_id") or "") != item_id)):
            return False
        bound = await self._authorize_event(ctx, client, cid, Feature.AUTO_CONFIRM, audit=False)
        if (await asyncio.to_thread(bound.scope.get_settings)).get("auto_confirm_enabled") is not True:
            return False
        if paid and await self.auto_confirm.current_delivery(bound, client, fresh) is not True:
            return False
        if await self.auto_confirm.review_snapshot(bound, client) != binding:
            return False
        result = await asyncio.to_thread(
            ingest_deal, bound.scope, fresh,
            guard=lambda: self.auto_confirm.review_snapshot_now(bound, client) == binding)
        return result != "binding_changed"

    async def _auto_confirm_recovery_loop(self, ctx: UserContext, client, connection_id: int) -> None:
        """Периодически добирает SENT-сделки, если WebSocket-событие подтверждения потерялось."""
        while True:
            await asyncio.sleep(AUTO_CONFIRM_RECOVERY_EVERY)
            if self.auto_confirm is None:
                return
            try:
                confirm_ctx = await self._authorize_event(ctx, client, connection_id, Feature.AUTO_CONFIRM, audit=False)
                settings = await asyncio.to_thread(confirm_ctx.scope.get_settings)
                settings = settings if isinstance(settings, dict) else {}
                auto_confirm_enabled = settings.get("auto_confirm_enabled") is True
                if not auto_confirm_enabled:
                    continue
                # Review candidates cannot establish authorization for a provider
                # purchase or delivery. Keep this polling loop read-only upstream.
                confirmed_ids = await self.auto_confirm.recover_pending(
                    confirm_ctx, client, limit=20,
                    should_check=lambda deal_id: self._auto_confirm_allowed(connection_id, deal_id),
                    on_checked=lambda deal_id, outcome: self._auto_confirm_mark(
                        connection_id, deal_id, retry=outcome not in {"confirmed", "stale", "needs_review", "skipped"}
                    ),
                )
                synced = 0
                for deal_id in confirmed_ids:
                    self._auto_confirm_mark(connection_id, deal_id, retry=False)
                    try:
                        row = await asyncio.to_thread(confirm_ctx.scope.get_deal_by_playerok_id, deal_id)
                        if row and row.status in ("SENT", "PAID") and await self._sync_review(
                                confirm_ctx, client, deal_id, str(row.item_id or ""), paid=row.status == "PAID"):
                            synced += 1
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:  # noqa: BLE001 — подтверждение уже проверено в модуле
                        log.warning("auto confirm recovery sync user_id=%s: %s",
                                    ctx.user_id, type(error).__name__)
                if synced:
                    await self.refresh_balance(confirm_ctx, connection_id, force=True)
                    log.info("Автоподтверждение восстановлено (user_id=%s, count=%s)", ctx.user_id, synced)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — восстановление не должно ронять WebSocket
                if type(error).__name__ not in {"AccessDenied", "PermissionError"}:
                    log.warning("auto confirm recovery user_id=%s connection_id=%s: %s",
                                ctx.user_id, connection_id, type(error).__name__)

    async def _run_events_with_history(self, ctx: UserContext, client, on_deal,
                                       connection_id: int | None = None) -> None:
        """Поднимает WebSocket и одновременно выполняет сверку истории, чтобы уменьшить окно пропуска событий."""
        async def listen() -> None:
            if self.notifier is None and self.auto_replies is None:
                await client.run_deal_events(on_deal)
                return

            async def on_message(message: dict) -> None:
                if not await self._is_event_source(ctx, client, connection_id):
                    return
                if self.notifier is not None:
                    try:
                        await self.notifier.on_message(ctx, message)
                    except Exception as error:  # noqa: BLE001
                        log.error("message notifier: %s", type(error).__name__)
                if self.auto_replies is not None:
                    try:
                        auto_ctx = await self._authorize_event(ctx, client, connection_id, Feature.AUTOREPLY)
                    except Exception:
                        auto_ctx = None
                    if auto_ctx is not None:
                        try:
                            await self.auto_replies.handle_incoming(auto_ctx, client, message)
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:  # noqa: BLE001
                            log.error("auto reply: %s", type(error).__name__)
            await client.run_deal_events(on_deal, on_message=on_message)

        event_task = asyncio.create_task(listen())
        balance_task = (asyncio.create_task(self.refresh_balance(ctx, connection_id))
                        if connection_id is not None else None)
        # После короткого обрыва WebSocket не повторяем полный обход истории,
        # если недавно завершённая сверка уже подтвердила актуальность.
        history_fresh = (await self._history_sync_fresh(ctx)) if connection_id is not None else False

        async def completed_history():
            return (0, 0)

        sync_task = asyncio.create_task(
            completed_history() if history_fresh
            else self._sync_sales_history_until_success(ctx, client)
        )
        recent_task = (asyncio.create_task(self._recent_paid_loop(ctx, client, connection_id))
                       if connection_id is not None else None)
        items_task = (asyncio.create_task(self._sync_items_loop(ctx, client, connection_id))
                      if self.item_sync is not None and connection_id is not None else None)
        online_task = asyncio.create_task(self._online_keepalive_loop(ctx, client))
        auto_confirm_task = (asyncio.create_task(self._auto_confirm_recovery_loop(ctx, client, connection_id))
                             if self.auto_confirm is not None and connection_id is not None else None)
        review_task = None
        try:
            if connection_id is not None and callable(getattr(client, "list_my_reviews", None)):
                try:
                    await self._authorize_event(ctx, client, connection_id, Feature.SALES_STATS, audit=False)
                except Exception:
                    pass
                else:
                    review_task = asyncio.create_task(
                        self._sync_seller_reviews_loop(ctx, client, connection_id)
                    )
            pending = {event_task, sync_task}
            if recent_task is not None:
                pending.add(recent_task)
            while event_task in pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if event_task in done:
                    await event_task
                    return
                for task in done:
                    try:
                        await task
                    except (ClientAuthError, asyncio.CancelledError):
                        raise
                    except Exception as error:  # Live stream remains independent of reads.
                        log.warning("Сверка истории user_id=%s: %s", ctx.user_id, type(error).__name__)
        finally:
            extra = tuple(t for t in (items_task, online_task, auto_confirm_task, review_task, balance_task, recent_task) if t is not None)
            for task in (event_task, sync_task, *extra):
                if not task.done():
                    task.cancel()
            await asyncio.gather(event_task, sync_task, *extra, return_exceptions=True)

    async def handle_mock_procurement(self, ctx: UserContext, client, event: dict) -> str | None:
        """Explicit offline dispatch. None leaves the normal listener path unchanged."""
        if self.procurement_sandbox is None or self.perms.config.mock_mode is not True:
            return None
        from playerok.mock_procurement import is_mock_client
        if not is_mock_client(client):
            return None
        if not await self._is_event_source(ctx, client, ctx.scope.connection_id):
            return "ignored"
        return await self.procurement_sandbox.handle_deal(ctx, client, event)

    async def _run(self, ctx: UserContext, connection_id: int) -> None:
        if connection_id is None or ctx.scope.connection_id != connection_id:
            return
        delay = FIRST_DELAY
        while await asyncio.to_thread(self.perms.has_access, ctx.user_id):
            started = self._clock()
            client = None
            try:
                client = await self.connections.get_client(ctx, connection_id)

                async def on_deal(deal: dict, *, client=client) -> None:
                    if not await self._is_event_source(ctx, client, connection_id):
                        return
                    if self.procurement_sandbox is not None:
                        # Synthetic events must never enter live delivery, plugins or sales history.
                        if await self.handle_mock_procurement(ctx, client, deal) is not None:
                            return
                    result = await asyncio.to_thread(ingest_deal, ctx.scope, deal)
                    log.info("Сделка записана (user_id=%s): %s", ctx.user_id, result)
                    manual = deal.get("direction") == "OUT" and requires_manual_delivery(deal)
                    if not manual and self.event_workflows is not None and deal.get("direction") == "OUT":
                        try:
                            workflow_ctx = await self._authorize_event(
                                ctx, client, connection_id, Feature.AUTOMATION_REPEAT, audit=False
                            )
                            await self.event_workflows.handle_deal(workflow_ctx, deal)
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:  # noqa: BLE001 — сценарии не должны ронять WebSocket
                            log.warning("event workflows user_id=%s: %s", ctx.user_id, type(error).__name__)
                    if (deal.get("direction") == "OUT"
                            and deal.get("status") in ("PAID", "SENT", "CONFIRMED", "ROLLED_BACK", "REFUNDED", "REFUND", "FAILED", "CANCELLED", "CANCELED")
                            and not deal.get("chat_id")):
                        chat_id = await self._resolve_chat(ctx, client, deal)
                        if chat_id:
                            deal = {**deal, "chat_id": chat_id}
                    # Отдельный текстовый ответ после оплаты — не считается фактом выдачи товара.
                    if not manual and self.auto_replies is not None and isinstance(deal.get("review"), dict):
                        try:
                            review_ctx = await self._authorize_event(ctx, client, connection_id, Feature.AUTOREPLY)
                        except Exception:
                            review_ctx = None
                        if review_ctx is not None:
                            try:
                                await self.auto_replies.handle_review(review_ctx, client, deal)
                            except asyncio.CancelledError:
                                raise
                            except Exception as error:  # noqa: BLE001
                                log.error("review auto reply: %s", type(error).__name__)
                    if not manual and self.auto_replies is not None and deal.get("status") == "PAID":
                        try:
                            paid_ctx = await self._authorize_event(ctx, client, connection_id, Feature.AUTOREPLY)
                        except Exception:
                            paid_ctx = None
                        if paid_ctx is not None:
                            try:
                                # CRM overrides require a deal first recorded by this live callback.
                                await self.auto_replies.handle_paid(paid_ctx, client, deal, new_order=result == "new")
                            except asyncio.CancelledError:
                                raise
                            except Exception as error:  # noqa: BLE001
                                log.error("paid auto reply: %s", type(error).__name__)
                    if not manual and self.auto_replies is not None and deal.get("status") in ("SENT", "CONFIRMED", "ROLLED_BACK", "REFUNDED", "REFUND", "FAILED", "CANCELLED", "CANCELED"):
                        try:
                            reply_ctx = await self._authorize_event(ctx, client, connection_id, Feature.AUTOREPLY)
                        except Exception:
                            reply_ctx = None
                        if reply_ctx is not None:
                            try:
                                await self.auto_replies.handle_deal_event(reply_ctx, client, deal)
                            except asyncio.CancelledError:
                                raise
                            except Exception as error:  # noqa: BLE001
                                log.error("deal event auto reply: %s", type(error).__name__)
                    if deal.get("status") == "CONFIRMED" and result in ("new", "updated"):
                        await self.refresh_balance(ctx, connection_id)      # подтверждение меняет баланс
                    if self.notifier is not None:
                        try:
                            await self.notifier.on_deal(ctx, deal)
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:   # noqa: BLE001
                            log.error("notifier: %s", type(error).__name__)
                    if manual:
                        return
                    customer_sent = False
                    if self.delivery is not None and ctx.is_owner and deal.get("status") in ("PAID", "SENT"):
                        try:
                            # Service-license status is not a store-bound customer receipt.
                            await self.delivery.handle(ctx, client, deal)
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:   # noqa: BLE001
                            log.error("delivery: %s", type(error).__name__)
                    external_required = False
                    if (deal.get("direction") == "OUT" and deal.get("status") in ("PAID", "SENT")
                            and (self.customer_delivery is not None or self.plugin_manager is not None)):
                        customer_sent, external_required = await self._dispatch_fulfillment(
                            ctx, client, connection_id, deal
                        )

                    # Never mint a generic success marker. A customer callback
                    # is only a hint to recheck the durable store-specific proof.
                    if self.auto_confirm is not None and deal.get("status") in ("PAID", "SENT"):
                        try:
                            confirm_probe_ctx = await self._authorize_event(
                                ctx, client, connection_id, Feature.AUTO_CONFIRM, audit=False
                            )
                            external_required = external_required or await self.auto_confirm.requires_external_verification(
                                confirm_probe_ctx, deal
                            )
                        except Exception:
                            # Невозможность определить внешнюю выдачу не должна закрыть сделку.
                            # Если KOSell уже распознан выше, он всё равно остаётся защищённым.
                            pass
                    if deal.get("id") and external_required:
                        await asyncio.to_thread(ctx.scope.claim_event,
                                                "auto_confirm_external_required", str(deal.get("id")))
                    should_review = deal.get("status") == "SENT" or (deal.get("status") == "PAID" and customer_sent)
                    if self.auto_confirm is not None and should_review:
                        try:
                            confirm_ctx = await self._authorize_event(ctx, client, connection_id, Feature.AUTO_CONFIRM)
                        except Exception:
                            confirm_ctx = None
                        if confirm_ctx is not None:
                            try:
                                if deal.get("status") == "PAID":
                                    if await self.auto_confirm.current_delivery(confirm_ctx, client, deal) is not True:
                                        return
                                    confirm_result = await self.auto_confirm.handle_delivered(confirm_ctx, client, deal)
                                else:
                                    confirm_result = await self.auto_confirm.handle(confirm_ctx, client, deal)
                                if confirm_result == "confirmed":
                                    # Only ingest an independently observed confirmation for this exact deal.
                                    try:
                                        if await self._sync_review(
                                                confirm_ctx, client, str(deal["id"]), str(deal.get("item_id") or ""),
                                                paid=deal.get("status") == "PAID"):
                                            await self.refresh_balance(confirm_ctx, connection_id)
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception as error:  # noqa: BLE001 — статус сделки уже подтверждён
                                        log.warning("auto confirm sync: %s", type(error).__name__)
                                if confirm_result in {"retry", "unknown", "delivery_pending"} and self.notify:
                                    await self.notify(
                                        ctx.telegram_id,
                                        f"⚠️ Автоподтверждение сделки {str(deal.get('id') or '')[:80]} "
                                        f"не завершено ({confirm_result}). Проверьте статус сделки в Playerok.",
                                    )
                            except asyncio.CancelledError:
                                raise
                            except Exception as error:  # noqa: BLE001
                                log.error("auto confirm: %s", type(error).__name__)


                await self._run_events_with_history(ctx, client, on_deal, connection_id)
            except asyncio.CancelledError:
                raise
            except ConnectionNotFound:
                return
            except ClientAuthError:
                if await self._safe_auth_failed(ctx, connection_id, client):
                    return  # current session rejected; reauth required
                # A newer client may already be installed. Continue listener recovery.
            except ClientRateLimited:
                delay = max(delay, RATE_LIMIT_DELAY)
            except Exception as error:   # noqa: BLE001
                log.warning("Слушатель user_id=%s connection_id=%s: %s",
                            ctx.user_id, connection_id, _safe_error_detail(error))
            if self._clock() - started > HEALTHY_SECONDS:
                delay = FIRST_DELAY
            await self._sleep(delay)
            delay = min(delay * 2, MAX_DELAY)

    async def _resolve_chat(self, ctx: UserContext, client, deal: dict) -> str | None:
        """chat_id по списку чатов; при любой ошибке или неоднозначности — None (отправка пропускается)."""
        if ctx.scope.connection_id is None:
            return None
        deal_id = str(deal.get("id") or "")
        key = (ctx.user_id, ctx.scope.connection_id, deal_id)
        cached = self._chat_cache.get(key)
        if cached is not None and self._clock() < cached[0]:
            return cached[1]
        try:
            chat_id = await resolve_chat_id(client, deal)
        except asyncio.CancelledError:
            raise
        except ClientAuthError:
            raise
        except Exception as error:   # noqa: BLE001
            log.warning("chat resolve user_id=%s: %s", ctx.user_id, type(error).__name__)
            return None
        ttl = CHAT_CACHE_POSITIVE_TTL if chat_id else CHAT_CACHE_NEGATIVE_TTL
        if len(self._chat_cache) >= 500:
            self._chat_cache.pop(next(iter(self._chat_cache)))
        self._chat_cache[key] = (self._clock() + ttl, chat_id)
        if chat_id:
            await asyncio.to_thread(ctx.scope.log, "chat_resolved", "ok", f"deal={deal_id}")
        return chat_id

    async def _safe_auth_failed(self, ctx: UserContext, connection_id: int, client) -> bool:
        try:
            if client is None:
                # connect() performs its own failure transition under the lock.
                row = await asyncio.to_thread(ctx.scope.get_connection, connection_id)
                if row is None or row.status == "disabled":
                    return True
                rejected = row.status == "auth_failed"
            else:
                rejected = await self.connections.on_auth_error(ctx, connection_id, source_client=client)
        except ConnectionNotFound:
            return True
        if not rejected:
            return False
        if self.notify:
            try:
                await self.notify(ctx.telegram_id, "⚠️ Playerok отклонил доступ к вашему аккаунту. Войдите заново: /reauth")
            except Exception as error:   # noqa: BLE001
                log.warning("notify: %s", type(error).__name__)
        return True
