"""Адаптер PlayerokAPI 0.3.0 для ConnectionManager и доменных портов.

Результаты SDK нормализуются в DTO проекта; модули не вызывают PlayerokAPI напрямую.
Реальные операции с аккаунтом Playerok в этой сборке не проходили live smoke-test —
мутации нужно вводить осторожно, начиная с одной тестовой карточки.
Защита от возможного «синглтона» Account: после создания проверяется, что клиент работает именно с
переданным токеном; иначе подключение отклоняется (чужой токен не используется).
Библиотека импортируется внутри функций — сервис и тесты работают и без неё.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import json
import re
import contextlib
import tempfile
import time
import logging
import math
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from core.connections import (ClientAuthError, ClientError, ClientForbidden, ClientNotSent, ClientRateLimited,
                              ClientItemNotFound, ClientItemNotOwned, ClientTransientError, ClientValidationError)

PREFLIGHT_HEADERS = {"Apollo-Require-Preflight": "true"}

# Persisted query observed in the official Playerok seller UI (/sell) HAR.
# SDK 0.3.0 sends this operation as an unpersisted POST; the web client uses GET + APQ.
_GRAPHQL_URL = "https://playerok.com/graphql"
_OBTAINING_TYPES_PERSISTED_HASH = "94fbe1956ea1fc83c1645494b955456fa4f6d29df2d9d90482b1aef0cb27c46a"
_TRANSACTIONS_PERSISTED_HASH = "bc345a7798c34e41ef1cf557d1b953afc16f28885a71b13c2d98e2313d156963"

logger = logging.getLogger(__name__)

_RECREATE_EXTRAS_QUERY = """
query RecreateItemExtras($id: UUID) {
    item(id: $id) {
        id
        attributes
        dataMask { masked canReveal }
        ... on MyItem { approvalDate }
    }
}
"""
_RECREATE_SNAPSHOT_DETAILS_QUERY = """
query RecreateItemSnapshotDetails($id: UUID) {
    item(id: $id) {
        id
        attributes
        dataMask { masked canReveal }
        dataFields { id label value type inputType required hidden copyable }
        obtainingType { id name gameCategoryId }
        ... on MyItem { approvalDate }
    }
}
"""
_STRUCTURE_QUERY = """
query ItemStructure($id: UUID) {
    item(id: $id) { id attributes }
}
"""
_STRUCTURE_FULL_QUERY = """
query ListingItemStructure($id: UUID) {
    item(id: $id) {
        id
        category { id }
        obtainingType { id }
        attributes
    }
}
"""
_STRUCTURE_OPTION_KEYS = ("id", "group", "label", "type", "field", "value", "value_range_limit")

# PlayerokAPI 0.3.0's ItemProfile projection is the safe baseline for items.search.
# Add only fields that ItemProfile.from_dict already supports. Do not request `description`:
# it belongs to the full Item model and is not part of the list profile projection.
_MY_ITEMS_WITH_METRICS_QUERY = """
query MyItemsWithMetrics($filter: ItemFilter, $pagination: Pagination, $sort: Sort) {
    items(filter: $filter, pagination: $pagination, sort: $sort) {
        edges { node {
            __typename id slug name price rawPrice status priority
            game { id slug name type }
            category { id slug name }
            user { id username avatarURL }
            attachment { id url }
            ... on MyItemProfile { viewsCounter dealsCounter createdAt approvalDate }
        } }
        pageInfo { startCursor endCursor hasNextPage hasPreviousPage }
        totalCount
    }
}
"""

# The SDK Deal model reads updatedAt, but its standard deals.search projection omits it.
# Include it in history reads so ROLLED_BACK deals can be assigned their last API update time.
_DEAL_FIELDS_WITH_UPDATED_AT = """
id status prevStatus statusDescription direction hasProblem obtaining
commentFromBuyer isAutomated createdAt updatedAt completedAt statusExpirationDate
reportProblemEnabled
obtainingMask { masked canReveal }
gameCategoryWarnings { id title text status gameCategoryId obtainingTypeId }
obtainingTypeWarnings { id title text status gameCategoryId obtainingTypeId }
item { __typename id name price }
user { id username avatarURL }
completedBy { id username }
chat { id }
transaction { id value fee status operation providerId createdAt }
testimonial { id rating text status }
"""
_DEALS_WITH_UPDATED_AT_QUERY = f"""
query DealsWithUpdatedAt($pagination: Pagination, $filter: ItemDealFilter!, $sort: Sort) {{
    deals(pagination: $pagination, filter: $filter, sort: $sort) {{
        edges {{ node {{ {_DEAL_FIELDS_WITH_UPDATED_AT} }} }}
        pageInfo {{ startCursor endCursor hasNextPage hasPreviousPage }}
        totalCount
    }}
}}
"""
_DEAL_WITH_UPDATED_AT_QUERY = f"""
query DealWithUpdatedAt($id: UUID!) {{
    deal(id: $id) {{ {_DEAL_FIELDS_WITH_UPDATED_AT} }}
}}
"""

def _value(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


_BALANCE_ALIASES: dict[str, tuple[str, ...]] = {
    "value": ("value", "total", "total_balance", "totalBalance"),
    "available": ("available", "spendable", "spendable_balance", "spendableBalance"),
    "frozen": ("frozen", "locked", "locked_balance", "lockedBalance"),
    "withdrawable": ("withdrawable", "withdrawable_balance", "withdrawableBalance"),
    "pending_income": ("pending_income", "pendingIncome"),
}


def _balance_field(source: Any, aliases: tuple[str, ...]) -> Any:
    """Read only fields actually present in SDK raw payloads.

    PlayerokAPI 0.3.0 normalizes a missing UserBalance.frozen to 0.0.
    Its raw payload preserves the distinction between absent and real zero.
    """
    payload = source if isinstance(source, dict) else _value(source, "raw", None)
    if isinstance(payload, dict):
        for name in aliases:
            if name in payload:
                return payload[name]
        return None
    for name in aliases:
        value = _value(source, name, None)
        if value is not None:
            return value
    return None


def _identifier(obj: Any) -> str:
    return str(_value(obj, "id", "") or "").strip()


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def _lookup(ref: str) -> dict[str, str]:
    """Ссылочный slug Playerok имеет 12-hex префикс; обычный ID ищем как item_id."""
    ref = str(ref).strip()
    if _UUID_RE.match(ref) or not re.match(r"^[0-9a-f]{12}-.+", ref, re.IGNORECASE):
        return {"item_id": ref}
    return {"slug": ref}


def _utc_iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _field_rows(raw: Any) -> list[Any]:
    if isinstance(raw, dict):
        for key in ("dataFields", "data_fields", "fields"):
            rows = raw.get(key)
            if isinstance(rows, (list, tuple)):
                return list(rows)
        if raw and all(not isinstance(v, (dict, list, tuple)) for v in raw.values()):
            return [{"id": k, "value": v} for k, v in raw.items()]
        return []
    return list(raw) if isinstance(raw, (list, tuple)) else []


def _is_masked_field(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(text) and all(ch in "*•●·" for ch in text)



def _retry_after_seconds(error: BaseException) -> float | None:
    """Возвращает явный Retry-After (секунды или HTTP-date), если он есть."""
    candidates = [getattr(error, "retry_after", None), getattr(error, "retryAfter", None)]
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        candidates.append(headers.get("Retry-After") or headers.get("retry-after"))
    for value in candidates:
        if value is None:
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            try:
                stamp = parsedate_to_datetime(str(value))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                seconds = (stamp - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                continue
        if seconds >= 0:
            return min(86_400.0, max(1.0, seconds))
    return None


def _rate_limit_delay(error: BaseException, fallback: float) -> float:
    """Уважает Retry-After; fallback используется только при отсутствии заголовка."""
    explicit = _retry_after_seconds(error)
    if explicit is not None:
        return explicit
    return min(300.0, max(1.0, fallback))


def _status_code(error: BaseException) -> int | None:
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _is_unauthorized_error(error: BaseException) -> bool:
    """Совместимо с экспортом исключений через PlayerokAPI.exceptions в 0.3.0."""
    return _status_code(error) == 401 or type(error).__name__ in {
        "UnauthorizedError", "AuthRequiredError", "TokenError",
    }


def _is_retryable_read_error(error: BaseException) -> bool:
    """Только сетевой сбой до ответа или 5xx; мутации этим helper не повторяются."""
    status = _status_code(error)
    if status is not None:
        return 500 <= status <= 599
    if type(error).__name__ in {
        "NetworkError", "RequestTimeoutError", "ConnectError", "ConnectTimeout",
        "ReadTimeout", "WriteTimeout", "PoolTimeout", "TimeoutException",
    }:
        return True
    return isinstance(error, (httpx.TransportError, httpx.TimeoutException))


def _translate(error: BaseException) -> ClientError:
    """PlayerokAPI/сеть -> типы ошибок менеджера. Тексты исходных ошибок наружу не передаём."""
    if isinstance(error, ClientError):
        return error
    status = _status_code(error)
    error_name = type(error).__name__
    # В 0.3.0 HTTP-исключения находятся в PlayerokAPI.exceptions; распознаём также
    # по имени/коду, чтобы не зависеть от реэкспорта классов в PlayerokAPI.__init__.
    if status == 401 or error_name in {"UnauthorizedError", "AuthRequiredError", "TokenError"}:
        return ClientAuthError("Playerok отклонил доступ.")
    if status == 429 or error_name == "RateLimitError":
        return ClientRateLimited("Playerok ограничил частоту запросов.")
    if status == 403 or error_name == "ForbiddenError":
        return ClientForbidden("ForbiddenError status=403 (нет доступа к операции)")
    # Для диагностики в лог идёт класс ошибки и код ответа; текст — только у TypeError/AttributeError
    # (несовпадение сигнатур SDK, секретов там нет). Текст остальных ошибок может содержать токен — не передаём.
    name = f"{type(error).__module__}.{type(error).__name__}"
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    if status in (400, 409, 422) or any(token in name.casefold() for token in ("validation", "invalidinput", "badrequest")):
        # 409 — конфликт состояния (например, карточка уже изменена): это не временный сбой,
        # повторять автоматически нельзя, решение принимает пользователь.
        return ClientValidationError("Playerok отклонил введённые данные.")
    detail = f" status={status}" if isinstance(status, int) else ""
    if isinstance(error, (TypeError, AttributeError)):
        detail += ": " + " ".join(str(error).split())[:160]
    return ClientTransientError(name + detail)


def _enum(value) -> str:
    """Нормализует SDK Enum по имени, а не по числовому wire-коду.

    В PlayerokAPI статусы/направления транзакций — Enum с числовыми value:
    например IN=0 и OUT=1. Для доменной логики нужны стабильные имена IN/OUT.
    Строковые значения и обычные числа сохраняем как есть.
    """
    if value is None:
        return ""
    name = getattr(value, "name", None)
    if isinstance(name, str) and name.strip():
        return name.strip().upper()
    raw = getattr(value, "value", value)
    return str(raw).strip().upper() if raw is not None else ""


def _deal_dict(deal) -> dict | None:
    """Стабильная DTO сделки; для возврата используем лог события или updatedAt API."""
    if deal is None:
        return None
    item = _value(deal, "item")
    status = _enum(_value(deal, "status"))
    refund_times = []
    for log_row in (_value(deal, "logs", None) or []):
        raw_event = _value(log_row, "event")
        event_name = str(getattr(raw_event, "name", "") or "").strip().upper()
        event_value = _enum(raw_event)
        # PlayerokAPI ItemLogEvents — IntEnum; DEAL_ROLLED_BACK имеет value=3.
        if event_name in {"DEAL_ROLLED_BACK", "ROLLED_BACK"} or event_value in {"DEAL_ROLLED_BACK", "ROLLED_BACK", "3", "6"}:
            stamp = _utc_iso(_value(log_row, "created_at") or _value(log_row, "createdAt"))
            if stamp:
                refund_times.append(stamp)
    buyer = (_value(deal, "buyer") or _value(deal, "customer") or _value(deal, "user"))
    # У разных версий PlayerokAPI фактическая сумма сделки может быть на Deal,
    # а item.price — уже текущая цена карточки. Приоритет всегда у суммы сделки.
    transaction = _value(deal, "transaction", None)
    transaction_value = _value(transaction, "value", None)
    deal_price = transaction_value if transaction_value not in (None, "") else next(
        (_value(deal, key, None) for key in
         ("price", "amount", "total_amount", "paid_amount", "value")
         if _value(deal, key, None) not in (None, "")), None
    )
    if deal_price is not None and not isinstance(deal_price, (str, int, float)):
        deal_price = (_value(deal_price, "value", None) or _value(deal_price, "amount", None)
                      or _value(deal_price, "price", None))
    review_raw = _value(deal, "review", None) or _value(deal, "testimonial", None)
    review = None
    if review_raw is not None:
        review_rating = _value(review_raw, "rating", None)
        try:
            review_rating = int(review_rating) if review_rating is not None else None
        except (TypeError, ValueError, OverflowError):
            review_rating = None
        review = {"id": str(_value(review_raw, "id", "") or "")[:128],
                  "rating": review_rating,
                  "text": str(_value(review_raw, "text", "") or "")[:1200]}
    buyer_username = str(_value(buyer, "username", "") or "").strip().lstrip("@")[:80] or None
    buyer_name = str(_value(buyer, "display_name", "") or _value(buyer, "name", "") or "").strip()[:160] or None
    if not buyer_name:
        buyer_name = " ".join(str(_value(buyer, key, "") or "").strip()
                              for key in ("first_name", "last_name")).strip()[:160] or None
    return {
        "id": str(_value(deal, "id", "") or ""),
        "status": status,
        "direction": _enum(_value(deal, "direction")),
        "created_at": _value(deal, "created_at") or _value(deal, "createdAt"),
        "completed_at": _value(deal, "completed_at") or _value(deal, "completedAt"),
        # SDK 0.3.0 does not select logs in deals.search. updatedAt is present on Deal
        # and is the best historical event timestamp available for a rolled-back deal.
        "refund_at": max(refund_times) if refund_times else (
            _utc_iso(_value(deal, "updated_at") or _value(deal, "updatedAt"))
            if status == "ROLLED_BACK" else None
        ),
        "item_name": str(_value(item, "name", "") or ""),
        # Только текущая item.price. raw_price — прежняя цена и не является ценой продажи.
        # Не подменяем сумму сделки текущей ценой карточки: это разные значения.
        # Если transaction.value/Deal.price недоступны, цена останется неизвестной.
        "item_price": deal_price,
        "item_id": str(_value(item, "id", "") or ""),
        "chat_id": str(_value(deal, "chat_id", "") or _value(_value(deal, "chat"), "id", "") or ""),
        "buyer_id": str(_value(buyer, "id", "") or ""),
        "buyer_username": buyer_username,
        "buyer_name": buyer_name,
        "review": review,
    }


def _item_dict(item) -> dict | None:
    """Карточка товара. «Свой» определяется как в good37 is_owned_item_profile: user.id или is_mine."""
    if item is None:
        return None
    return {"id": str(_value(item, "id", "") or ""), "name": str(_value(item, "name", "") or ""),
            "slug": str(_value(item, "slug", "") or ""),
            "price": _value(item, "price"), "raw_price": _value(item, "raw_price"),
            "prev_price": _value(item, "prev_price"), "status": _enum(_value(item, "status")),
            "description": str(_value(item, "description", "") or ""),
            "owner_id": str(_value(_value(item, "user"), "id", "") or ""),
            "is_mine": _value(item, "is_mine") is True,
            "approval_date": _utc_iso(_value(item, "approval_date") or _value(item, "approvalDate")),
            # created_at — фактическое создание карточки; approval_date — публикация/одобрение.
            "created_at": _utc_iso(_value(item, "created_at") or _value(item, "createdAt")),
            "views_counter": next((value for key in ("views_counter", "viewsCounter", "views_count", "viewsCount", "view_count", "viewCount", "views")
                                    if (value := _value(item, key)) is not None), None),
            "deals_counter": next((value for key in ("deals_counter", "dealsCounter", "deals_count", "dealsCount", "sales_count", "salesCount", "deals")
                                    if (value := _value(item, key)) is not None), None),
            "priority": _enum(_value(item, "priority")),
            "priority_position": _value(item, "priority_position") if _value(item, "priority_position") is not None else _value(item, "priorityPosition")}


def _message_dict(message, me_id: str) -> dict | None:
    """Поля сообщения по README PlayerokAPI и good37: id, chat_id, author_id, text, is_system и пр.
    Свои, системные, автоответы и рассылки отбрасываются (как в good37)."""
    if message is None or any(getattr(message, f, False) for f in ("is_system", "is_auto_response", "is_bulk_messaging")):
        return None
    author_obj = _value(message, "author", None) or _value(message, "user", None)
    author = str(_value(message, "author_id", None) or _value(author_obj, "id", "") or "")
    if me_id and author == me_id:
        return None
    username = str(_value(author_obj, "username", "") or "").strip().lstrip("@")[:80] or None
    buyer_name = str(_value(author_obj, "display_name", "") or _value(author_obj, "name", "") or "").strip()[:160] or None
    if not buyer_name:
        buyer_name = " ".join(str(_value(author_obj, key, "") or "").strip()
                              for key in ("first_name", "last_name")).strip()[:160] or None
    return {"id": str(_value(message, "id", "") or ""), "chat_id": str(_value(message, "chat_id", "") or ""),
            "text": str(_value(message, "text", "") or ""), "author_id": author,
            "buyer_name": buyer_name, "buyer_username": username}


class ApiGate:
    """Общий для процесса лимитер запросов к Playerok.

    Не чаще одного запроса за min_interval секунд на ВСЕХ пользователей вместе. Тариф влияет только на очередь:
    запрос старшего тарифа обходит до PRIORITY_STEP чужих запросов, число запросов в секунду не растёт.
    """
    PRIORITY_STEP = 20

    def __init__(self, min_interval: float = 0.25, *, sleep=asyncio.sleep, monotonic=time.monotonic):
        self.min_interval = max(0.0, float(min_interval))
        self._sleep, self._monotonic = sleep, monotonic
        self._heap: list[tuple[int, int, asyncio.Future]] = []
        self._seq = itertools.count()
        self._next_at = 0.0
        self._runner: asyncio.Task | None = None

    async def acquire(self, priority: int = 0) -> None:
        if self.min_interval <= 0:
            return
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (next(self._seq) - int(priority) * self.PRIORITY_STEP, id(future), future))
        if self._runner is None or self._runner.done():
            self._runner = asyncio.get_running_loop().create_task(self._run())
        await future

    async def _run(self) -> None:
        while self._heap:
            wait = self._next_at - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
            while self._heap:
                _, _, future = heapq.heappop(self._heap)
                if not future.done():          # отменённые ожидания пропускаем
                    future.set_result(None)
                    self._next_at = self._monotonic() + self.min_interval
                    break


class PlayerokClient:
    # Все команды и фоновые задачи используют один экземпляр клиента на подключение.
    # Общий pacing/cooldown; чтения ограничены тремя in-flight, записи эксклюзивны.
    def __init__(
        self,
        account: Any,
        stack: contextlib.AsyncExitStack,
        *,
        min_request_interval: float = 0.0,
        rate_limit_base: float = 90.0,
        max_rate_limit_wait: float = 120.0,
        read_retry_attempts: int = 1,
        sleep=asyncio.sleep,
        monotonic=time.monotonic,
        gate: ApiGate | None = None,
        priority: int = 0,
    ):
        self._account, self._stack = account, stack
        self._gate, self.priority = gate, int(priority)     # priority = ранг тарифа; выставляет ConnectionManager
        self._base_interval = max(0.0, float(min_request_interval))
        self._last_rate_limit_at = float("-inf")
        # _api_lock резервирует слот по времени; до трёх read-запросов могут выполняться одновременно.
        # Записи получают все слоты и остаются строго последовательными.
        self._api_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._read_slots = asyncio.Semaphore(3)
        self._min_request_interval = max(0.0, float(min_request_interval))
        self._rate_limit_base = max(60.0, float(rate_limit_base))
        self._max_rate_limit_wait = max(60.0, float(max_rate_limit_wait))
        self._read_retry_attempts = max(1, int(read_retry_attempts))
        self._sleep, self._monotonic = sleep, monotonic
        self._next_api_at = 0.0
        self._blocked_until = 0.0
        self._rate_limit_streak = 0
        self._owned_item_ids: set[str] = set()
        self._auth_refresh_lock = asyncio.Lock()
        self._auth_generation = 0
        self._session_persist_callback: Callable[[str], Awaitable[None]] | None = None

    async def _reserve_api_slot(self) -> None:
        """Резервирует общий слот частоты, не удерживая lock во время сетевого I/O."""
        while True:
            async with self._api_lock:
                now = self._monotonic()
                wait = max(self._next_api_at - now, self._blocked_until - now)
                if wait <= 0:
                    self._next_api_at = now + self._min_request_interval
                    break
            await self._sleep(wait)
        if self._gate is not None:
            await self._gate.acquire(self.priority)

    async def _rate_limit(self, error: BaseException, retry: bool) -> float:
        async with self._api_lock:
            self._rate_limit_streak += 1
            self._last_rate_limit_at = self._monotonic()
            # После 429 автоматически замедляем общий поток запросов.
            self._min_request_interval = min(3.0, max(1.0, self._min_request_interval * 2.0))
            fallback = min(
                self._rate_limit_base + 30.0 * (self._rate_limit_streak - 1),
                self._max_rate_limit_wait,
            )
            explicit_retry_after = _retry_after_seconds(error)
            delay = (
                explicit_retry_after
                if explicit_retry_after is not None
                else min(self._max_rate_limit_wait, _rate_limit_delay(error, fallback))
            )
            self._blocked_until = max(self._blocked_until, self._monotonic() + delay)
        logging.getLogger(__name__).warning(
            "Playerok API rate limit: cooldown=%ss; safe_read_retry=%s",
            int(delay), retry,
        )
        return delay

    def set_session_persist_callback(self, callback: Callable[[str], Awaitable[None]]) -> None:
        """Подключает сохранение обновлённой SDK-сессии в зашифрованное хранилище."""
        self._session_persist_callback = callback

    async def _refresh_session(self, observed_generation: int) -> bool:
        """Один refresh на группу конкурентных 401; False означает, что нужен повторный вход."""
        async with self._auth_refresh_lock:
            if self._auth_generation != observed_generation:
                return True  # другой запрос уже обновил access/refresh
            auth_service = getattr(self._account, "auth_service", None)
            refresh = getattr(auth_service, "refresh", None)
            if not callable(refresh):
                return False
            try:
                session = await refresh()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # SDK ошибки могут содержать URL/payload
                translated = _translate(error)
                if isinstance(translated, ClientAuthError):
                    return False
                if isinstance(translated, ClientRateLimited):
                    raise translated from None
                raise ClientTransientError("Не удалось обновить сессию Playerok.") from None
            if session is None:
                return False

            if self._session_persist_callback is not None:
                try:
                    from playerok.auth import _pack_sdk_session
                    credentials = _pack_sdk_session(self._account)
                    await self._session_persist_callback(credentials)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise ClientTransientError(
                        "Сессия Playerok обновлена, но её не удалось безопасно сохранить."
                    ) from None
            self._auth_generation += 1
            logging.getLogger(__name__).info("Playerok session refreshed")
            return True

    async def _api_call(self, method, *args, retry_on_rate_limit: bool = True, **kwargs):
        """Единый retry/rate-limit слой; SDK retries отключены в фабрике.

        Повторяются только чтения: сетевой сбой, 5xx и один раз 429 после
        Retry-After. 401 у чтения сначала пытается обновить access/refresh.
        Любая мутация выполняется ровно один раз — неопределённый результат
        нельзя повторять автоматически.
        """
        max_attempts = self._read_retry_attempts if retry_on_rate_limit else 1
        attempt = 0
        rate_limit_retry_used = False
        auth_refreshed = False
        observed_auth_generation = self._auth_generation

        async def invoke():
            nonlocal attempt, max_attempts, rate_limit_retry_used, auth_refreshed
            while attempt < max_attempts:
                attempt += 1
                await self._reserve_api_slot()
                try:
                    result = await method(*args, **kwargs)
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001
                    if _is_unauthorized_error(error) and retry_on_rate_limit and not auth_refreshed:
                        if await self._refresh_session(observed_auth_generation):
                            auth_refreshed = True
                            max_attempts += 1  # отдельная попытка после обновления сессии
                            continue

                    translated = _translate(error)
                    if isinstance(translated, ClientRateLimited):
                        delay = await self._rate_limit(
                            error, retry_on_rate_limit and not rate_limit_retry_used and attempt < max_attempts
                        )
                        if retry_on_rate_limit and not rate_limit_retry_used and attempt < max_attempts:
                            rate_limit_retry_used = True
                            continue
                        raise ClientRateLimited(retry_after=delay) from None

                    if retry_on_rate_limit and attempt < max_attempts and _is_retryable_read_error(error):
                        await self._sleep(min(1.0 * (2 ** (attempt - 1)), 5.0))
                        continue
                    raise translated from None
                else:
                    async with self._api_lock:
                        if self._blocked_until <= self._monotonic():
                            self._rate_limit_streak = 0
                            if self._monotonic() - self._last_rate_limit_at >= 300.0:
                                self._min_request_interval = max(
                                    self._base_interval, self._min_request_interval * 0.9
                                )
                    return result
            raise ClientTransientError("Playerok не ответил после повторных безопасных чтений.")

        if retry_on_rate_limit:
            async with self._read_slots:
                return await invoke()

        # Эксклюзивная мутация: дождаться всех чтений и не допустить параллельных записей.
        async with self._write_lock:
            acquired = 0
            try:
                for _ in range(3):
                    await self._read_slots.acquire()
                    acquired += 1
                return await invoke()
            finally:
                for _ in range(acquired):
                    self._read_slots.release()

    async def _safe_history_read(self, method, *args, **kwargs):
        """Один дополнительный безопасный повтор только для истории/отзывов при сети/5xx."""
        try:
            return await self._api_call(method, *args, **kwargs)
        except ClientForbidden:
            raise
        except ClientTransientError:
            await self._sleep(0.8)
            return await self._api_call(method, *args, **kwargs)

    async def _own_item_id_by_slug(self, slug: str) -> str | None:
        """UUID своего товара по slug/префиксу из ссылки (все статусы, до 240 товаров)."""
        slug_cf = slug.casefold()
        prefix = slug_cf.split("-", 1)[0]
        cursor: str | None = None
        try:
            for _ in range(10):
                page = await self.list_my_items(None, cursor, 24)
                for it in page["items"]:
                    s = str(it.get("slug") or "").casefold()
                    if s == slug_cf or (prefix and s.startswith(prefix + "-")):
                        return str(it["id"])
                if not page["has_next"]:
                    break
                cursor = page["end_cursor"]
        except ClientTransientError:
            return None
        return None

    async def _get_raw_item(self, item_id: str) -> Any:
        """Читает карточку через основной SDK и резервный Account.get_item при HTTP 5xx."""
        kwargs = _lookup(item_id)
        try:
            raw = await self._api_call(self._account.items.get, **kwargs)
            if _item_dict(raw) is None:
                raise ClientItemNotFound("Товар не найден.")
            return raw
        except ClientItemNotFound:
            raise
        except Exception as error:  # noqa: BLE001 — основной фасад SDK может временно отвечать 5xx
            status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
            if status == 404 or type(error).__name__ == "NotFoundError":
                if "slug" in kwargs:      # свой товар в нестандартном статусе по ссылке может не открываться — ищем в своих
                    found = await self._own_item_id_by_slug(kwargs["slug"])
                    if found:
                        return await self._get_raw_item(found)
                raise ClientItemNotFound("Товар не найден.") from None
            translated = _translate(error)
            if isinstance(translated, (ClientAuthError, ClientRateLimited, ClientForbidden, ClientValidationError)):
                raise translated from None
            account_get_item = getattr(self._account, "get_item", None) if "item_id" in kwargs else None
            if callable(account_get_item):
                try:
                    candidate = await self._api_call(account_get_item, id=str(item_id))
                    if _item_dict(candidate) is not None:
                        return candidate
                except ClientItemNotFound:
                    raise
                except Exception as fallback_error:  # noqa: BLE001 — сохраняем безопасную основную ошибку
                    translated_fallback = _translate(fallback_error)
                    if isinstance(translated_fallback, (ClientAuthError, ClientRateLimited, ClientForbidden,
                                                        ClientValidationError)):
                        raise translated_fallback from None
            raise translated from None

    @staticmethod
    def _catalog_page_rows(page: Any, key: str) -> tuple[list[Any], bool, str | None, int | None]:
        rows = _value(page, key, None) or _value(page, "items", None) or []
        info = _value(page, "page_info", None)
        end_cursor = _value(page, "end_cursor", None) or _value(info, "end_cursor", None)
        has_next = _value(page, "has_next_page", None)
        if has_next is None:
            has_next = _value(info, "has_next_page", False)
        total = _value(page, "total_count", None)
        if total is None:
            total = _value(info, "total_count", None)
        return list(rows), bool(has_next), str(end_cursor) if end_cursor else None, int(total) if isinstance(total, (int, float)) else None

    @staticmethod
    def _catalog_enum(value: Any) -> str:
        name = getattr(value, "name", None)
        if name:
            return str(name).upper()
        raw = getattr(value, "value", value)
        return str(raw or "").upper()

    @staticmethod
    def _catalog_game_name_matches(name: Any, query: str) -> bool:
        """Локальная проверка названия на случай, когда games.search игнорирует name-filter."""
        def normalize(value: Any) -> str:
            return re.sub(r"\s+", " ", str(value or "").casefold().replace("ё", "е")).strip()

        title, needle = normalize(name), normalize(query)
        if not title or not needle:
            return False
        if needle in title:
            return True
        tokens = [token for token in needle.split(" ") if len(token) > 1]
        return bool(tokens) and all(token in title for token in tokens)

    async def search_catalog_games(self, query: str | None = None, cursor: str | None = None,
                                   first: int = 24) -> dict[str, Any]:
        """Каталог игр через PlayerokAPI 0.3.x games.search; legacy fallback оставлен."""
        games_api = getattr(self._account, "games", None)
        modern_method = getattr(games_api, "search", None)
        legacy_method = getattr(self._account, "get_games", None)
        modern = callable(modern_method)
        method = modern_method if modern else legacy_method
        if not callable(method):
            raise ClientTransientError("В установленном PlayerokAPI недоступен каталог игр.")
        try:
            search_name = (str(query).strip() or None) if query else None
            safe_count = max(1, min(int(first), 24))

            async def fetch(name: str | None, after: str | None):
                if modern:
                    return await self._api_call(method, name=name, first=safe_count, after=after)
                return await self._api_call(method, name=name, count=safe_count, after_cursor=after)

            filter_failed = False
            try:
                page = await fetch(search_name, cursor)
            except ClientItemNotFound:
                if not search_name or cursor is not None:
                    raise
                page = await fetch(None, None)
                filter_failed = True
            rows, has_next, end_cursor, total = self._catalog_page_rows(page, "games")

            # Проверяем, что сервер действительно применил фильтр name. Если он вернул
            # общую страницу каталога, сканируем первые страницы локально, а не показываем
            # пользователю случайные игры. Пустые и NotFound-ответы обрабатываются так же.
            if search_name and cursor is None:
                matched = [row for row in rows if self._catalog_game_name_matches(
                    _value(row, "name", ""), search_name
                )]
                filter_looks_broken = filter_failed or not rows or len(matched) != len(rows)
                # Небольшой конечный результат без локального совпадения может быть
                # серверной нечёткой выдачей (например, поиск по сокращению/синониму).
                complete_fuzzy_result = bool(rows) and not has_next and total is not None and total <= len(rows)
                if matched and not filter_looks_broken:
                    rows = matched
                elif complete_fuzzy_result and not filter_failed:
                    pass
                elif filter_looks_broken:
                    fallback_page = page if filter_failed else await fetch(None, None)
                    fallback_rows: list[Any] = []
                    seen_ids: set[str] = set()
                    seen_cursors: set[str] = set()
                    scan_page = fallback_page
                    # 20 страниц × 24 записи: ограниченный fallback без тяжёлого
                    # полного обхода большого каталога на каждый поисковый запрос.
                    for _ in range(20):
                        page_rows, scan_has_next, scan_cursor, _scan_total = self._catalog_page_rows(
                            scan_page, "games"
                        )
                        for row in page_rows:
                            game_id = _identifier(row)
                            if (game_id and game_id not in seen_ids
                                    and self._catalog_game_name_matches(_value(row, "name", ""), search_name)):
                                fallback_rows.append(row)
                                seen_ids.add(game_id)
                        if len(fallback_rows) >= safe_count or not scan_has_next or not scan_cursor:
                            break
                        if scan_cursor in seen_cursors:
                            break
                        seen_cursors.add(scan_cursor)
                        scan_page = await fetch(None, scan_cursor)
                    rows, total, has_next, end_cursor = fallback_rows[:safe_count], None, False, None

            games = []
            for raw in rows:
                game_id = _identifier(raw)
                name = str(_value(raw, "name", "") or "").strip()
                if not game_id or not name:
                    continue
                games.append({"id": game_id, "name": name[:160],
                              "slug": str(_value(raw, "slug", "") or "")[:160],
                              "type": self._catalog_enum(_value(raw, "type", "")),
                              "logo": str(_value(raw, "logo", "") or "")[:500]})
            return {"games": games, "has_next": has_next, "end_cursor": end_cursor, "total": total}
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def get_catalog_game(self, game_id: str) -> dict[str, Any]:
        """Полная карточка игры с категориями; только публичная схема Playerok."""
        games_api = getattr(self._account, "games", None)
        method = getattr(games_api, "get", None)
        modern = callable(method)
        if not modern:
            method = getattr(self._account, "get_game", None)
        if not callable(method):
            raise ClientTransientError("В установленном PlayerokAPI недоступна карточка игры.")
        try:
            raw = (await self._api_call(method, game_id=str(game_id)) if modern
                   else await self._api_call(method, id=str(game_id)))
            categories = []
            for cat in (_value(raw, "categories", None) or []):
                cid = _identifier(cat)
                name = str(_value(cat, "name", "") or "").strip()
                if not cid or not name:
                    continue
                categories.append({"id": cid, "name": name[:160], "slug": str(_value(cat, "slug", "") or "")[:160],
                                   "parent_id": str(_value(cat, "category_id", "") or "") or None})
            return {"id": _identifier(raw) or str(game_id),
                    "name": str(_value(raw, "name", "") or "")[:160],
                    "slug": str(_value(raw, "slug", "") or "")[:160],
                    "type": self._catalog_enum(_value(raw, "type", "")), "categories": categories}
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def get_catalog_category(self, category_id: str) -> dict[str, Any]:
        games_api = getattr(self._account, "games", None)
        method = getattr(games_api, "get_category", None)
        modern = callable(method)
        if not modern:
            method = getattr(self._account, "get_game_category", None)
        if not callable(method):
            raise ClientTransientError("В установленном PlayerokAPI недоступны категории.")
        try:
            try:
                raw = (await self._api_call(method, category_id=str(category_id)) if modern
                       else await self._api_call(method, id=str(category_id)))
            except ClientForbidden:
                legacy = getattr(self._account, "get_game_category", None)
                if not modern or not callable(legacy):
                    raise
                raw = await self._api_call(legacy, id=str(category_id))
            options = []
            for option in (_value(raw, "options", None) or []):
                item = {key: _value(option, key, None) for key in
                        ("id", "group", "label", "field", "value", "multiple")}
                limit = _value(option, "value_range_limit", None)
                if limit is not None:
                    item["value_range_limit"] = {
                        "min": _value(limit, "min", None),
                        "max": _value(limit, "max", None),
                    }
                item["type"] = self._catalog_enum(_value(option, "type", ""))
                if item.get("id") and item.get("field"):
                    options.append(item)
            items_counter = _value(raw, "items_counter", None)
            if not isinstance(items_counter, (int, float)):
                items_counter = None
            return {"id": _identifier(raw) or str(category_id),
                    "name": str(_value(raw, "name", "") or "")[:160],
                    "slug": str(_value(raw, "slug", "") or "")[:160],
                    "game_id": str(_value(raw, "game_id", "") or "").strip() or None,
                    "parent_id": str(_value(raw, "category_id", "") or "").strip() or None,
                    "items_counter": int(items_counter) if items_counter is not None else None,
                    "options": options,
                    "instruction_for_seller": str(_value(raw, "instruction_for_seller", "") or "")[:2000]}
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    @staticmethod
    def _obtaining_type_dict(item: Any, category_id: str | None = None) -> dict[str, str] | None:
        category = (_value(item, "category") or _value(item, "game_category")
                    or _value(item, "gameCategory"))
        actual_category_id = _identifier(category)
        if category_id and actual_category_id and actual_category_id != str(category_id):
            return None
        obtaining = _value(item, "obtaining_type") or _value(item, "obtainingType")
        type_id = _identifier(obtaining)
        name = str(_value(obtaining, "name", "") or "").strip()
        if not type_id or not name:
            return None
        return {"id": type_id, "name": name[:160],
                "description": str(_value(obtaining, "description", "") or "")[:1000]}

    async def _obtaining_types_via_persisted_query(self, category_id: str) -> list[dict[str, Any]]:
        """Read the obtaining catalog using the same persisted GET as Playerok /sell."""
        http = getattr(self._account, "http", None)
        request = getattr(http, "request", None)
        if not callable(request):
            return []

        headers = {
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Referer": "https://playerok.com/sell",
            "Apollo-Require-Preflight": "true",
            "x-gql-op": "gameCategoryObtainingTypes",
            "x-gql-path": "/sell",
            "x-timezone-offset": "-360",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        extensions = {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": _OBTAINING_TYPES_PERSISTED_HASH,
            }
        }
        result: dict[str, dict[str, str]] = {}
        cursor: str | None = None

        # The seller UI requests 16 rows per page. Keep the same page size and
        # impose a finite cap in case Playerok returns a very large catalog.
        for _ in range(3):
            pagination: dict[str, Any] = {"first": 16}
            if cursor:
                pagination["after"] = cursor
            variables = {
                "pagination": pagination,
                "filter": {"gameCategoryId": str(category_id)},
            }
            response = await self._api_call(
                request,
                "GET",
                _GRAPHQL_URL,
                params={
                    "operationName": "gameCategoryObtainingTypes",
                    "variables": json.dumps(variables, ensure_ascii=False, separators=(",", ":")),
                    "extensions": json.dumps(extensions, separators=(",", ":")),
                },
                headers=headers,
            )

            # httpx.AsyncClient.request() returns Response, not decoded JSON.
            # Check HTTP status explicitly: request() does not raise on 403/500.
            if not isinstance(response, dict):
                raise_for_status = getattr(response, "raise_for_status", None)
                if callable(raise_for_status):
                    try:
                        raise_for_status()
                    except Exception as error:  # noqa: BLE001
                        raise _translate(error) from None
                json_method = getattr(response, "json", None)
                if not callable(json_method):
                    logger.warning(
                        "Playerok obtaining persisted query invalid_response response_type=%s",
                        type(response).__name__,
                    )
                    return []
                try:
                    payload = json_method()
                except Exception as error:  # noqa: BLE001
                    logger.warning(
                        "Playerok obtaining persisted query invalid_json response_type=%s error=%s",
                        type(response).__name__, type(error).__name__,
                    )
                    return []
            else:
                payload = response

            if not isinstance(payload, dict):
                return []
            if payload.get("errors"):
                error_codes = [
                    str((row.get("extensions") or {}).get("code") or "UNKNOWN")
                    for row in payload["errors"] if isinstance(row, dict)
                ][:5]
                logger.warning(
                    "Playerok obtaining persisted query graphql_errors codes=%s",
                    ",".join(error_codes) or "UNKNOWN",
                )
                return []
            data = payload.get("data")
            connection = data.get("gameCategoryObtainingTypes") if isinstance(data, dict) else None
            if not isinstance(connection, dict):
                return []

            for edge in connection.get("edges") or []:
                node = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(node, dict):
                    continue
                type_id = str(node.get("id") or "").strip()
                name = str(node.get("name") or "").strip()
                if type_id and name:
                    result.setdefault(type_id, {
                        "id": type_id,
                        "name": name[:160],
                        "description": str(node.get("description") or "")[:1000],
                    })

            page_info = connection.get("pageInfo") or {}
            next_cursor = str(page_info.get("endCursor") or "").strip()
            if not page_info.get("hasNextPage") or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor

        return list(result.values())[:48]

    async def _obtaining_types_from_my_items(self, category_id: str) -> list[dict[str, Any]]:
        """Recover methods from seller cards, including a bounded seller-wide fallback."""
        list_items = getattr(self._account, "get_my_items", None)
        search = None
        owner_id = None
        try:
            if callable(list_items):
                page = await self._api_call(list_items, category_id=str(category_id), count=24)
            else:
                items_api = getattr(self._account, "items", None)
                search = getattr(items_api, "search", None)
                get_me = getattr(self._account, "get_me", None)
                if not callable(search) or not callable(get_me):
                    return []
                me = await self._api_call(get_me)
                owner_id = _identifier(me)
                if not owner_id:
                    return []
                page = await self._api_call(
                    search, category_id=str(category_id), user_id=owner_id, first=24
                )
        except ClientForbidden:
            raise ClientForbidden(
                "Playerok запретил поиск собственных карточек для резервного каталога.",
                source="own_items_search",
            ) from None

        samples, _has_next, _cursor, _total = self._catalog_page_rows(page, "items")
        logger = logging.getLogger(__name__)
        logger.warning(
            "Playerok obtaining fallback own_items_search_result category_id=%s count=%s total=%s has_next=%s",
            str(category_id), len(samples), _total, _has_next,
        )

        # A category filter can be stricter than the category metadata exposed by
        # Playerok. If it returned no cards, make one bounded seller-only query and
        # locally retain only rows whose category ID exactly matches the request.
        if not samples and callable(search) and owner_id:
            try:
                broad_page = await self._api_call(search, user_id=owner_id, first=48)
                broad_rows, broad_has_next, _broad_cursor, broad_total = self._catalog_page_rows(
                    broad_page, "items"
                )
                matched = [
                    item for item in broad_rows
                    if _identifier(_value(item, "category", None)
                                   or _value(item, "game_category", None)
                                   or _value(item, "gameCategory", None)) == str(category_id)
                ]
                logger.warning(
                    "Playerok obtaining fallback own_items_unfiltered_search_result category_id=%s count=%s category_matches=%s total=%s has_next=%s",
                    str(category_id), len(broad_rows), len(matched), broad_total, broad_has_next,
                )
                samples = matched[:48]
            except ClientForbidden:
                logger.warning(
                    "Playerok obtaining fallback own_items_unfiltered_search_forbidden category_id=%s",
                    str(category_id),
                )

        result: dict[str, dict[str, str]] = {}
        item_ids: list[str] = []
        for sample in samples[:24]:
            row = self._obtaining_type_dict(sample, category_id)
            if row is not None:
                result.setdefault(row["id"], row)
                continue
            item_id = _identifier(sample)
            if item_id and item_id not in item_ids:
                item_ids.append(item_id)
        item_get = getattr(self._account, "get_item", None)
        items_api = getattr(self._account, "items", None)
        if not callable(item_get):
            item_get = getattr(items_api, "get", None)
            item_get_uses_item_id = True
        else:
            item_get_uses_item_id = False
        if not item_ids or not callable(item_get):
            return list(result.values())[:48]

        semaphore = asyncio.Semaphore(3)

        async def read_type(item_id: str) -> dict[str, str] | None:
            async with semaphore:
                try:
                    if item_get_uses_item_id:
                        item = await self._api_call(item_get, item_id=item_id)
                    else:
                        item = await self._api_call(item_get, id=item_id)
                except ClientForbidden:
                    raise ClientForbidden(
                        "Playerok запретил чтение деталей собственной карточки для каталога способов.",
                        source="own_item_details",
                    ) from None
            return self._obtaining_type_dict(item, category_id)

        rows = await asyncio.gather(*(read_type(item_id) for item_id in item_ids), return_exceptions=True)
        logger.warning(
            "Playerok obtaining fallback own_item_details_result category_id=%s requested=%s extracted=%s errors=%s",
            str(category_id), len(item_ids), sum(isinstance(row, dict) for row in rows),
            sum(isinstance(row, BaseException) for row in rows),
        )
        for row in rows:
            if isinstance(row, asyncio.CancelledError):
                raise row
            if isinstance(row, ClientForbidden):
                raise row
            if isinstance(row, BaseException):
                continue
            if isinstance(row, dict):
                result.setdefault(row["id"], row)
        return list(result.values())[:48]

    async def _obtaining_types_from_public_items(self, category_id: str) -> list[dict[str, Any]]:
        """Recover methods from public REST/GraphQL category listings."""
        items_api = getattr(self._account, "items", None)
        search = getattr(items_api, "search", None)
        top = getattr(items_api, "top", None)
        official = getattr(items_api, "official", None)
        get = getattr(items_api, "get", None)
        if not callable(get) or not any(callable(method) for method in (search, top, official)):
            return []

        logger = logging.getLogger(__name__)
        samples_by_id: dict[str, Any] = {}

        # The SDK exposes public REST catalogue endpoints in addition to the
        # GraphQL search. Some categories are absent from one feed but present
        # in another, so query each supported feed independently.
        for source, method in (("top", top), ("official", official)):
            if not callable(method):
                continue
            try:
                page = await self._api_call(method, category_id=str(category_id), page_size=24)
            except ClientForbidden:
                logger.warning(
                    "Playerok obtaining fallback public_items_%s_forbidden category_id=%s",
                    source, str(category_id),
                )
                continue
            rows, has_next, _cursor, _total = self._catalog_page_rows(page, "items")
            # PlayerokAPI 0.3.0's REST Page wrapper does not populate total_count.
            logger.warning(
                "Playerok obtaining fallback public_items_%s_result category_id=%s count=%s total=unknown has_next=%s",
                source, str(category_id), len(rows), has_next,
            )
            for item in rows[:24]:
                item_id = _identifier(item)
                if item_id:
                    samples_by_id.setdefault(item_id, item)

        if callable(search):
            try:
                page = await self._api_call(search, category_id=str(category_id), first=24)
            except ClientForbidden:
                logger.warning(
                    "Playerok obtaining fallback public_items_search_forbidden category_id=%s",
                    str(category_id),
                )
            else:
                rows, has_next, _cursor, total = self._catalog_page_rows(page, "items")
                logger.warning(
                    "Playerok obtaining fallback public_items_search_result category_id=%s count=%s total=%s has_next=%s",
                    str(category_id), len(rows), total, has_next,
                )
                for item in rows[:24]:
                    item_id = _identifier(item)
                    if item_id:
                        samples_by_id.setdefault(item_id, item)

        # If the category-filtered feeds are all empty, inspect the category's
        # owning game and query a bounded game-wide page. This distinguishes a
        # genuinely empty category from a broken/overly strict category filter.
        if not samples_by_id:
            games_api = getattr(self._account, "games", None)
            get_category = getattr(games_api, "get_category", None)
            game_id = None
            items_counter = None
            if callable(get_category):
                try:
                    category = await self._api_call(get_category, category_id=str(category_id))
                    game_id = str(_value(category, "game_id", "") or "").strip() or None
                    raw_counter = _value(category, "items_counter", None)
                    if isinstance(raw_counter, (int, float)):
                        items_counter = int(raw_counter)
                    logger.warning(
                        "Playerok obtaining fallback category_metadata_result category_id=%s game_id_available=%s items_counter=%s",
                        str(category_id), bool(game_id), items_counter,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001 — диагностика не должна скрыть основной fallback
                    logger.warning(
                        "Playerok obtaining fallback category_metadata_error category_id=%s error=%s",
                        str(category_id), type(error).__name__,
                    )

            if game_id and callable(search):
                after = None
                scanned = 0
                matched_total = 0
                # At most three pages (72 cards); no unbounded catalogue scan.
                for _ in range(3):
                    try:
                        page = await self._api_call(search, game_id=game_id, first=24, after=after)
                    except asyncio.CancelledError:
                        raise
                    except ClientForbidden:
                        logger.warning(
                            "Playerok obtaining fallback public_items_game_search_forbidden category_id=%s",
                            str(category_id),
                        )
                        break
                    rows, has_next, cursor, total = self._catalog_page_rows(page, "items")
                    scanned += len(rows)
                    matched = [
                        item for item in rows
                        if _identifier(_value(item, "category", None)
                                       or _value(item, "game_category", None)
                                       or _value(item, "gameCategory", None)) == str(category_id)
                    ]
                    matched_total += len(matched)
                    for item in matched:
                        item_id = _identifier(item)
                        if item_id:
                            samples_by_id.setdefault(item_id, item)
                    logger.warning(
                        "Playerok obtaining fallback public_items_game_search_result category_id=%s scanned=%s category_matches=%s total=%s has_next=%s",
                        str(category_id), scanned, matched_total, total, has_next,
                    )
                    if len(samples_by_id) >= 48 or not has_next or not cursor:
                        break
                    after = cursor

        item_ids = list(samples_by_id)[:48]
        semaphore = asyncio.Semaphore(3)

        async def read_type(item_id: str) -> dict[str, str] | None:
            async with semaphore:
                try:
                    item = await self._api_call(get, item_id=item_id)
                except ClientForbidden:
                    raise ClientForbidden(
                        "Playerok запретил чтение публичной карточки товара.",
                        source="public_item_details",
                    ) from None
            return self._obtaining_type_dict(item, category_id)

        rows = await asyncio.gather(*(read_type(item_id) for item_id in item_ids), return_exceptions=True)
        logger.warning(
            "Playerok obtaining fallback public_item_details_result category_id=%s requested=%s extracted=%s errors=%s",
            str(category_id), len(item_ids), sum(isinstance(row, dict) for row in rows),
            sum(isinstance(row, BaseException) for row in rows),
        )
        result: dict[str, dict[str, str]] = {}
        for row in rows:
            if isinstance(row, asyncio.CancelledError):
                raise row
            if isinstance(row, ClientForbidden):
                raise row
            if isinstance(row, BaseException):
                continue
            if isinstance(row, dict):
                result.setdefault(row["id"], row)
        return list(result.values())[:48]

    async def get_catalog_obtaining_types(self, category_id: str) -> list[dict[str, Any]]:
        games_api = getattr(self._account, "games", None)
        method = getattr(games_api, "obtaining_types", None)
        modern = callable(method)
        if not modern:
            method = getattr(self._account, "get_game_category_obtaining_types", None)
        if not callable(method):
            raise ClientTransientError("В установленном PlayerokAPI недоступны способы получения.")
        try:
            if modern:
                try:
                    raw_result = await self._api_call(method, str(category_id))
                except ClientForbidden:
                    # The website uses a persisted GET for this operation, while SDK 0.3.0
                    # sends an unpersisted POST. Try the observed web request before item fallbacks.
                    fallback_errors: list[ClientForbidden] = []
                    try:
                        web_rows = await self._obtaining_types_via_persisted_query(str(category_id))
                    except ClientForbidden as web_error:
                        fallback_errors.append(web_error)
                    except (ClientTransientError, ClientValidationError) as web_error:
                        logging.getLogger(__name__).warning(
                            "Playerok obtaining persisted query unavailable error=%s",
                            type(web_error).__name__,
                        )
                    else:
                        if web_rows:
                            logging.getLogger(__name__).info(
                                "Playerok obtaining types recovered from persisted_query count=%s",
                                len(web_rows),
                            )
                            return web_rows
                    # Still no catalog: recover real IDs only from seller/public listing records.
                    for loader in (self._obtaining_types_from_my_items,
                                   self._obtaining_types_from_public_items):
                        try:
                            rows = await loader(str(category_id))
                        except ClientForbidden as fallback_error:
                            fallback_errors.append(fallback_error)
                            continue
                        if rows:
                            logging.getLogger(__name__).info(
                                "Playerok obtaining types recovered from fallback=%s count=%s",
                                "own_items" if loader == self._obtaining_types_from_my_items else "public_items",
                                len(rows),
                            )
                            return rows
                    source = (fallback_errors[-1].source if fallback_errors else
                              "obtaining_types_fallback_empty")
                    raise ClientForbidden(
                        "Playerok запретил прямой список способов получения; способы не удалось "
                        "восстановить по собственным или публичным карточкам категории.",
                        source=source,
                    ) from None
                rows = list(raw_result or []) if isinstance(raw_result, (list, tuple)) else (
                    _value(raw_result, "items", None) or _value(raw_result, "obtaining_types", None) or []
                )
                if not rows:
                    # Some SDK/API combinations return a successful empty POST even
                    # though the seller UI's persisted GET has the current catalogue.
                    try:
                        web_rows = await self._obtaining_types_via_persisted_query(str(category_id))
                    except (ClientForbidden, ClientTransientError, ClientValidationError) as web_error:
                        logging.getLogger(__name__).warning(
                            "Playerok obtaining persisted query unavailable error=%s",
                            type(web_error).__name__,
                        )
                    else:
                        if web_rows:
                            rows = web_rows

                    if not rows:
                        for loader in (self._obtaining_types_from_my_items,
                                       self._obtaining_types_from_public_items):
                            try:
                                recovered = await loader(str(category_id))
                            except ClientForbidden as fallback_error:
                                logging.getLogger(__name__).warning(
                                    "Playerok obtaining empty-result fallback forbidden source=%s",
                                    fallback_error.source or "unknown",
                                )
                                continue
                            if recovered:
                                rows = recovered
                                break
            else:
                page = await self._api_call(method, game_category_id=str(category_id), count=24)
                rows, has_next, cursor, _total = self._catalog_page_rows(page, "obtaining_types")
                if has_next and cursor:
                    page2 = await self._api_call(method, game_category_id=str(category_id), count=24, after_cursor=cursor)
                    rows2, _next2, _cursor2, _total2 = self._catalog_page_rows(page2, "obtaining_types")
                    rows.extend(rows2)
            result: dict[str, dict[str, str]] = {}
            for raw in rows:
                item_id = _identifier(raw)
                name = str(_value(raw, "name", "") or "").strip()
                if item_id and name:
                    result.setdefault(item_id, {
                        "id": item_id,
                        "name": name[:160],
                        "description": str(_value(raw, "description", "") or "")[:1000],
                    })
            return list(result.values())[:48]
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def get_catalog_data_fields(self, category_id: str, obtaining_type_id: str) -> list[dict[str, Any]]:
        games_api = getattr(self._account, "games", None)
        method = getattr(games_api, "data_fields", None)
        modern = callable(method)
        if not modern:
            method = getattr(self._account, "get_game_category_data_fields", None)
        if not callable(method):
            raise ClientTransientError("В установленном PlayerokAPI недоступны поля товара.")
        try:
            if modern:
                try:
                    raw_result = await self._api_call(method, str(category_id), obtaining_type_id=str(obtaining_type_id))
                except ClientForbidden:
                    legacy = getattr(self._account, "get_game_category_data_fields", None)
                    if not callable(legacy):
                        raise
                    method = legacy
                    modern = False
                    page = await self._api_call(method, game_category_id=str(category_id),
                                                obtaining_type_id=str(obtaining_type_id), count=24)
                    rows, has_next, cursor, _total = self._catalog_page_rows(page, "data_fields")
                    if has_next and cursor:
                        page2 = await self._api_call(method, game_category_id=str(category_id),
                                                     obtaining_type_id=str(obtaining_type_id), count=24, after_cursor=cursor)
                        rows2, _next, _cursor, _total2 = self._catalog_page_rows(page2, "data_fields")
                        rows.extend(rows2)
                else:
                    rows = list(raw_result or []) if isinstance(raw_result, (list, tuple)) else (
                        _value(raw_result, "items", None) or _value(raw_result, "data_fields", None) or []
                    )
            else:
                page = await self._api_call(method, game_category_id=str(category_id),
                                            obtaining_type_id=str(obtaining_type_id), count=24)
                rows, has_next, cursor, _total = self._catalog_page_rows(page, "data_fields")
                if has_next and cursor:
                    page2 = await self._api_call(method, game_category_id=str(category_id),
                                                 obtaining_type_id=str(obtaining_type_id), count=24, after_cursor=cursor)
                    rows2, _next, _cursor, _total2 = self._catalog_page_rows(page2, "data_fields")
                    rows.extend(rows2)
            result = []
            for raw in rows:
                field_type = self._catalog_enum(_value(raw, "type", ""))
                if field_type not in {"ITEM_DATA", "0"}:
                    continue  # OBTAINING_DATA заполняет покупатель; продавец не передаёт их в create_item.
                field_id = _identifier(raw)
                label = str(_value(raw, "label", "") or "").strip()
                if not field_id or not label:
                    continue
                result.append({"id": field_id, "label": label[:160], "type": "ITEM_DATA",
                               "input_type": self._catalog_enum(_value(raw, "input_type", "INPUT")) or "INPUT",
                               "copyable": bool(_value(raw, "copyable", False)),
                               "hidden": bool(_value(raw, "hidden", False)),
                               "required": bool(_value(raw, "required", False))})
            return result[:48]
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def whoami(self) -> str:
        try:
            me = await self._api_call(self._account.get_me)
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        account_id = getattr(me, "id", None)
        if not account_id:
            raise ClientTransientError("Playerok не вернул ID аккаунта.")
        return str(account_id)

    async def _my_id(self) -> str:
        if getattr(self, "_me_id", None):
            return self._me_id
        self._me_id = str(getattr(await self._api_call(self._account.get_me), "id", "") or "")
        return self._me_id

    async def list_my_items(self, status: str | None, cursor: str | None, first: int = 20) -> dict:
        """Свои карточки со счётчиками из полей Item, выбранных на уровне списка."""
        try:
            my_id = await self._my_id()
            if not my_id:
                raise ClientTransientError("Не определён ID аккаунта.")
            safe_first = max(1, min(int(first), 24))
            items_api = getattr(self._account, "items", None)
            graphql = getattr(self._account, "graphql", None) or getattr(items_api, "_graphql", None)
            execute = getattr(graphql, "execute", None)
            if callable(execute):
                filters = {"userId": my_id}
                if status is not None:
                    filters["status"] = getattr(status, "value", status)
                try:
                    response = await self._api_call(
                        execute,
                        _MY_ITEMS_WITH_METRICS_QUERY,
                        {"filter": filters, "pagination": {"first": safe_first, "after": cursor}},
                        operation_name="MyItemsWithMetrics",
                    )
                except ClientTransientError:
                    # Ошибка дополнительной GraphQL-проекции не должна останавливать
                    # синхронизацию всего каталога. Возвращаемся к штатному SDK-запросу;
                    # счётчики в этом режиме могут быть недоступны, но карточки синхронизируются.
                    search = getattr(items_api, "search", None)
                    if not callable(search):
                        raise
                    logging.getLogger(__name__).warning(
                        "Playerok GraphQL items metrics failed; falling back to items.search"
                    )
                    page = await self._api_call(
                        search, user_id=my_id, status=status, first=safe_first, after=cursor
                    )
                    raw_items = getattr(page, "items", None) or []
                    has_next = bool(getattr(page, "has_next_page", False))
                    end_cursor = getattr(page, "end_cursor", None)
                    total = getattr(page, "total_count", None)
                    logging.getLogger(__name__).info(
                        "Playerok items SDK fallback result: items=%s has_next=%s total=%s",
                        len(raw_items), has_next, total,
                    )
                    response = None
                connection = response.get("items") if isinstance(response, dict) else None
                if isinstance(connection, dict):
                    raw_items = [edge.get("node") for edge in connection.get("edges", [])
                                 if isinstance(edge, dict) and isinstance(edge.get("node"), dict)]
                    page_info = connection.get("pageInfo") or {}
                    has_next = bool(page_info.get("hasNextPage"))
                    end_cursor = page_info.get("endCursor")
                    total = connection.get("totalCount")
                elif response is not None:
                    # Compatibility with older SDK adapters/test doubles exposing only items.search.
                    page = await self._api_call(
                        items_api.search, user_id=my_id, status=status, first=safe_first, after=cursor
                    )
                    raw_items = getattr(page, "items", None) or []
                    has_next = bool(getattr(page, "has_next_page", False))
                    end_cursor = getattr(page, "end_cursor", None)
                    total = getattr(page, "total_count", None)
            else:
                page = await self._api_call(
                    items_api.search, user_id=my_id, status=status, first=safe_first, after=cursor
                )
                raw_items = getattr(page, "items", None) or []
                has_next = bool(getattr(page, "has_next_page", False))
                end_cursor = getattr(page, "end_cursor", None)
                total = getattr(page, "total_count", None)
        except ClientError:
            raise
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None

        items = []
        for raw in raw_items:
            d = _item_dict(raw)
            if d and d["id"] and ((d["owner_id"] and d["owner_id"] == my_id) or (not d["owner_id"] and d["is_mine"])):
                self._owned_item_ids.add(d["id"])
                items.append({k: d[k] for k in (
                    "id", "name", "slug", "price", "raw_price", "prev_price", "status",
                    "created_at", "approval_date", "description", "views_counter", "deals_counter"
                )})
        return {"items": items, "has_next": has_next,
                "end_cursor": str(end_cursor) if end_cursor else None,
                "total": int(total) if isinstance(total, (int, float)) else None}

    async def get_item(self, item_id: str) -> dict:
        try:
            raw = await self._get_raw_item(item_id)
            d = _item_dict(raw)
            me_id = await self._my_id()
            if not me_id:
                raise ClientTransientError("Не удалось определить подключённый аккаунт Playerok.")
            owner_id = str(getattr(getattr(raw, "user", None), "id", "") or "")
            is_mine = getattr(raw, "is_mine", None) is True
            if not ((owner_id and owner_id == me_id) or (not owner_id and is_mine)):
                raise ClientTransientError("Товар не принадлежит подключённому аккаунту.")
        except ClientTransientError:
            raise
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        if d is None:
            raise ClientTransientError("Товар не найден.")
        return {k: d[k] for k in ("id", "name", "price", "raw_price", "prev_price", "status", "created_at", "approval_date", "description")}

    async def get_public_item_summary(self, item_id: str) -> dict[str, Any]:
        """Минимальные публичные поля товара конкурента; приватные данные и поля выдачи не читаются."""
        try:
            raw = await self._api_call(self._account.items.get, **_lookup(item_id))
            data = _item_dict(raw)
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        if data is None or not data.get("id"):
            raise ClientItemNotFound("Товар не найден.")
        return {key: data.get(key) for key in ("id", "name", "price", "status", "created_at", "approval_date", "views_counter", "deals_counter")}

    async def _graphql(self, query: str, item_id: str, operation_name: str) -> dict[str, Any]:
        graphql = getattr(self._account, "graphql", None) or getattr(self._account.items, "_graphql", None)
        execute = getattr(graphql, "execute", None)
        if not callable(execute):
            raise ClientTransientError("GraphQL Playerok недоступен для чтения карточки.")
        try:
            response = await self._api_call(execute, query, {"id": str(item_id)}, operation_name=operation_name, auth=True)
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        data = response.get("item") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            raise ClientTransientError("Playerok не вернул данные карточки.")
        return data

    async def get_item_approval_date(self, item_id: str) -> str | None:
        """Точная дата approvalDate; ID из собственного list_my_items уже проверен на владельца."""
        item_id = str(item_id)
        if item_id not in self._owned_item_ids:
            await self.get_item(item_id)
        data = await self._graphql(_RECREATE_EXTRAS_QUERY, item_id, "RecreateItemExtras")
        return _utc_iso(data.get("approvalDate") or data.get("approval_date"))

    async def get_item_structure(self, item_id: str) -> dict[str, Any]:
        """Читает только публичную структуру карточки; при сбое items.get использует GraphQL fallback.

        В Excel/мастере нужна только категория, способ получения и публичные опции. Поля выдачи,
        название, описание, фото и данные продавца сюда не запрашиваются.
        """
        try:
            raw: Any = await self._get_raw_item(str(item_id))
            primary_error: ClientError | None = None
        except ClientItemNotFound:
            raise
        except ClientError as error:
            raw = None
            primary_error = error

        real_id = (_item_dict(raw) or {}).get("id") if raw is not None else None
        if not real_id and "item_id" in _lookup(str(item_id)):
            # При переданном ID можно попробовать GraphQL fallback; URL-slug без найденной карточки ID не даёт.
            real_id = str(item_id).strip()
        obtaining = _value(raw, "obtaining_type") or _value(raw, "obtainingType") if raw is not None else None
        obtaining_id = _identifier(obtaining)
        category = (_value(raw, "category") or _value(raw, "game_category")) if raw is not None else None
        category_id = _identifier(category) or str(_value(raw, "game_category_id", "") or "") if raw is not None else ""
        attributes = _value(raw, "attributes") if raw is not None else None

        # Один объединённый fallback вместо двух последовательных GraphQL-запросов.
        if primary_error is not None or not category_id or not obtaining_id or not isinstance(attributes, dict):
            if not real_id:   # slug без UUID: GraphQL-fallback невозможен
                raise primary_error or ClientTransientError("Playerok не вернул данные карточки.")
            try:
                data = await self._graphql(_STRUCTURE_FULL_QUERY, real_id, "ListingItemStructure")
            except ClientItemNotFound:
                raise
            except ClientError:
                if primary_error is not None:
                    raise primary_error
                # Категория и способ получения достаточны для минимального шаблона;
                # отсутствие опций не блокирует импорт — их можно заполнить вручную.
            else:
                category_data = data.get("category") or data.get("gameCategory")
                obtaining_data = data.get("obtainingType")
                category_id = category_id or _identifier(category_data) or str(data.get("gameCategoryId") or "")
                obtaining_id = obtaining_id or _identifier(obtaining_data)
                attributes = attributes or data.get("attributes")

        if not category_id or not obtaining_id:
            if primary_error is not None:
                raise primary_error
            raise ClientTransientError("Playerok не вернул категорию или способ получения карточки.")

        source = attributes.get("options") if isinstance(attributes, dict) else attributes
        options = []
        if isinstance(source, list):
            for option in source:
                if isinstance(option, dict) and str(option.get("type", "")).upper() in {"SELECTOR", "SWITCH"}:
                    options.append({key: option[key] for key in _STRUCTURE_OPTION_KEYS if key in option})
        return {"item_id": real_id or str(item_id), "category_id": category_id, "obtaining_id": obtaining_id,
                "attributes": {"options": options}}

    async def get_recreate_snapshot(self, item_id: str) -> dict[str, Any]:
        """Полный снимок для копирования; значения приватных полей возвращаются только в памяти."""
        try:
            raw = await self._get_raw_item(str(item_id))
            d = _item_dict(raw)
            me_id = await self._my_id()
            owner_id = str(getattr(getattr(raw, "user", None), "id", "") or "")
            is_mine = getattr(raw, "is_mine", None) is True
            if not me_id:
                raise ClientTransientError("Не удалось определить подключённый аккаунт Playerok.")
            if not ((owner_id and owner_id == me_id) or (not owner_id and is_mine)):
                raise ClientItemNotOwned("Товар не принадлежит подключённому аккаунту.")
        except ClientTransientError as error:
            # _api_call уже нормализует HTTP-ошибки; распознаём 404 по безопасному типу/коду.
            detail = str(error).casefold()
            if "status=404" in detail or "notfound" in detail or "not_found" in detail:
                raise ClientItemNotFound("Товар не найден.") from None
            raise
        except (ClientItemNotFound, ClientItemNotOwned):
            raise
        except Exception as error:  # noqa: BLE001
            status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
            name = f"{type(error).__module__}.{type(error).__name__}".casefold()
            if status == 404 or any(token in name for token in ("notfound", "not_found", "itemnotfound")):
                raise ClientItemNotFound("Товар не найден.") from None
            raise _translate(error) from None

        real_id = d["id"] or str(item_id)
        details = await self._graphql(_RECREATE_SNAPSHOT_DETAILS_QUERY, real_id, "RecreateItemSnapshotDetails")
        # PlayerokAPI 0.3.x нормализует отсутствующий `attributes` в `{}`.
        # Отличаем реально прочитанный пустой объект (у категории нет опций)
        # от отсутствующего в ответе поля — иначе валидные карточки нельзя копировать.
        raw_payload = raw if isinstance(raw, dict) else _value(raw, "raw", {})
        raw_payload = raw_payload if isinstance(raw_payload, dict) else {}
        raw_attributes_present = "attributes" in raw_payload
        raw_attributes = raw_payload.get("attributes") if raw_attributes_present else _value(raw, "attributes")
        details_attributes_present = "attributes" in details
        details_attributes = details.get("attributes")
        # У Playerok для категорий без характеристик поле может приходить как null,
        # а PlayerokAPI 0.3.x нормализует его в {}. Явный null — это прочитанное
        # отсутствие характеристик; полное отсутствие ключа таким подтверждением не является.
        if isinstance(details_attributes, dict) and details_attributes:
            attributes = details_attributes
            attributes_read = True
        elif isinstance(raw_attributes, dict) and raw_attributes:
            attributes = raw_attributes
            attributes_read = True
        elif isinstance(details_attributes, dict):
            attributes = details_attributes
            attributes_read = True
        elif details_attributes_present and details_attributes is None:
            attributes = {}
            attributes_read = True
        elif raw_attributes_present and isinstance(raw_attributes, dict):
            attributes = raw_attributes
            attributes_read = True
        elif raw_attributes_present and raw_attributes is None:
            attributes = {}
            attributes_read = True
        else:
            attributes = None
            attributes_read = False

        # В 0.3.x Item.data_fields уже содержит разобранные ItemDataField.
        # Используем его как резерв, если details query вернул пустой набор.
        details_fields_key = next((key for key in ("dataFields", "data_fields", "fields") if key in details), None)
        details_fields_present = details_fields_key is not None
        details_fields_value = details.get(details_fields_key) if details_fields_present else None
        details_field_rows = _field_rows(details_fields_value)
        raw_fields_key = next((key for key in ("dataFields", "data_fields", "fields") if key in raw_payload), None)
        raw_fields_present = raw_fields_key is not None
        raw_fields_value = raw_payload.get(raw_fields_key) if raw_fields_present else _value(raw, "data_fields")
        raw_field_rows = _field_rows(raw_fields_value)
        # Аналогично attributes, null означает явно пустой набор полей.
        # Пустой список из SDK-модели без соответствующего ключа в raw не считаем доказательством чтения.
        fields_read = (
            (details_fields_present and (details_fields_value is None or isinstance(details_fields_value, (list, tuple, dict))))
            or (raw_fields_present and (raw_fields_value is None or isinstance(raw_fields_value, (list, tuple, dict))))
            or bool(raw_field_rows)
        )
        source_field_rows = details_field_rows or raw_field_rows

        fields: list[dict[str, str]] = []
        masked_values = False
        for row in source_field_rows:
            field_id = str(_value(row, "id") or _value(row, "fieldId") or _value(row, "field_id") or "").strip()
            value = _value(row, "value")
            if _is_masked_field(value) or bool(_value(row, "hidden", False)):
                masked_values = True
                continue
            if field_id and value is not None and str(value).strip():
                fields.append({"fieldId": field_id, "value": str(value)})

        obtaining = _value(raw, "obtaining_type") or _value(raw, "obtainingType")
        obtaining_id = _identifier(obtaining)
        if not obtaining_id:
            obtaining_id = _identifier(details.get("obtainingType"))
        category = _value(raw, "category") or _value(raw, "game_category")
        category_id = _identifier(category) or str(_value(raw, "game_category_id", "") or "")
        attachments = _value(raw, "attachments") or []
        photo_urls = [str(_value(attachment, "url", "") or "") for attachment in attachments]
        photo_urls = [url for url in photo_urls if url][:10]
        mask = details.get("dataMask") or details.get("data_mask") or _value(raw, "data_mask")
        is_masked = bool(_value(mask, "masked", False)) or masked_values
        approval_date = _utc_iso(
            details.get("approvalDate") or details.get("approval_date")
            or _value(raw, "approval_date") or _value(raw, "approvalDate")
        )
        price = d.get("price")
        blockers: list[str] = []
        if not d.get("name", "").strip(): blockers.append("пустое название")
        if not d.get("description", "").strip(): blockers.append("пустое описание")
        try:
            price_decimal = Decimal(str(price))
            if not price_decimal.is_finite() or price_decimal <= 0:
                blockers.append("цена должна быть положительным числом")
        except (InvalidOperation, ValueError, TypeError):
            blockers.append("цена не прочитана")
        if not category_id: blockers.append("категория не прочитана")
        if not obtaining_id: blockers.append("способ передачи не прочитан")
        if not attributes_read: blockers.append("характеристики не прочитаны")
        if is_masked: blockers.append("значения полей замаскированы")
        if not fields_read: blockers.append("поля товара не прочитаны")
        if not photo_urls: blockers.append("у товара нет доступных фотографий")
        if not approval_date: blockers.append("нет даты approvalDate")
        return {
            "id": real_id, "name": d["name"], "description": d["description"],
            "price": price, "status": d["status"], "approval_date": approval_date,
            "category_id": category_id, "obtaining_id": obtaining_id,
            "attributes": dict(attributes) if isinstance(attributes, dict) else None,
            "fields": fields, "photo_urls": photo_urls, "masked": is_masked, "blockers": blockers,
        }

    async def create_recreated_item(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Создаёт точную копию карточки. Секретные dataFields не сохраняются вне памяти."""
        if snapshot.get("blockers"):
            raise ClientNotSent("Карточка не готова к безопасному копированию.")
        try:
            from PlayerokAPI.transport import Upload
        except ImportError as error:
            raise ClientNotSent("PlayerokAPI 0.3.0 не содержит документированный тип Upload.") from error

        async def download(client: httpx.AsyncClient, index: int, url: str, folder: Path) -> Path:
            response = await client.get(url)
            if response.status_code != 200 or not response.content or len(response.content) > 15 * 1024 * 1024:
                raise ClientNotSent(f"Не удалось безопасно скачать фото {index}.")
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            extension = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(content_type, ".jpg")
            path = folder / f"photo{index}{extension}"
            path.write_bytes(response.content)
            return path

        def upload(path: Path):
            try:
                return Upload.from_path(path)
            except Exception as error:
                raise ClientNotSent(
                    f"Не удалось подготовить фотографию ({type(error).__name__})."
                ) from None

        try:
            with tempfile.TemporaryDirectory(prefix="pa_recreate_") as temp_dir:
                folder = Path(temp_dir)
                try:   # всё до вызова items.create: при сбое карточка точно не создана
                    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as http:
                        paths = await asyncio.gather(
                            *(download(http, i, url, folder) for i, url in enumerate(snapshot["photo_urls"], 1))
                        )
                    uploads = [upload(path) for path in paths]
                    data_fields = {
                        str(row["fieldId"]): str(row["value"])
                        for row in snapshot["fields"]
                        if isinstance(row, dict) and row.get("fieldId") and row.get("value") is not None
                    }
                    item_fields = {"attributes": dict(snapshot["attributes"])}
                    decimal_price = Decimal(str(snapshot["price"]))
                    price_value = int(decimal_price) if decimal_price == decimal_price.to_integral_value() else float(decimal_price)
                except ClientError:
                    raise
                except Exception as error:   # noqa: BLE001
                    raise ClientNotSent(f"Не удалось подготовить карточку к копированию ({type(error).__name__}).") from None
                created = await self._api_call(
                    self._account.items.create,
                    game_category_id=snapshot["category_id"],
                    obtaining_type_id=snapshot["obtaining_id"],
                    name=snapshot["name"], description=snapshot["description"], price=price_value,
                    data_fields=data_fields, fields=item_fields, attachments=uploads,
                    retry_on_rate_limit=False,
                )
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001 — результат создания может быть неоднозначен
            raise _translate(error) from None
        result = _item_dict(created)
        if not result or not result.get("id"):
            raise ClientTransientError("Playerok не вернул ID новой карточки; проверьте черновики.")
        return {k: result[k] for k in ("id", "name", "price", "status")}

    async def edit_item(self, item_id: str, changes: dict[str, Any]) -> dict:
        """Изменяет только собственную карточку. Разрешены name, price и description."""
        allowed = {"name", "price", "description"}
        if not isinstance(changes, dict) or not changes or set(changes) - allowed:
            raise ClientTransientError("Недопустимые поля редактирования.")
        try:
            me_id = await self._my_id()
            if not me_id:
                raise ClientTransientError("Не удалось определить подключённый аккаунт Playerok.")
            raw = await self._api_call(self._account.items.get, item_id=item_id)
            owner_id = str(getattr(getattr(raw, "user", None), "id", "") or "")
            is_mine = getattr(raw, "is_mine", None) is True
            if not ((owner_id and owner_id == me_id) or (not owner_id and is_mine)):
                raise ClientTransientError("Товар не принадлежит подключённому аккаунту.")
            current = _item_dict(raw) or {}
            if "price" in changes and str(current.get("status") or "").upper() == "APPROVED":
                try:
                    old_price = Decimal(str(current.get("price")))
                    new_price = Decimal(str(changes["price"]))
                except (InvalidOperation, ValueError, TypeError):
                    raise ClientValidationError("Не удалось безопасно сравнить цену опубликованной карточки.") from None
                if new_price > old_price:
                    raise ClientValidationError(
                        "Повышение цены опубликованной карточки не выполняется ботом. Измените её вручную в Playerok."
                    )
            updated = await self._api_call(self._account.items.update, item_id, changes, retry_on_rate_limit=False)
        except ClientTransientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        result = _item_dict(updated)
        if result is None or result.get("id") != str(item_id):
            raise ClientTransientError("Playerok вернул неожиданный результат редактирования.")
        return {k: result[k] for k in ("id", "name", "price", "status")}

    async def free_priority_status(self, item_id: str, price) -> str | None:
        """Бесплатный обычный тариф (is_free и type=DEFAULT), как good37 pick_free_priority_status. Иначе None."""
        try:
            statuses = await self._api_call(self._account.items.priority_statuses, float(price), item_id=item_id)
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        for st in statuses or []:
            if getattr(st, "id", None) and getattr(st, "is_free", False) is True and _enum(getattr(st, "type", None)) == "DEFAULT":
                return str(st.id)
        return None

    async def publish_item(self, item_id: str, priority_status_id: str, *, keep_in_sale: bool = False) -> None:
        """Публикует черновик; keepInSale меняется отдельным документированным items.update."""
        try:
            # PlayerokAPI 0.3.0 документирует keepInSale в items.update, не как
            # параметр publish. Сначала фиксируем настройку идемпотентным update,
            # затем один раз запускаем публикацию — без повторов POST.
            if keep_in_sale:
                await self._api_call(
                    self._account.items.update, item_id, {"keepInSale": True}, retry_on_rate_limit=False
                )
            await self._api_call(
                self._account.items.publish, item_id,
                priority_statuses=[priority_status_id], retry_on_rate_limit=False,
            )
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None

    async def list_my_deals(self, cursor: str | None = None, first: int = 20) -> dict:
        """История исходящих сделок с updatedAt для корректного учёта возвратов."""
        try:
            deals_api = getattr(self._account, "deals", None)
            graphql = getattr(self._account, "graphql", None) or getattr(deals_api, "_graphql", None)
            execute = getattr(graphql, "execute", None)
            safe_first = max(1, min(int(first), 100))
            if callable(execute):
                response = await self._api_call(
                    execute,
                    _DEALS_WITH_UPDATED_AT_QUERY,
                    {"filter": {"direction": "OUT"},
                     "pagination": {"first": safe_first, "after": cursor}},
                    operation_name="DealsWithUpdatedAt", auth=True,
                )
                connection = response.get("deals") if isinstance(response, dict) else None
                if not isinstance(connection, dict):
                    raise ClientTransientError("Playerok вернул некорректную страницу сделок.")
                raw_deals = [edge.get("node") for edge in connection.get("edges", [])
                             if isinstance(edge, dict) and isinstance(edge.get("node"), dict)]
                page_info = connection.get("pageInfo") or {}
                has_next = bool(page_info.get("hasNextPage"))
                end_cursor = page_info.get("endCursor")
                total = connection.get("totalCount")
            else:
                page = await self._api_call(
                    deals_api.search, filter={"direction": "OUT"}, first=safe_first, after=cursor
                )
                raw_deals = getattr(page, "items", None)
                has_next = bool(getattr(page, "has_next_page", False))
                end_cursor = getattr(page, "end_cursor", None)
                total = getattr(page, "total_count", None)
        except Exception as error:  # noqa: BLE001
            translated = _translate(error)
            if isinstance(translated, ClientForbidden):
                # Forbidden deals.search is a supported limitation; recover via chats.
                return await self._deals_from_chats(cursor, first)
            raise translated from None

        if not isinstance(raw_deals, list):
            raise ClientTransientError("Playerok вернул некорректную страницу сделок.")
        candidates = []
        for raw in raw_deals:
            converted = _deal_dict(raw)
            if converted and converted.get("id") and converted.get("direction") == "OUT":
                candidates.append((converted, raw))
        items = await self._enrich_deal_page(candidates)
        return {"items": items, "has_next": has_next,
                "end_cursor": str(end_cursor) if end_cursor else None, "total": total}

    async def _enrich_deal_page(self, candidates: list[tuple[dict, Any]]) -> list[dict]:
        """Обогащает одну страницу сделок ограниченным параллелизмом read-запросов."""
        semaphore = asyncio.Semaphore(3)

        async def enrich(deal: dict, raw: Any) -> dict:
            async with semaphore:
                return await self._enrich_deal_details(deal, raw)

        return await asyncio.gather(*(enrich(deal, raw) for deal, raw in candidates))

    async def _enrich_deal_details(self, deal: dict, raw: Any = None) -> dict:
        """Добирает отсутствующие цену/название/дату события через deals.get, не угадывая поля."""
        needs_details = (
            deal.get("item_price") is None or not deal.get("item_name") or not deal.get("item_id")
            or (deal.get("status") == "CONFIRMED" and not deal.get("completed_at"))
            or (deal.get("status") == "ROLLED_BACK" and not deal.get("refund_at"))
        )
        if not needs_details:
            return deal
        full = None
        try:
            full = await self.get_deal(deal["id"])
        except (ClientAuthError, ClientRateLimited):
            raise
        except (ClientForbidden, ClientTransientError):
            # Дополнительная карточка закрыта: оставляем недостающие данные неизвестными.
            pass
        if full:
            for field in ("completed_at", "created_at", "refund_at", "item_name", "item_id", "item_price"):
                value = full.get(field)
                if value not in (None, ""):
                    deal[field] = value
            deal["chat_id"] = deal.get("chat_id") or full.get("chat_id") or ""
        if raw is not None:
            raw_updated = _utc_iso(_value(raw, "updated_at") or _value(raw, "updatedAt"))
            if deal.get("status") == "CONFIRMED" and not deal.get("completed_at"):
                deal["completed_at"] = raw_updated
            elif deal.get("status") == "ROLLED_BACK" and not deal.get("refund_at"):
                deal["refund_at"] = raw_updated
        return deal

    async def _deals_from_chats(self, cursor: str | None, first: int) -> dict:
        """Запасной источник продаж: chats.search -> chat.deals. Добираем полную сделку,
        если в краткой модели отсутствует дата, цена, товар или точная дата возврата."""
        chats = await self.list_chats_raw(cursor, first)
        candidates: list[tuple[dict, Any]] = []
        for chat in chats["raw"]:
            for raw in list(getattr(chat, "deals", None) or []):
                deal = _deal_dict(raw)
                if not deal or not deal.get("id") or deal.get("direction") != "OUT":
                    continue
                deal["chat_id"] = deal.get("chat_id") or str(getattr(chat, "id", "") or "")
                candidates.append((deal, raw))
        items = await self._enrich_deal_page(candidates)
        return {"items": items, "has_next": chats["has_next"], "end_cursor": chats["end_cursor"], "total": None}

    async def list_chats_raw(self, cursor: str | None, first: int) -> dict:
        try:
            page = await self._api_call(self._account.chats.search, first=first, after=cursor)
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        raw = getattr(page, "items", None)
        if not isinstance(raw, list):
            raise ClientTransientError("Playerok вернул некорректную страницу чатов.")
        end = getattr(page, "end_cursor", None)
        return {"raw": raw, "has_next": bool(getattr(page, "has_next_page", False)), "end_cursor": end and str(end)}

    async def get_deal(self, deal_id: str) -> dict:
        """Свежие данные сделки; дополнительная проекция выбирает updatedAt."""
        try:
            deals_api = getattr(self._account, "deals", None)
            graphql = getattr(self._account, "graphql", None) or getattr(deals_api, "_graphql", None)
            execute = getattr(graphql, "execute", None)
            if callable(execute):
                response = await self._api_call(
                    execute, _DEAL_WITH_UPDATED_AT_QUERY, {"id": str(deal_id)},
                    operation_name="DealWithUpdatedAt", auth=True,
                )
                raw_deal = response.get("deal") if isinstance(response, dict) else None
                deal = _deal_dict(raw_deal)
            else:
                deal = _deal_dict(await self._api_call(deals_api.get, deal_id))
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        if deal is None:
            raise ClientTransientError("Сделка не найдена.")
        return deal

    async def get_user_profile(self, user_id: str) -> dict[str, Any]:
        """Минимальные публичные данные покупателя; без контактов и приватных полей."""
        user_id = str(user_id or "").strip()
        if not user_id or len(user_id) > 128 or any(ch.isspace() for ch in user_id):
            raise ClientValidationError("Некорректный ID пользователя Playerok.")
        # PlayerokAPI 0.3.0 использует viewer.get_user(user_id=...), старые сборки
        # предоставляли Account.get_user(id=...). Поддерживаем оба публичных интерфейса.
        viewer = getattr(self._account, "viewer", None)
        getter = getattr(viewer, "get_user", None)
        kwargs = {"user_id": user_id}
        if not callable(getter):
            getter = getattr(self._account, "get_user", None)
            kwargs = {"id": user_id}
        if not callable(getter):
            raise ClientTransientError("Текущая версия Playerok API не поддерживает публичные профили.")
        try:
            raw = await self._api_call(getter, **kwargs)
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        profile = _value(raw, "user", None) or _value(raw, "profile", None) or raw
        profile_id = _identifier(profile) or user_id
        if profile_id != user_id:
            raise ClientTransientError("Playerok вернул профиль другого пользователя.")
        username = str(_value(profile, "username", "") or "").strip().lstrip("@")[:80] or None
        first_name = str(_value(profile, "first_name", "") or "").strip()
        last_name = str(_value(profile, "last_name", "") or "").strip()
        display_name = " ".join(part for part in (first_name, last_name) if part).strip()
        if not display_name:
            display_name = str(_value(profile, "display_name", "") or _value(profile, "name", "") or "").strip()
        return {"id": profile_id, "username": username,
                "display_name": display_name[:160] or None}

    async def list_deal_problem_templates(self, deal_id: str) -> dict[str, Any]:
        """Возвращает только шаблоны обращения, подходящие для собственной исходящей сделки."""
        deal_id = str(deal_id or "").strip()
        if not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id):
            raise ClientValidationError("Некорректный ID сделки.")
        deal = await self.get_deal(deal_id)
        if deal.get("direction") != "OUT":
            raise ClientItemNotOwned("Обращение доступно только по собственной продаже.")
        finished = deal.get("status") in {"CONFIRMED", "CONFIRMED_AUTOMATICALLY", "ROLLED_BACK"}
        try:
            from PlayerokAPI.enums import MessageTemplateTypes
            template_type = (MessageTemplateTypes.FINISHED_DEAL_PROBLEM if finished
                             else MessageTemplateTypes.ACTIVE_DEAL_PROBLEM)
            page = await self._api_call(
                self._account.get_message_templates, type=template_type, count=24, after_cursor=None
            )
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        raw_rows = (_value(page, "message_templates", None) or _value(page, "items", None)
                    or _value(page, "templates", None) or [])
        info = _value(page, "page_info", None)
        rows: list[dict[str, Any]] = []
        for template in raw_rows if isinstance(raw_rows, (list, tuple)) else []:
            template_id = str(_value(template, "id", "") or "")[:128]
            if not template_id:
                continue
            rows.append({
                "id": template_id,
                "title": str(_value(template, "title", "") or _value(template, "name", "") or "")[:160],
                "text": str(_value(template, "text", "") or _value(template, "description", "") or "")[:1200],
                "sequence": _value(template, "sequence", None),
                "group": str(_value(template, "group", "") or "")[:120] or None,
                "created_at": _utc_iso(_value(template, "created_at", None)) or None,
            })
        return {"deal_id": deal_id, "deal_status": deal.get("status"),
                "template_group": "finished" if finished else "active", "items": rows,
                "has_next": bool(_value(info, "has_next_page", False)),
                "end_cursor": _value(info, "end_cursor", None)}

    async def report_deal_problem(
        self, deal_id: str, description: str, problem_type_id: str,
    ) -> dict[str, Any]:
        """Однократно создаёт обращение по сделке; после отправки не выполняет автоматический повтор."""
        deal_id = str(deal_id or "").strip()
        description = str(description or "").strip()
        problem_type_id = str(problem_type_id or "").strip()
        if (not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id)
                or not problem_type_id or len(problem_type_id) > 128
                or not description or len(description) > 2000):
            raise ClientValidationError("Проверьте ID сделки, тип обращения и описание.")
        templates = await self.list_deal_problem_templates(deal_id)
        if not any(row.get("id") == problem_type_id for row in templates.get("items", [])):
            raise ClientValidationError("Выбранный тип обращения больше недоступен. Обновите список.")
        method = getattr(self._account, "report_deal_problem", None)
        if not callable(method):
            raise ClientValidationError("Текущая версия Playerok SDK не поддерживает обращения по сделкам.")
        try:
            updated = await self._api_call(
                method, deal_id, description, problem_type_id, retry_on_rate_limit=False,
            )
            normalized = _deal_dict(updated)
            if normalized is None or normalized.get("id") != deal_id:
                return {"status": "unknown", "deal_id": deal_id}
            return {"status": "submitted", "deal_id": deal_id, "deal_status": normalized.get("status")}
        except (ClientNotSent, ClientValidationError):
            raise
        except Exception as error:  # noqa: BLE001 — запрос мог быть принят; повторять нельзя
            return {"status": "unknown", "deal_id": deal_id, "error_code": type(error).__name__}

    async def get_chat(self, chat_id: str) -> dict:
        """Чат текущего аккаунта; если SDK возвращает messages, нормализуем безопасно доступные поля."""
        try:
            chats_api = getattr(self._account, "chats", None)
            method = getattr(chats_api, "get", None) or getattr(self._account, "get_chat", None)
            if not callable(method):
                raise ClientTransientError("SDK не поддерживает чтение чата.")
            chat = await self._api_call(method, str(chat_id))
            if chat is None:
                raise ClientTransientError("Чат не найден.")
            deals = list(getattr(chat, "deals", None) or [])
            single = getattr(chat, "deal", None)
            if single is not None:
                deals.append(single)
            raw_messages = _value(chat, "messages", None)
            if raw_messages is None:
                raw_messages = _value(chat, "items", None)
            messages = []
            if isinstance(raw_messages, (list, tuple)):
                for raw_message in list(raw_messages)[-50:]:
                    text = str(_value(raw_message, "text", None) or _value(raw_message, "content", None) or "")
                    if not text:
                        continue
                    sender = _value(raw_message, "user", None) or _value(raw_message, "sender", None)
                    sender_id = str(_value(sender, "id", "") or _value(raw_message, "sender_id", "") or "")
                    created = _value(raw_message, "created_at", None) or _value(raw_message, "createdAt", None)
                    if isinstance(created, datetime):
                        created = _utc_iso(created)
                    messages.append({
                        "id": str(_value(raw_message, "id", "") or "")[:128],
                        "text": text[:2000], "sender_id": sender_id[:128],
                        "created_at": str(created or "")[:40],
                    })
            return {
                "id": str(getattr(chat, "id", "") or ""),
                "user_ids": [str(getattr(user, "id", "") or "") for user in
                             (getattr(chat, "participants", None) or getattr(chat, "users", None) or [])],
                "deal_ids": [str(getattr(deal, "id", deal) or "") for deal in deals],
                "messages": messages,
            }
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def list_chats(self, cursor: str | None = None, first: int = 20) -> dict:
        """Страница чатов через документированный PlayerokAPI 0.3.0 chats.search."""
        try:
            page = await self._api_call(self._account.chats.search, first=first, after=cursor)
        except ClientError:
            raise
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        raw_chats = getattr(page, "items", None) or getattr(page, "chats", None)
        if not isinstance(raw_chats, list):
            raise ClientTransientError("Playerok вернул некорректную страницу чатов.")
        items = []
        for chat in raw_chats:
            deals = list(getattr(chat, "deals", None) or [])
            single = getattr(chat, "deal", None)
            if single is not None:
                deals.append(single)
            items.append({"id": str(getattr(chat, "id", "") or ""),
                          "user_ids": [str(getattr(u, "id", "") or "") for u in
                                       (getattr(chat, "participants", None) or getattr(chat, "users", None) or [])],
                          "deal_ids": [str(getattr(d, "id", d) or "") for d in deals],
                          "unread": int(getattr(chat, "unread_messages_counter", 0) or 0)})
        end = getattr(page, "end_cursor", None)
        return {"items": items, "has_next": bool(getattr(page, "has_next_page", False)), "end_cursor": end and str(end)}

    async def count_unread_chats(self) -> int:
        """Число чатов с непрочитанными сообщениями (User.unread_chats_counter из get_me)."""
        try:
            me = await self._api_call(self._account.get_me)
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        return max(0, int(getattr(me, "unread_chats_counter", 0) or 0))

    async def mark_chat_read(self, chat_id: str) -> bool:
        """chats.mark_read (SDK 0.2). Идемпотентно; результат проверяется по unread_messages_counter ответа.
        Если SDK не вернул счётчик, запрос считается принятым (True), но не подтверждённым нулём."""
        try:
            chats_api = getattr(self._account, "chats", None)
            method = getattr(chats_api, "mark_read", None)
            if not callable(method):
                raise ClientTransientError("SDK не поддерживает отметку чата прочитанным.")
            chat = await self._api_call(method, str(chat_id), retry_on_rate_limit=False)
        except ClientError:
            raise
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        left = getattr(chat, "unread_messages_counter", None)
        return left is None or int(left) == 0

    async def mark_all_chats_read(self, limit: int = 50) -> dict:
        """Отмечает прочитанными до `limit` чатов с unread > 0. Остановка при 429/потере доступа.
        Возвращает {"marked", "failed", "unread_left"}; повторный вызов безопасен (операция идемпотентна)."""
        limit = max(1, min(int(limit), 200))
        marked = failed = 0
        cursor: str | None = None
        stopped = False
        while marked + failed < limit and not stopped:
            page = await self.list_chats(cursor, first=20)
            for chat in page["items"]:
                if not chat.get("unread"):
                    continue
                if marked + failed >= limit:
                    break
                try:
                    if await self.mark_chat_read(chat["id"]):
                        marked += 1
                    else:
                        failed += 1
                except (ClientRateLimited, ClientAuthError, ClientForbidden):
                    stopped = True
                    break
                except ClientError:
                    failed += 1
            if not page["has_next"] or not page["end_cursor"]:
                break
            cursor = page["end_cursor"]
        try:
            left = await self.count_unread_chats()
        except ClientError:
            left = -1
        return {"marked": marked, "failed": failed, "unread_left": left}

    async def send_message(self, chat_id: str, text: str) -> None:
        """Отправка сообщения через документированный chats.send."""
        try:
            await self._api_call(self._account.chats.send, chat_id, text, retry_on_rate_limit=False)
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None

    async def create_item(self, payload: dict[str, Any]) -> dict:
        """Создаёт черновик через сигнатуру items.create из PlayerokAPI 0.3.0."""
        required = {"game_category_id", "name", "price", "description"}
        if not isinstance(payload, dict) or required - payload.keys():
            raise ClientTransientError("Недостаточно данных для создания товара.")

        def normalize_data_fields(raw_fields: Any) -> dict[str, str]:
            if raw_fields in (None, []):
                return {}
            if isinstance(raw_fields, dict):
                return {str(key): str(value) for key, value in raw_fields.items() if key and value is not None}
            if not isinstance(raw_fields, list):
                raise ClientValidationError("Поля товара должны быть списком или словарём.")
            result: dict[str, str] = {}
            for row in raw_fields:
                if not isinstance(row, dict):
                    raise ClientValidationError("Некорректное поле товара.")
                field_type = str(row.get("type") or "ITEM_DATA").strip().upper()
                if field_type != "ITEM_DATA":
                    raise ClientValidationError("Нельзя передавать поля покупателя при создании товара.")
                field_id = str(row.get("id") or row.get("fieldId") or row.get("field_id") or "").strip()
                value = row.get("value")
                if not field_id:
                    raise ClientValidationError("У поля товара отсутствует ID.")
                if value is not None:
                    result[field_id] = str(value)
            return result

        def make_uploads(raw_attachments: Any, upload_type: Any) -> list[Any]:
            if raw_attachments in (None, ()):
                return []
            if not isinstance(raw_attachments, (list, tuple)):
                raise ClientValidationError("Вложения должны быть списком.")
            uploads: list[Any] = []
            for index, attachment in enumerate(raw_attachments, start=1):
                if isinstance(attachment, upload_type):
                    uploads.append(attachment)
                    continue
                if isinstance(attachment, (str, Path)):
                    uploads.append(upload_type.from_path(attachment))
                    continue
                if isinstance(attachment, (bytes, bytearray, memoryview)):
                    content = bytes(attachment)
                    if not content:
                        raise ClientValidationError("Пустое изображение.")
                    if content.startswith(b"\x89PNG\r\n\x1a\n"):
                        filename, content_type = f"photo{index}.png", "image/png"
                    elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
                        filename, content_type = f"photo{index}.webp", "image/webp"
                    else:
                        filename, content_type = f"photo{index}.jpg", "image/jpeg"
                    uploads.append(upload_type(content=content, filename=filename, content_type=content_type))
                    continue
                raise ClientValidationError("Неподдерживаемый формат вложения.")
            return uploads

        try:
            from PlayerokAPI.transport import Upload

            option_rows = payload.get("options") or []
            if not isinstance(option_rows, list) or any(not isinstance(row, dict) for row in option_rows):
                raise ClientValidationError("Опции товара должны быть списком объектов.")
            data_fields = normalize_data_fields(payload.get("data_fields"))
            fields = dict(payload.get("fields") or {})
            if option_rows:
                attributes = fields.get("attributes")
                attributes = dict(attributes) if isinstance(attributes, dict) else {}
                attributes["options"] = option_rows
                fields["attributes"] = attributes
            args = {
                "game_category_id": str(payload["game_category_id"]),
                "name": str(payload["name"]),
                "price": int(payload["price"]),
                "description": str(payload.get("description") or ""),
                "obtaining_type_id": str(payload.get("obtaining_type_id") or "") or None,
                "data_fields": data_fields,
                "keep_in_sale": bool(payload["keep_in_sale"]) if "keep_in_sale" in payload else None,
                "fields": fields or None,
                "attachments": make_uploads(payload.get("attachments", []), Upload),
            }
            raw = await self._api_call(self._account.items.create, **args, retry_on_rate_limit=False)
            result = _item_dict(raw)
            if not result or not result.get("id"):
                raise ClientTransientError("Playerok не вернул ID созданного товара.")
            return {k: result[k] for k in ("id", "name", "price", "status")}
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def remove_item(self, item_id: str, expected_status: str | None = None) -> bool:
        """Удаляет свою карточку один раз и подтверждает результат повторными чтениями.

        Мутация никогда не повторяется автоматически: после таймаута проверяем состояние,
        чтобы не принять задержку Playerok за отказ и не отправить второй delete.
        """
        def is_not_found(error: BaseException) -> bool:
            if isinstance(error, ClientItemNotFound):
                return True
            status = getattr(error, "status_code", None) or getattr(
                getattr(error, "response", None), "status_code", None
            )
            detail = str(error).casefold()
            return (
                status == 404
                or "status=404" in detail
                or "товар не найден" in detail
                or "itemnotfound" in type(error).__name__.casefold()
            )

        # Owner-check непосредственно перед необратимой записью. При повторном вызове,
        # когда оригинал уже исчез, считаем удаление подтверждённым только для guarded-call.
        try:
            current = await self.get_item(item_id)
        except Exception as error:  # noqa: BLE001
            if expected_status and is_not_found(error):
                return True
            raise
        if expected_status and current.get("status") != str(expected_status).upper():
            return False

        mutation_error: ClientError | None = None
        try:
            await self._api_call(self._account.items.remove, item_id, retry_on_rate_limit=False)
        except Exception as error:  # noqa: BLE001 — исход мутации может быть неопределённым
            mutation_error = _translate(error)

        # Явный отказ/ограничение не является неопределённым исходом: не создаём лишнюю
        # нагрузку чтениями и сразу возвращаем контролируемую ошибку.
        if isinstance(mutation_error, (ClientAuthError, ClientForbidden, ClientRateLimited,
                                       ClientNotSent, ClientValidationError)):
            raise mutation_error

        # Площадка может обновить статус не сразу. Только GET повторяется; DELETE — строго один раз.
        last_read_error: ClientError | None = None
        for delay in (0.0, 0.5, 1.0, 1.5):
            if delay:
                await asyncio.sleep(delay)
            try:
                latest = await self.get_item(item_id)
            except Exception as error:  # noqa: BLE001
                if is_not_found(error):
                    return True
                last_read_error = error if isinstance(error, ClientError) else _translate(error)
                if isinstance(last_read_error, (ClientAuthError, ClientRateLimited)):
                    raise last_read_error
                continue
            status = str(latest.get("status") or "").upper()
            if status in {"DELETED", "REMOVED"}:
                return True

        if mutation_error is not None:
            raise mutation_error
        if last_read_error is not None:
            raise last_read_error
        # Удаление не подтверждено — вызывающий код оставляет операцию незавершённой.
        return False

    async def mark_deal_sent(self, deal_id: str) -> dict:
        """Фиксирует отправку товара продавцом только для свежей оплаченной исходящей сделки."""
        try:
            deal = await self.get_deal(deal_id)
            if deal.get("direction") != "OUT":
                raise ClientTransientError("Отправить можно только исходящую сделку.")
            status = str(deal.get("status") or "").upper()
            if status == "SENT":
                return deal
            if status != "PAID":
                raise ClientTransientError("Отправить можно только оплаченную сделку PAID.")
            raw = await self._api_call(
                self._account.deals.update, deal_id, {"status": "SENT"}, retry_on_rate_limit=False
            )
            result = _deal_dict(raw)
            if result and result.get("status") == "SENT":
                return result
            # Мутация могла пройти, даже если ответ потерялся/неполон. Проверяем только чтением.
            fresh = await self.get_deal(deal_id)
            if fresh.get("direction") == "OUT" and fresh.get("status") == "SENT":
                return fresh
            raise ClientTransientError("Playerok не подтвердил перевод сделки в SENT.")
        except ClientTransientError:
            raise
        except Exception as error:  # noqa: BLE001 — запрос мутации не повторяем автоматически
            raise _translate(error) from None

    async def confirm_deal(self, deal_id: str) -> dict:
        """Подтверждает только свежую исходящую сделку в статусе SENT."""
        try:
            deal = await self.get_deal(deal_id)
            if deal.get("direction") != "OUT" or deal.get("status") != "SENT":
                raise ClientTransientError("Подтвердить можно только исходящую сделку в статусе SENT.")
            raw = await self._api_call(
                self._account.deals.update, deal_id, {"status": "CONFIRMED"}, retry_on_rate_limit=False
            )
            result = _deal_dict(raw)
            if not result or result.get("status") != "CONFIRMED":
                raise ClientTransientError("Playerok не подтвердил изменение статуса сделки.")
            return result
        except ClientTransientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def rollback_deal(self, deal_id: str) -> dict:
        """Оформляет возврат только исходящей незавершённой сделки; результат перечитывается."""
        try:
            deal = await self.get_deal(deal_id)
            if deal.get("direction") != "OUT" or deal.get("status") not in {"PAID", "PENDING", "SENT"}:
                raise ClientTransientError("Возврат доступен только по исходящей незавершённой сделке.")
            await self._api_call(
                self._account.deals.update, deal_id, {"status": "ROLLED_BACK"}, retry_on_rate_limit=False
            )
            fresh = await self.get_deal(deal_id)
            if fresh.get("status") != "ROLLED_BACK":
                raise ClientTransientError("Playerok не подтвердил возврат сделки.")
            return fresh
        except ClientTransientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def get_account_snapshot(self) -> dict[str, Any]:
        """Свежий срез публичного состояния собственного аккаунта без email/секретов."""
        try:
            refresh = getattr(self._account, "get", None)
            if callable(refresh):
                raw = await self._api_call(refresh)
            else:
                raw = await self._api_call(self._account.get_me)
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

        missing = object()
        profile = _value(raw, "profile", None) or raw
        raw_payload = _value(raw, "raw", None)
        profile_payload = _value(profile, "raw", None)

        def first_value(sources: tuple[Any, ...], names: tuple[str, ...]) -> Any:
            for source in sources:
                for field_name in names:
                    value = _value(source, field_name, missing)
                    if value is not missing and value is not None:
                        return value
            return None

        def explicit_flag(source: Any, snake_name: str, camel_name: str) -> bool | None:
            # SDK dataclass fields default to False when the API omitted the key.
            # Inspect the retained payload and accept only an explicit boolean.
            payload = _value(source, "raw", None)
            if isinstance(payload, dict):
                for field_name in (camel_name, snake_name):
                    if field_name in payload:
                        value = payload[field_name]
                        return value if isinstance(value, bool) else None
                return None
            value = _value(source, snake_name, missing)
            return value if isinstance(value, bool) else None

        fields = (
            "id", "username", "role", "is_online", "is_blocked", "is_blocked_for",
            "is_verified", "created_at", "has_frozen_balance", "can_publish_items",
            "has_enabled_notifications", "unread_chats_counter",
        )
        result: dict[str, Any] = {}
        account_level_flags = {
            "has_frozen_balance", "can_publish_items", "has_enabled_notifications", "unread_chats_counter",
        }
        for name in fields:
            value = (_value(raw, name, _value(raw_payload, name, None))
                     if name in account_level_flags
                     else _value(profile, name, _value(profile_payload, name,
                          _value(raw, name, _value(raw_payload, name, None)))))
            if value is None:
                continue
            if name == "created_at":
                value = _utc_iso(value) or str(value)[:40]
            elif name == "unread_chats_counter":
                try:
                    value = max(0, int(value))
                except (TypeError, ValueError):
                    value = None
            elif name in {"username", "role", "is_blocked_for"}:
                value = str(value)[:160]
            elif name not in {"id"}:
                value = bool(value) if isinstance(value, bool) else value
            if value is not None:
                result[name] = value

        rating = first_value((profile, profile_payload, raw, raw_payload), ("rating",))
        reviews_count = first_value(
            (raw, raw_payload, profile, profile_payload),
            ("reviews_count", "testimonial_counter", "testimonialCounter"),
        )
        if rating is not None:
            try:
                parsed_rating = float(rating)
                if math.isfinite(parsed_rating) and 0 <= parsed_rating <= 5:
                    result["rating"] = parsed_rating
            except (TypeError, ValueError):
                pass
        if reviews_count is not None:
            try:
                result["reviews_count"] = max(0, int(reviews_count))
            except (TypeError, ValueError):
                pass

        phone_flags = (
            explicit_flag(raw, "has_confirmed_phone_number", "hasConfirmedPhoneNumber"),
            explicit_flag(profile, "has_confirmed_phone_number", "hasConfirmedPhoneNumber"),
        )
        identities = _value(raw, "identities", ()) or ()
        has_active_phone_identity = any(
            str(getattr(_value(identity, "provider", None), "value",
                        _value(identity, "provider", ""))).upper() == "PHONE"
            and _value(identity, "deleted_at", None) is None
            for identity in identities
        )
        # Account и profile могут давать конфликтующие флаги. Подтверждённый телефон —
        # положительное свидетельство: явный True любого источника важнее явного False
        # (SDK нормализует отсутствующее поле во внешней обёртке в False).
        if True in phone_flags:
            result["has_confirmed_phone_number"] = True
        elif False in phone_flags:
            result["has_confirmed_phone_number"] = False
        elif has_active_phone_identity:
            result["has_confirmed_phone_number"] = True
        # An active PHONE identity is confirmation evidence. If both the flag and identity
        # are absent, keep the value unknown rather than trusting the SDK's default False.

        result.pop("email", None)
        balance = _value(profile, "balance", None) or _value(raw, "balance", None)
        if balance is not None:
            safe_balance: dict[str, str] = {}
            for key in ("value", "available", "frozen", "withdrawable"):
                amount = _balance_field(balance, _BALANCE_ALIASES[key])
                if amount is not None:
                    safe_balance[key] = str(amount)[:40]
            if safe_balance:
                result["balance"] = safe_balance
        return result

    async def list_my_reviews(self, cursor: str | None = None, first: int = 24) -> dict[str, Any]:
        """Все отзывы текущего продавца через документированный Account.get_my_reviews.

        testimonials.search с ручным userId-фильтром в некоторых аккаунтах возвращал
        неполную выборку. Поэтому основной источник — Account.get_my_reviews;
        современный namespace оставлен резервным для различий версий SDK.
        """
        safe_first = max(1, min(int(first), 24))
        legacy = getattr(self._account, "get_my_reviews", None)
        search = getattr(getattr(self._account, "testimonials", None), "search", None)
        try:
            if callable(legacy):
                try:
                    page = await self._safe_history_read(legacy, count=safe_first, after_cursor=cursor)
                except (ClientForbidden, ClientTransientError):
                    if not callable(search):
                        raise
                    me = await self._api_call(self._account.get_me)
                    seller_id = str(_value(me, "id", "") or "").strip()
                    if not seller_id:
                        raise ClientTransientError("Playerok не вернул ID текущего аккаунта для резервного поиска отзывов.")
                    page = await self._safe_history_read(search, filter={"userId": seller_id}, first=safe_first, after=cursor)
            elif callable(search):
                me = await self._api_call(self._account.get_me)
                seller_id = str(_value(me, "id", "") or "").strip()
                if not seller_id:
                    raise ClientTransientError("Playerok не вернул ID текущего аккаунта для фильтра отзывов.")
                page = await self._safe_history_read(search, filter={"userId": seller_id}, first=safe_first, after=cursor)
            else:
                raise ClientTransientError("В установленном PlayerokAPI недоступен модуль отзывов.")
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        raw_rows = (_value(page, "reviews", None) or _value(page, "testimonials", None)
                    or _value(page, "items", None) or [])
        info = _value(page, "page_info", None) or _value(page, "pageInfo", None)
        rows: list[dict[str, Any]] = []
        for review in raw_rows if isinstance(raw_rows, (list, tuple)) else []:
            deal = _value(review, "deal", None)
            item = _value(deal, "item", None) or _value(review, "item", None)
            creator = _value(review, "creator", None) or _value(review, "user", None)
            created = _value(review, "created_at", None)
            updated = _value(review, "updated_at", None)
            rows.append({
                "id": str(_value(review, "id", "") or "")[:128],
                "status": _enum(_value(review, "status", "")),
                "rating": _value(review, "rating", None),
                "text": str(_value(review, "text", "") or "")[:1200],
                "created_at": _utc_iso(created) or (str(created)[:40] if created else None),
                "updated_at": _utc_iso(updated) or (str(updated)[:40] if updated else None),
                "item_name": str(_value(item, "name", "") or "")[:180] or None,
                "buyer_username": str(_value(creator, "username", "") or "")[:80] or None,
                "deal_id": str(_value(deal, "id", "") or "")[:128] or None,
            })
        has_next = _value(page, "has_next_page", None)
        if has_next is None:
            has_next = _value(page, "hasNextPage", None)
        if has_next is None:
            has_next = _value(info, "has_next_page", None)
        if has_next is None:
            has_next = _value(info, "hasNextPage", False)
        end_cursor = (_value(page, "end_cursor", None) or _value(page, "endCursor", None)
                      or _value(info, "end_cursor", None) or _value(info, "endCursor", None))
        total = _value(page, "total_count", None)
        if total is None:
            total = _value(page, "totalCount", None)
        if total is None:
            total = _value(info, "total_count", None)
        if total is None:
            total = _value(info, "totalCount", None)
        try:
            total = int(total) if total is not None else None
        except (TypeError, ValueError):
            total = None
        # total_count относится ко всей истории, а не к текущей странице.
        # Нельзя выводить has_next из сравнения total_count с len(rows): на
        # последней странице это снова включит кнопку пагинации. В PlayerokAPI
        # 0.3.0 признак следующей страницы находится в TransactionPageInfo.
        if not end_cursor:
            has_next = False
        return {"items": rows, "has_next": bool(has_next),
                "end_cursor": str(end_cursor) if end_cursor else None, "total": total}

    async def _transactions_via_persisted_query(
        self, user_id: str, cursor: str | None, first: int
    ) -> dict[str, Any]:
        """Read own wallet transactions using the persisted GET observed in Playerok /wallet."""
        http = getattr(self._account, "http", None)
        request = getattr(http, "request", None)
        if not callable(request):
            raise ClientForbidden(
                "Playerok запретил SDK-запрос истории кошелька; web transport недоступен.",
                source="transactions_persisted_transport_missing",
            )

        headers = {
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Referer": "https://playerok.com/wallet/add",
            "Apollo-Require-Preflight": "true",
            "apollographql-client-name": "web",
            "x-gql-op": "transactions",
            "x-gql-path": "/wallet/add",
            "x-timezone-offset": "-360",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        pagination: dict[str, Any] = {"first": int(first)}
        if cursor:
            pagination["after"] = str(cursor)
        variables = {
            "pagination": pagination,
            "filter": {"userId": str(user_id)},
            "hasSupportAccess": False,
        }
        extensions = {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": _TRANSACTIONS_PERSISTED_HASH,
            }
        }
        response = await self._api_call(
            request,
            "GET",
            _GRAPHQL_URL,
            params={
                "operationName": "transactions",
                "variables": json.dumps(variables, ensure_ascii=False, separators=(",", ":")),
                "extensions": json.dumps(extensions, separators=(",", ":")),
            },
            headers=headers,
        )

        # PlayerokAPI 0.3.0 HttpTransport returns decoded JSON; accept Response
        # objects too, so this adapter remains compatible with alternate transports.
        if not isinstance(response, dict):
            raise_for_status = getattr(response, "raise_for_status", None)
            if callable(raise_for_status):
                try:
                    raise_for_status()
                except Exception as error:  # noqa: BLE001
                    raise _translate(error) from None
            json_method = getattr(response, "json", None)
            if not callable(json_method):
                raise ClientTransientError("Playerok вернул некорректный ответ истории кошелька.")
            try:
                response = json_method()
            except Exception as error:  # noqa: BLE001
                raise ClientTransientError(
                    "Playerok вернул некорректный JSON истории кошелька."
                ) from None

        if not isinstance(response, dict):
            raise ClientTransientError("Playerok вернул пустой ответ истории кошелька.")
        errors = response.get("errors")
        if errors:
            codes = {
                str((row.get("extensions") or {}).get("code") or "").upper()
                for row in errors if isinstance(row, dict)
            }
            if codes.intersection({"FORBIDDEN", "ACCESS_DENIED", "UNAUTHORIZED"}):
                raise ClientForbidden(
                    "Playerok запретил чтение истории кошелька.",
                    source="transactions_persisted_graphql_forbidden",
                )
            raise ClientTransientError("Playerok вернул GraphQL-ошибку истории кошелька.")

        data = response.get("data")
        connection = data.get("transactions") if isinstance(data, dict) else None
        if not isinstance(connection, dict):
            raise ClientTransientError("Playerok не вернул список операций кошелька.")

        rows = []
        for edge in connection.get("edges") or []:
            node = edge.get("node") if isinstance(edge, dict) else None
            if isinstance(node, dict):
                rows.append(node)
        page_info = connection.get("pageInfo") or {}
        return {
            "transactions": rows,
            "total_count": connection.get("totalCount"),
            "page_info": {
                "has_next_page": page_info.get("hasNextPage"),
                "end_cursor": page_info.get("endCursor"),
            },
        }

    async def list_transactions(self, cursor: str | None = None, first: int = 24) -> dict[str, Any]:
        """История собственного кошелька; Forbidden SDK читаем через seller UI persisted GET."""
        safe_first = max(1, min(int(first), 24))
        legacy = getattr(self._account, "get_transactions", None)
        search = getattr(getattr(self._account, "transactions", None), "search", None)

        async def read_search() -> dict[str, Any]:
            get_me = getattr(self._account, "get_me", None)
            if callable(get_me):
                me = await self._api_call(get_me)
                seller_id = _identifier(me)
            else:
                seller_id = str(_value(self._account, "id", "") or "").strip()
            if not seller_id:
                raise ClientTransientError(
                    "Playerok не вернул ID текущего аккаунта для истории кошелька."
                )
            try:
                return await self._safe_history_read(
                    search, filter={"userId": seller_id}, first=safe_first, after=cursor
                )
            except ClientForbidden:
                return await self._transactions_via_persisted_query(
                    seller_id, cursor=cursor, first=safe_first
                )

        try:
            if callable(legacy):
                try:
                    page = await self._safe_history_read(legacy, count=safe_first, after_cursor=cursor)
                except (ClientForbidden, ClientTransientError):
                    if not callable(search):
                        raise
                    page = await read_search()
            elif callable(search):
                page = await read_search()
            else:
                raise ClientTransientError("В установленном PlayerokAPI недоступен модуль транзакций.")
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        raw_rows = _value(page, "transactions", None) or _value(page, "items", None) or []
        info = _value(page, "page_info", None)
        rows: list[dict[str, Any]] = []
        for transaction in raw_rows if isinstance(raw_rows, (list, tuple)) else []:
            provider = _value(transaction, "provider", None)
            provider_name = _value(provider, "name", None)
            if provider_name is None:
                provider_name = _enum(_value(
                    transaction, "provider_id", _value(transaction, "providerId", None)
                ))
            created = _value(transaction, "created_at", _value(transaction, "createdAt", None))
            completed = _value(transaction, "completed_at", _value(transaction, "completedAt", None))
            verified = _value(transaction, "verified_at", _value(transaction, "verifiedAt", None))
            value_raw = _value(transaction, "value", None)
            fee_raw = _value(transaction, "fee", None)
            rows.append({
                "id": str(_value(transaction, "id", "") or "")[:128],
                "operation": _enum(_value(transaction, "operation", "")),
                "direction": _enum(_value(transaction, "direction", "")),
                "provider": str(provider_name or "")[:100] or None,
                "status": _enum(_value(transaction, "status", "")),
                "status_description": str(_value(
                    transaction, "status_description", _value(transaction, "statusDescription", "")
                ) or "")[:180] or None,
                # Preserve zero values: zero amount and fee are valid values.
                "value": str(value_raw)[:40] if value_raw is not None else "",
                "fee": str(fee_raw)[:40] if fee_raw is not None else "",
                "created_at": _utc_iso(created) or (str(created)[:40] if created else None),
                "verified_at": _utc_iso(verified) or (str(verified)[:40] if verified else None),
                "completed_at": _utc_iso(completed) or (str(completed)[:40] if completed else None),
                "is_suspicious": _value(transaction, "is_suspicious",
                                         _value(transaction, "isSuspicious", None)),
            })
        has_next = _value(page, "has_next_page", None)
        if has_next is None:
            has_next = _value(info, "has_next_page", _value(info, "hasNextPage", False))
        end_cursor = _value(page, "end_cursor", None) or _value(
            info, "end_cursor", _value(info, "endCursor", None)
        )
        total = _value(page, "total_count", _value(page, "totalCount", None))
        if total is None:
            total = _value(info, "total_count", _value(info, "totalCount", None))
        try:
            total = int(total) if total is not None else None
        except (TypeError, ValueError):
            total = None
        # The continuation flag is authoritative; total_count is the full history count.
        if not end_cursor:
            has_next = False
        return {"items": rows, "has_next": bool(has_next),
                "end_cursor": str(end_cursor) if end_cursor else None, "total": total}

    async def get_item_testimonial_stats(self, item_id: str) -> dict[str, Any]:
        """Число отзывов и средняя оценка конкретной карточки из items.testimonial_stat."""
        try:
            method = getattr(self._account.items, "testimonial_stat", None)
            if not callable(method):
                raise ClientTransientError("В установленном PlayerokAPI недоступна статистика отзывов товара.")
            result = await self._api_call(method, str(item_id))
            if isinstance(result, (list, tuple)) and len(result) >= 2:
                count_raw, rating_raw = result[0], result[1]
            else:
                count_raw = _value(result, "count", _value(result, "total", None))
                rating_raw = _value(result, "rating", _value(result, "average_rating", None))
            try:
                count = max(0, int(count_raw)) if count_raw is not None else None
            except (TypeError, ValueError, OverflowError):
                count = None
            try:
                rating = float(rating_raw) if rating_raw is not None else None
                if rating is not None and (not math.isfinite(rating) or not 0 <= rating <= 5):
                    rating = None
            except (TypeError, ValueError, OverflowError):
                rating = None
            return {"reviews_count": count, "rating": rating}
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    async def get_promotion_options(self, item_id: str) -> dict[str, Any]:
        """Получает цены статусов продвижения для своей карточки; ничего не покупает."""
        item_id = str(item_id or "").strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ClientValidationError("Некорректный ID товара.")
        item = await self.get_item(item_id)  # ownership + актуальная цена проверяются перед запросом
        price = item.get("raw_price") or item.get("price")
        if price is None:
            raise ClientValidationError("У карточки не определена цена.")
        try:
            method = getattr(self._account, "get_item_priority_statuses", None)
            if callable(method):
                raw_rows = await self._api_call(method, item_id, price)
            else:
                raw_rows = await self._api_call(self._account.items.priority_statuses, float(price), item_id=item_id)
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        rows = []
        for status in raw_rows or []:
            price_range = _value(status, "price_range", None)
            rows.append({
                "id": str(_value(status, "id", "") or "")[:128],
                "name": str(_value(status, "name", "") or "")[:120],
                "type": _enum(_value(status, "type", "")),
                "price": str(_value(status, "price", "") or "")[:40],
                "period_days": _value(status, "period", None),
                "min_item_price": _value(price_range, "min", None),
                "max_item_price": _value(price_range, "max", None),
                "is_free": bool(_value(status, "is_free", False)),
            })
        return {"item_id": item_id, "item_name": item.get("name"), "item_price": str(price),
                "options": rows,
                "purchase_available": callable(getattr(self._account, "increase_item_priority_status", None)),
                "note": "Цены получены из Playerok. Покупка доступна после отдельного подтверждения."}

    async def purchase_promotion(self, item_id: str, priority_status_id: str) -> dict[str, Any]:
        """Покупает один статус продвижения по свежей цене; мутация без автоматического повтора."""
        item_id = str(item_id or "").strip()
        priority_status_id = str(priority_status_id or "").strip()
        if (not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id)
                or not priority_status_id or len(priority_status_id) > 128
                or any(ch.isspace() for ch in priority_status_id)):
            raise ClientValidationError("Некорректная карточка или тариф продвижения.")
        item = await self.get_item(item_id)
        if str(item.get("status") or "").upper() != "APPROVED":
            raise ClientValidationError("Продвигать можно только опубликованную карточку.")
        options = await self.get_promotion_options(item_id)
        option = next((row for row in options.get("options", []) if row.get("id") == priority_status_id), None)
        if option is None:
            raise ClientValidationError("Выбранный тариф больше недоступен. Обновите список вариантов.")
        try:
            amount = Decimal(str(option.get("price") or "0"))
            if amount <= 0 or option.get("is_free"):
                raise ClientValidationError("Бесплатный статус не требует покупки из кошелька.")
            balance_before = await self.get_balance()
            available_before = Decimal(str(balance_before.get("available") or "0"))
            if available_before < amount:
                raise ClientValidationError("Недостаточно доступного баланса для продвижения.")
        except (InvalidOperation, ValueError) as error:
            if isinstance(error, ClientValidationError):
                raise
            raise ClientTransientError("Не удалось проверить цену или доступный баланс.") from None
        method = getattr(self._account, "increase_item_priority_status", None)
        if not callable(method):
            raise ClientValidationError("SDK не поддерживает покупку статуса продвижения.")
        try:
            mutation = await self._api_call(method, item_id, priority_status_id, retry_on_rate_limit=False)
        except (ClientNotSent, ClientValidationError):
            raise
        except Exception as error:  # noqa: BLE001 — списание могло состояться, повторять нельзя
            return {"status": "unknown", "item_id": item_id, "priority_status_id": priority_status_id,
                    "price": str(amount), "error_code": type(error).__name__}
        try:
            fresh = await self.get_item(item_id)
            actual_priority = str(fresh.get("priority") or "").upper()
            expected_priority = str(option.get("type") or "").upper()
            if expected_priority and actual_priority == expected_priority:
                return {"status": "confirmed", "item_id": item_id, "item_name": fresh.get("name"),
                        "priority_status_id": priority_status_id, "priority": actual_priority, "price": str(amount)}
            mutation_item = _item_dict(mutation) or {}
            mutation_priority = str(mutation_item.get("priority") or "").upper()
            if expected_priority and mutation_priority == expected_priority:
                return {"status": "confirmed", "item_id": item_id, "item_name": fresh.get("name"),
                        "priority_status_id": priority_status_id, "priority": mutation_priority, "price": str(amount)}
            return {"status": "unknown", "item_id": item_id, "item_name": fresh.get("name"),
                    "priority_status_id": priority_status_id, "price": str(amount),
                    "actual_priority": actual_priority or None}
        except Exception as error:  # noqa: BLE001 — мутация уже прошла, подтверждение чтением не удалось
            return {"status": "unknown", "item_id": item_id, "priority_status_id": priority_status_id,
                    "price": str(amount), "error_code": type(error).__name__}

    async def send_message_with_image(self, chat_id: str, image_bytes: bytes, text: str | None = None) -> None:
        """Отправляет изображение через документированный Account.send_message; без повторов."""
        if not isinstance(image_bytes, bytes) or not image_bytes or len(image_bytes) > 4 * 1024 * 1024:
            raise ClientValidationError("Размер изображения должен быть до 4 МБ.")
        try:
            await self._api_call(
                self._account.send_message, str(chat_id), text=str(text or "").strip() or None,
                images=[image_bytes], retry_on_rate_limit=False,
            )
        except Exception as error:  # noqa: BLE001 — отправка могла пройти, повторять нельзя
            raise _translate(error) from None

    async def get_balance(self) -> dict:
        """Получает свежий баланс отдельным endpoint; профиль — fallback для старых SDK."""
        try:
            balance_method = getattr(self._account, "get_balance", None)
            if callable(balance_method):
                raw_balance = await self._api_call(balance_method)
                # В разных сборках SDK метод возвращает сам AccountBalance либо обёртку.
                balance = raw_balance
                for wrapper in ("balance", "account_balance", "accountBalance"):
                    nested = _value(balance, wrapper)
                    if nested is not None:
                        balance = nested
                        break
            else:
                me = await self._api_call(self._account.get_me)
                balance = _value(me, "balance")
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None

        def extract_balance(source: Any) -> dict[str, str]:
            extracted: dict[str, str] = {}
            for target, names in _BALANCE_ALIASES.items():
                raw = _balance_field(source, names)
                if raw is not None:
                    extracted[target] = str(raw)
            return extracted

        result = extract_balance(balance)

        # Некоторые версии API/SDK возвращают из get_balance только доступную
        # часть. В таком случае берём отсутствующие поля из свежего get_me().balance,
        # где Playerok документирует frozen и pending_income.
        if "frozen" not in result:
            get_me = getattr(self._account, "get_me", None)
            if callable(get_me):
                try:
                    me = await self._api_call(get_me)
                    profile_balance = _value(me, "balance")
                    if profile_balance is not None:
                        for key, value in extract_balance(profile_balance).items():
                            result.setdefault(key, value)
                except Exception as error:  # noqa: BLE001 — оставляем исходный ответ, если fallback недоступен
                    logging.getLogger(__name__).debug(
                        "Playerok profile balance fallback failed: %s", type(error).__name__
                    )

        # Поле value по схеме Playerok — общий остаток (available + frozen).
        # Выводим его из составляющих только если сервер не передал value.
        if "value" not in result and {"available", "frozen"}.issubset(result):
            try:
                result["value"] = str(Decimal(result["available"]) + Decimal(result["frozen"]))
            except (InvalidOperation, TypeError, ValueError):
                pass
        if "available" not in result:
            raise ClientTransientError("Playerok не вернул доступный баланс.")
        return result

    async def run_deal_events(self, on_deal, on_message=None) -> None:
        """Слушает NEW_DEAL и DEAL_UPDATED (как good37); блокируется, пока соединение живо."""
        import asyncio
        import logging

        from PlayerokAPI import EventType

        async def handle(event) -> None:
            deal = _deal_dict(getattr(event, "deal", None))
            if deal is None:
                return
            if deal.get("status") == "ROLLED_BACK" and not deal.get("refund_at"):
                # PlayerokAPI 0.3.0's DEAL_UPDATED subscription omits updatedAt.
                # Re-read only rollback events to recover the best API timestamp.
                try:
                    fresh = await self.get_deal(deal["id"])
                except (ClientForbidden, ClientRateLimited, ClientTransientError):
                    fresh = None
                if fresh and fresh.get("refund_at"):
                    deal["refund_at"] = fresh["refund_at"]
            try:
                await on_deal(deal)
            except Exception as error:   # noqa: BLE001 — сбой записи не должен рвать соединение
                logging.getLogger(__name__).error("deal handler: %s", type(error).__name__)

        try:
            events = [EventType.NEW_DEAL, EventType.DEAL_UPDATED]
            me_id = ""
            if on_message is not None:
                events.append(EventType.NEW_MESSAGE)
                me_id = str(getattr(await self._api_call(self._account.get_me), "id", "") or "")
            listener = self._account.listener(events=events)
            listener.on(EventType.NEW_DEAL)(handle)
            listener.on(EventType.DEAL_UPDATED)(handle)
            if on_message is not None:
                async def handle_message(event) -> None:
                    msg = _message_dict(getattr(event, "message", None), me_id)
                    if msg is None:
                        return
                    try:
                        await on_message(msg)
                    except Exception as error:   # noqa: BLE001
                        logging.getLogger(__name__).error("message handler: %s", type(error).__name__)

                listener.on(EventType.NEW_MESSAGE)(handle_message)
            await listener.run()
        except asyncio.CancelledError:
            raise
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None

    async def close(self) -> None:
        await self._stack.aclose()


