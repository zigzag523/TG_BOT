"""Read-only listing age helpers. Legacy recreation operations require manual review."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from core.connections import ClientAuthError, ClientError, ClientRateLimited, ClientTransientError
from core.listing_safety import LISTING_POLICY_NOTICE, is_quantity_item
from core.permissions import AccessDenied, UserContext
from database.repository import utcnow

# Короткое ожидание при проверке статуса без записи.
VERIFY_POLLS, VERIFY_DELAY = 5, 1.5
OLD_ITEM_AGE_DAYS = 15                      # значение по умолчанию; срок настраивается пользователем в пределах ниже
MIN_AGE_DAYS, MAX_AGE_DAYS = 1, 29
APPROVAL_LIFETIME_DAYS = 30                 # расчётная модель проекта, не подтверждённый общий срок Playerok
OLD_ITEM_PAGE_SIZE, OLD_ITEM_MAX_PAGES = 20, 15
OLD_ITEM_SCAN_DELAY = 2.5  # пауза перед каждым дополнительным запросом даты approvalDate
OLD_ITEM_PAGE_DELAY = 2.0  # пауза между страницами списка
MAX_OLD_ITEMS_PER_RUN = 30
BAD_FINAL = frozenset({"DECLINED", "BLOCKED", "EXPIRED", "DELETED", "REMOVED"})


class RecreateInputError(ValueError):
    pass


def normalize_age_days(value: Any) -> int:
    """Проверяет окно до окончания карточки: целое число 1–29 дней."""
    text = str(value).strip()
    if not text.isdigit() or not MIN_AGE_DAYS <= int(text) <= MAX_AGE_DAYS:
        raise RecreateInputError(f"Укажите целое число дней от {MIN_AGE_DAYS} до {MAX_AGE_DAYS}.")
    return int(text)


def age_days_from_settings(settings: dict[str, Any]) -> int:
    """Возвращает порог возраста карточки; старые настройки переводятся из окна до окончания."""
    return APPROVAL_LIFETIME_DAYS - expiry_days_from_settings(settings)


def expiry_days_from_settings(settings: dict[str, Any]) -> int:
    """Сколько дней до EXPIRED должно оставаться для попадания карточки в пересоздание.

    Старый ключ recreate_age_days хранил возраст карточки. Пересчитываем его так,
    чтобы после обновления пользователь получил ровно прежнюю выборку товаров.
    """
    try:
        if "recreate_expiry_days" in settings:
            return normalize_age_days(settings["recreate_expiry_days"])
        if "recreate_age_days" in settings:
            old_age = normalize_age_days(settings["recreate_age_days"])
            return APPROVAL_LIFETIME_DAYS - old_age
        return OLD_ITEM_AGE_DAYS
    except RecreateInputError:
        return OLD_ITEM_AGE_DAYS


def remaining_days_from_approval(approval_date: Any, now: datetime) -> int | None:
    """Оценка дней до EXPIRED: проектная модель 30 дней от approvalDate."""
    approved = _parse_utc(approval_date)
    if approved is None:
        return None
    remaining = (approved + timedelta(days=APPROVAL_LIFETIME_DAYS) - now.astimezone(timezone.utc)).total_seconds()
    return max(0, math.ceil(remaining / 86400))


def _same_price(a: Any, b: Any) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except (InvalidOperation, ValueError):
        return False


def compare_item(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Список расхождений между ожидаемой карточкой и фактической; пусто — совпало."""
    diff = []
    if str(actual.get("name") or "").strip() != str(expected["name"]).strip():
        diff.append("name")
    if not _same_price(actual.get("price"), expected["price"]):
        diff.append("price")
    if str(actual.get("description") or "").strip() != str(expected["description"]).strip():
        diff.append("description")
    return diff


def _parse_utc(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def compare_recreate_snapshots(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Сверяет всю копируемую структуру, не выводя значения приватных dataFields."""
    diff = compare_item(old, new)
    if old.get("category_id") != new.get("category_id"):
        diff.append("category")
    if old.get("obtaining_id") != new.get("obtaining_id"):
        diff.append("obtaining_type")
    old_attrs = json.dumps(old.get("attributes"), ensure_ascii=False, sort_keys=True, default=str)
    new_attrs = json.dumps(new.get("attributes"), ensure_ascii=False, sort_keys=True, default=str)
    if old_attrs != new_attrs:
        diff.append("attributes")
    old_fields = {str(x.get("fieldId")): str(x.get("value")) for x in old.get("fields", [])}
    new_fields = {str(x.get("fieldId")): str(x.get("value")) for x in new.get("fields", [])}
    if old_fields != new_fields:
        diff.append("data_fields")
    if len(new.get("photo_urls", [])) < len(old.get("photo_urls", [])):
        diff.append("photos")
    if new.get("masked"):
        diff.append("masked_fields")
    return diff


class RecreateService:
    def __init__(self, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable = utcnow):
        self._sleep, self._clock = sleep, clock

    async def run(
        self, ctx: UserContext, client, items: list[dict],
        should_stop: Callable[[], bool] = lambda: False, progress=None,
    ) -> dict:
        raise AccessDenied("listing_policy", LISTING_POLICY_NOTICE)

    async def recreate_one(self, ctx: UserContext, client, item: dict) -> str:
        return LISTING_POLICY_NOTICE

    async def _continue(self, ctx: UserContext, client, old_id: str, new_id: str, op_status: str, expected: dict) -> str:
        return LISTING_POLICY_NOTICE

    async def find_older_than_15_days(
        self, client, limit: int = 1, excluded_ids: set[str] | None = None
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Совместимая обёртка: срок по умолчанию (15 дней)."""
        return await self.find_older_than(client, limit, excluded_ids, OLD_ITEM_AGE_DAYS)

    async def find_older_than(
        self, client, limit: int = 1, excluded_ids: set[str] | None = None, age_days: int = OLD_ITEM_AGE_DAYS,
        ctx: UserContext | None = None, progress=None,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Ищет собственные APPROVED-карточки старше age_days по approvalDate, от самых старых к новым.

        С ctx работает через кэш товаров (обновляется одним проходом, даты запрашиваются только у новых);
        без ctx — прежний прямой обход Playerok."""
        age_days = normalize_age_days(age_days)
        if ctx is not None:
            return await self._find_older_cached(ctx, client, limit, excluded_ids, age_days, progress)
        limit = max(1, min(int(limit), MAX_OLD_ITEMS_PER_RUN))
        excluded_ids = {str(value) for value in (excluded_ids or set())}
        now = self._clock().astimezone(timezone.utc)
        cutoff = now - timedelta(days=age_days)
        candidates: list[dict[str, Any]] = []
        cursor = None
        checked = 0
        truncated = False
        for page_no in range(OLD_ITEM_MAX_PAGES):
            page = await client.list_my_items("APPROVED", cursor, OLD_ITEM_PAGE_SIZE)
            rows = page.get("items", [])
            if not isinstance(rows, list):
                raise ClientError("Playerok вернул некорректный список товаров.")
            for row in rows:
                item_id = str(row.get("id") or "")
                if not item_id or item_id in excluded_ids or is_quantity_item(row):
                    continue
                approved_text = row.get("approval_date")
                if not approved_text:
                    if checked:
                        await self._sleep(OLD_ITEM_SCAN_DELAY)
                    approved_text = await client.get_item_approval_date(item_id)
                checked += 1
                approved = _parse_utc(approved_text)
                if approved is None or approved > cutoff:
                    continue
                candidates.append({
                    "id": item_id, "name": str(row.get("name") or "Без названия")[:70],
                    "approval_date": approved.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "age_days": (now - approved).days,
                    "remaining_days": remaining_days_from_approval(approved, now),
                })
            has_next = bool(page.get("has_next"))
            next_cursor = page.get("end_cursor")
            if not has_next or not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
            if page_no + 1 >= OLD_ITEM_MAX_PAGES:
                truncated = True
            else:
                await self._sleep(OLD_ITEM_PAGE_DELAY)
        candidates.sort(key=lambda entry: entry["approval_date"])
        return candidates[:limit], checked, truncated

    async def _find_older_cached(self, ctx, client, limit, excluded_ids, age_days, progress):
        from modules.item_sync import ItemSync
        limit = max(1, min(int(limit), MAX_OLD_ITEMS_PER_RUN))
        excluded = {str(v) for v in (excluded_ids or set())}
        await ItemSync(self._sleep).run(ctx, client, ("APPROVED",), progress)
        now = self._clock().astimezone(timezone.utc)
        cutoff = (now - timedelta(days=age_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = await asyncio.to_thread(ctx.scope.items_cache_old, "APPROVED", cutoff, limit + len(excluded))
        checked = await asyncio.to_thread(ctx.scope.items_cache_count, "APPROVED")
        out = []
        for row in rows:
            if row["id"] in excluded:
                continue
            approved = _parse_utc(row["approval_date"])
            if approved is None:
                continue
            out.append({"id": row["id"], "name": str(row["name"])[:70],
                        "approval_date": approved.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "age_days": (now - approved).days,
                        "remaining_days": remaining_days_from_approval(approved, now)})
        return out[:limit], checked, False

    async def run_older_items(
        self, ctx: UserContext, client, item_ids: list[str],
        should_stop: Callable[[], bool] = lambda: False, age_days: int = OLD_ITEM_AGE_DAYS,
    ) -> dict:
        raise AccessDenied("listing_policy", LISTING_POLICY_NOTICE)

    async def _recreate_old_one(self, ctx: UserContext, client, old_id: str,
                                age_days: int = OLD_ITEM_AGE_DAYS) -> tuple[str, str]:
        return "blocked", LISTING_POLICY_NOTICE

    async def _continue_old(self, ctx: UserContext, client, old_id: str, new_id: str, op_status: str,
                            old_snapshot: dict, initial_profile: dict | None = None) -> tuple[str, str]:
        return "blocked", LISTING_POLICY_NOTICE

    async def reconcile_unknown(self, ctx: UserContext, client, old_id: str, expected: dict[str, Any]) -> tuple[str, str | None]:
        return "blocked", None

    async def recover_pending(self, ctx: UserContext, client, limit: int = 3, *, force: bool = False) -> dict:
        return {"done": [], "failed": [], "stopped": LISTING_POLICY_NOTICE, "adopted": [], "checked": 0}

    async def retry_pending(self, ctx: UserContext, client, limit: int = 3, *, force: bool = False) -> dict:
        return {"done": [], "failed": [], "stopped": LISTING_POLICY_NOTICE, "adopted": [], "checked": 0}

    async def _wait_approved(self, client, new_id: str) -> dict | None:
        """Проверка статуса без перехода к публикации или удалению."""
        for attempt in range(VERIFY_POLLS):
            if attempt:
                await self._sleep(VERIFY_DELAY)
            try:
                got = await client.get_item(new_id)
            except (ClientRateLimited, ClientAuthError):
                raise
            except ClientTransientError:
                # SDK уже выполнил внутренние повторы чтения. Не запускаем ещё один цикл
                # поверх cooldown/5xx.
                logging.getLogger(__name__).warning("recreate_approval_check outcome=transient_error")
                return None
            except ClientError:
                raise
            if got.get("status") == "APPROVED" or got.get("status") in BAD_FINAL:
                return got
        return None