class PlayerokClientFactory:
    def __init__(self, *, min_request_interval: float = 0.0, read_retry_attempts: int = 1, gate: ApiGate | None = None):
        self.gate = gate
        self.min_request_interval = max(0.0, float(min_request_interval))
        self.read_retry_attempts = max(1, int(read_retry_attempts))

    async def create(self, credentials: str) -> PlayerokClient:
        from PlayerokAPI import Account

        token = credentials
        cookies: list[dict[str, Any]] = []
        try:
            payload = json.loads(credentials)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("__playerok_session_v1__") == 1:
            token = payload.get("token")
            raw_cookies = payload.get("cookies")
            if isinstance(raw_cookies, list):
                cookies = [row for row in raw_cookies if isinstance(row, dict)]
            if not isinstance(token, str) or not token.strip():
                raise ClientAuthError("Сохранённая сессия Playerok повреждена.")

        stack = contextlib.AsyncExitStack()
        try:
            # В SDK 0.3.0 retries=3 по умолчанию. Отключаем внутренние retries:
            # все повторы должны проходить через общий лимитер/ApiGate адаптера.
            account = await stack.enter_async_context(
                Account(token=token, headers=dict(PREFLIGHT_HEADERS), retries=0, rate_limit=None)
            )
            # Для новой схемы PlayerokAPI 0.3.x одной cookie token недостаточно:
            # auth_service использует пару access/refresh на sapi.playerok.com.
            client = getattr(getattr(account, "http", None), "client", None)
            jar = getattr(getattr(client, "cookies", None), "jar", None)
            if jar is not None:
                from http.cookiejar import Cookie
                for row in cookies:
                    name, value = row.get("name"), row.get("value")
                    domain, path = row.get("domain"), row.get("path")
                    # cookie token уже восстановлена через Account(token=...). Повторное
                    # добавление host-only token поверх .playerok.com может дать дубликаты.
                    if name not in {"access", "refresh"} or not isinstance(value, str) or not value:
                        continue
                    if not isinstance(domain, str) or not (domain == "playerok.com" or domain.endswith(".playerok.com")):
                        continue
                    if not isinstance(path, str) or not path.startswith("/"):
                        path = "/"
                    expires = row.get("expires")
                    expires = expires if isinstance(expires, int) else None
                    cookie = Cookie(
                        version=0, name=name, value=value, port=None, port_specified=False,
                        domain=domain, domain_specified=True, domain_initial_dot=domain.startswith("."),
                        path=path, path_specified=True, secure=bool(row.get("secure")),
                        expires=expires, discard=expires is None, comment=None, comment_url=None,
                        rest={}, rfc2109=False,
                    )
                    jar.set_cookie(cookie)
            if getattr(account, "token", token) != token:
                raise ClientError("Клиент работает не с переданной сессией — подключение отклонено.")
        except BaseException as error:
            await stack.aclose()
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            raise _translate(error) from None
        return PlayerokClient(account, stack, min_request_interval=self.min_request_interval,
                              read_retry_attempts=self.read_retry_attempts, gate=self.gate)
