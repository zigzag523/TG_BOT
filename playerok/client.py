"""Адаптер PlayerokAPI 0.6.1 для ConnectionManager и доменных портов.

Результаты SDK нормализуются в DTO проекта; модули не вызывают PlayerokAPI напрямую.
Реальные операции с аккаунтом Playerok в этой сборке не проходили live smoke-test —
мутации нужно вводить осторожно, начиная с одной тестовой карточки.
Библиотека импортируется внутри функций — сервис и тесты работают и без неё.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import re
import contextlib
import time
import logging
import math
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

import httpx

from core.listing_safety import PROMOTION_NOTICE, QUANTITY_ITEM_NOTICE, is_quantity_item, require_standard_item
from core.connections import (ClientAuthError, ClientError, ClientForbidden, ClientNotSent, ClientRateLimited,
                              ClientItemNotFound, ClientItemNotOwned, ClientTransientError, ClientValidationError)

# Ограниченный fallback обогащения сделок: без неподдерживаемых bulk-запросов.
MAX_DEAL_DETAIL_ENRICH_PER_PAGE = 5
DEAL_DETAIL_CACHE_SIZE = 500
DEAL_DETAIL_CACHE_TTL = 300.0
HISTORY_READ_BUDGET_SECONDS = 25.0

# SDK 0.6.1 Chats query, minimal subset of the existing documented selection.
# One GraphQL page rather than SDK collect() (which can fetch extra short pages).
_CHAT_OBSERVATION_PAGE = """
query Chats($pagination: Pagination, $filter: ChatFilter) {
    chats(pagination: $pagination, filter: $filter) {
        edges { node { id participants { id } unreadMessagesCounter
                       lastMessage { createdAt } } }
        pageInfo { hasNextPage }
    }
}
"""
_CHAT_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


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
        quantity { minOrder step stepPriceMinor stock unitName }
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
# Exact documented SDK Item projection: identity/content and optional listing price.
# Do not request private dataFields, reveal info, or masked delivery data.
_PROCUREMENT_LISTING_QUERY = """
query ProcurementListingIdentity($id: UUID) {
    item(id: $id) {
        __typename id status name description deletedAt price
        user { id }
        game { id }
        category { id }
        obtainingType { id }
        quantity { minOrder step stepPriceMinor stock unitName }
        attributes
    }
}
"""
_STRUCTURE_OPTION_KEYS = ("id", "group", "label", "type", "field", "value", "value_range_limit")

# PlayerokAPI 0.6.1's ItemProfile projection is the safe baseline for items.search.
# Add only fields that ItemProfile.from_dict already supports. Do not request `description`:
# it belongs to the full Item model and is not part of the list profile projection.
_MY_ITEMS_WITH_METRICS_QUERY = """
query MyItemsWithMetrics($filter: ItemFilter, $pagination: Pagination, $sort: Sort) {
    items(filter: $filter, pagination: $pagination, sort: $sort) {
        edges { node {
            __typename id slug name price rawPrice status priority
            quantity { minOrder step stepPriceMinor stock unitName }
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
quantity { quantity step stepPriceMinor totalMinor unitName }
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

# Subset of the pinned SDK DealsMethods.get projection: no updatedAt,
# testimonial, buyer comments or unrelated data. No undocumented paidAt/currency.
_PROCUREMENT_DEAL_EVIDENCE_QUERY = """
query Deal($id: UUID!) {
    deal(id: $id) {
        id status direction
        quantity { quantity }
        item { __typename id }
        user { id }
        chat { id }
        transaction { id value status operation }
    }
}
"""

# Minimal subset of authenticated SDK ItemsMethods.get (Item.user.id).
# Keep this separate: Deal.item's documented projection lacks seller identity.
_PROCUREMENT_ITEM_OWNER_QUERY = """
query Item($id: UUID) {
    item(id: $id) { __typename id user { id } }
}
"""

def _value(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _unread_count(obj: Any, field: str, attr: str) -> int | None:
    # SDK defaults omitted counters to zero, even on a short viewer.
    raw = _value(obj, "raw")
    count = raw.get(field) if isinstance(raw, dict) else _value(obj, attr)
    return count if type(count) is int and count >= 0 else None


_BALANCE_ALIASES: dict[str, tuple[str, ...]] = {
    "value": ("value", "total", "total_balance", "totalBalance"),
    "available": ("available", "spendable", "spendable_balance", "spendableBalance"),
    "frozen": ("frozen", "locked", "locked_balance", "lockedBalance"),
    "withdrawable": ("withdrawable", "withdrawable_balance", "withdrawableBalance"),
    "pending_income": ("pending_income", "pendingIncome"),
}


def _balance_field(source: Any, aliases: tuple[str, ...]) -> Any:
    """Read only fields actually present in SDK raw payloads.

    PlayerokAPI 0.6.1 normalizes a missing UserBalance.frozen to 0.0.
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
    # В 0.6.1 HTTP-исключения находятся в PlayerokAPI.exceptions; распознаём также
    # по имени/коду, чтобы не зависеть от реэкспорта классов в PlayerokAPI.__init__.
    if status == 401 or error_name in {"UnauthorizedError", "AuthRequiredError", "TokenError"}:
        return ClientAuthError("Playerok отклонил API-ключ. Замените его через /connect.")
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



# Only explicit SDK chat kinds and documented platform events. The SDK's
# is_system also considers a missing user, which is not enough to identify
# an author when a response omits participant information.
def _chat_type(chat: Any) -> str | None:
    kind = _enum(_value(chat, "type"))
    return kind if kind in {"PM", "GROUP", "SUPPORT", "NOTIFICATIONS"} else None


def _chat_platform_message(message: Any) -> bool:
    event = _enum(_value(message, "event"))
    if event in {"CHAT_STARTED", "CHAT_FINISHED", "CHAT_REASSIGNMENT",
                 "ASK_FOR_EXTERNAL_REVIEW", "INVITE_FRIEND",
                 "PHONE_VERIFICATION_COMPLETED", "PL_TOKEN_CREDITED"}:
        return True
    # system_code is a documented SDK property; it requires a deal association.
    # Do not parse arbitrary human-authored text or absent sender IDs ourselves.
    return bool(not isinstance(message, dict) and _value(message, "deal") is not None
                and _value(message, "system_code") in ("ITEM_PAID", "ITEM_SENT", "DEAL_CONFIRMED"))


def _transaction_amount(value: Any) -> Decimal | None:
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 <= amount < Decimal("1000000000000000"):
            return amount.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError):
        pass
    return None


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
    raw_tx = _value(transaction, "raw")
    # SDK 0.6.1 substitutes zero for omitted value and fee. Only raw fields
    # can distinguish missing data from a real zero when raw is available.
    source = raw_tx if isinstance(raw_tx, dict) else transaction
    transaction_value = _value(source, "value")
    deal_price = next(
        (_value(deal, key, None) for key in
         ("price", "amount", "total_amount", "paid_amount", "value")
         if _value(deal, key, None) not in (None, "")), None
    )
    if deal_price is not None and not isinstance(deal_price, (str, int, float)):
        deal_price = (_value(deal_price, "value", None) or _value(deal_price, "amount", None)
                      or _value(deal_price, "price", None))
    transaction_fee = None
    amount_basis = None
    if _enum(_value(deal, "direction")) == "OUT":
        net = _transaction_amount(transaction_value)
        fee = _transaction_amount(_value(source, "fee"))
        if net is not None:
            deal_price, amount_basis = float(net), "net"
            if fee is not None and net + fee < Decimal("1000000000000000"):
                deal_price, amount_basis = float(net + fee), "gross"
                transaction_fee = float(fee)
    elif transaction_value not in (None, ""):
        deal_price = transaction_value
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
    quantity = _value(deal, "quantity")
    if quantity is None:
        quantity = _value(_value(deal, "raw"), "quantity")
    marker = {}
    if quantity is not None:
        marker["quantity"] = {
            key: _value(quantity, key, _value(quantity, attr))
            for key, attr in (("quantity", "quantity"), ("step", "step"), ("stepPriceMinor", "step_price_minor"),
                              ("totalMinor", "total_minor"), ("unitName", "unit_name"))
        }
    if status == "CONFIRMED":
        # Preserve source evidence before enrichment may substitute updatedAt.
        # The SDK also silently attaches UTC to timezone-less strings.
        raw = _value(deal, "raw")
        confirmed = raw.get("completedAt") if isinstance(raw, dict) else _value(deal, "completedAt")
        if confirmed:
            marker["confirmed_at"] = confirmed
    if status == "FAILED":
        marker["cancel_at"] = (
            _utc_iso(_value(deal, "completed_at") or _value(deal, "completedAt"))
            or _utc_iso(_value(deal, "updated_at") or _value(deal, "updatedAt"))
        )
    return {
        **marker,
        "id": str(_value(deal, "id", "") or ""),
        "status": status,
        "direction": _enum(_value(deal, "direction")),
        "created_at": _value(deal, "created_at") or _value(deal, "createdAt"),
        "completed_at": _value(deal, "completed_at") or _value(deal, "completedAt"),
        # SDK 0.6.1 does not select logs in deals.search. updatedAt is present on Deal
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
        **({"amount_basis": amount_basis} if amount_basis else {}),
        **({"transaction_fee": transaction_fee} if transaction_fee is not None else {}),
        "item_id": str(_value(item, "id", "") or ""),
        "chat_id": str(_value(deal, "chat_id", "") or _value(_value(deal, "chat"), "id", "") or ""),
        "buyer_id": str(_value(buyer, "id", "") or ""),
        "buyer_username": buyer_username,
        "buyer_name": buyer_name,
        "review": review,
    }


def _item_photo(item: Any) -> str | None:
    # ItemProfile (list) has one attachment, Item (detail) has a list.
    files = _value(item, "attachments")
    for file in [_value(item, "attachment"), *(files if isinstance(files, list) else [])]:
        url = _value(file, "url")
        if isinstance(url, str) and len(url) <= 2048 and re.fullmatch(
            r"""https://(?:[a-z0-9-]+\.)*playerok\.com/[^\s\\<>"'\x00-\x1f\x7f]+""", url, re.I | re.ASCII
        ):
            return url
    return None


def _item_dict(item) -> dict | None:
    """Карточка товара. «Свой» определяется как в good37 is_owned_item_profile: user.id или is_mine."""
    if item is None:
        return None
    quantity = _value(item, "quantity")
    if quantity is None:
        quantity = _value(_value(item, "raw"), "quantity")
    marker = {}
    if _value(item, "attachment") is not None or _value(item, "attachments") is not None:
        marker["photo_url"] = _item_photo(item)
    if quantity is not None:
        marker["quantity"] = {
            key: _value(quantity, key, _value(quantity, attr))
            for key, attr in (("minOrder", "min_order"), ("step", "step"), ("stepPriceMinor", "step_price_minor"),
                              ("stock", "stock"), ("unitName", "unit_name"))
        }
    return {**marker, "id": str(_value(item, "id", "") or ""), "name": str(_value(item, "name", "") or ""),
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
    chat_id = str(_value(message, "chat_id", "") or "").strip()
    # Don't route unresolved events or reply to a deal notice missing its deal metadata.
    if not chat_id or str(_value(message, "text", "") or "").strip() == "{{ITEM_SENT}}":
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
    return {"id": str(_value(message, "id", "") or ""), "chat_id": chat_id,
            "text": str(_value(message, "text", "") or ""), "author_id": author,
            "buyer_name": buyer_name, "buyer_username": username}


class ApiGate:
    """Общий для процесса лимитер запросов к Playerok.

    Не чаще одного запроса за min_interval секунд на ВСЕХ пользователей вместе. Слоты
    распределяются честно по «полосам» (арендаторам): внутри полосы действует приоритет
    тарифа, между полосами — round-robin, чтобы один продавец не вытеснял остальных.
    PRIORITY_STEP ограничивает обгон внутри полосы двадцатью слотами.
    """

    PRIORITY_STEP = 20

    def __init__(self, min_interval: float = 0.25, *, sleep=asyncio.sleep, monotonic=time.monotonic):
        self.min_interval = max(0.0, float(min_interval))
        self._sleep, self._monotonic = sleep, monotonic
        self._lanes: dict[object, list[tuple[int, int, asyncio.Future]]] = {}
        self._order: list[object] = []
        self._seq = itertools.count()
        self._next_at = 0.0
        self._runner: asyncio.Task | None = None

    @staticmethod
    def _lane_key(lane):
        return lane if lane is not None else "__default__"

    async def acquire(self, priority: int = 0, lane=None) -> None:
        if self.min_interval <= 0:
            return
        key = self._lane_key(lane)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        entry = (next(self._seq) - int(priority) * self.PRIORITY_STEP, id(future), future)
        heap = self._lanes.get(key)
        if heap is None:
            heap = []
            self._lanes[key] = heap
            self._order.append(key)
        heapq.heappush(heap, entry)
        if self._runner is None or self._runner.done():
            self._runner = asyncio.get_running_loop().create_task(self._run())
        await future

    def _pick_next(self):
        while self._order:
            key = self._order.pop(0)
            heap = self._lanes.get(key)
            if not heap:
                self._lanes.pop(key, None)
                continue
            chosen = None
            while heap:
                entry = heapq.heappop(heap)
                if not entry[2].done():
                    chosen = entry
                    break
            if chosen is None:
                self._lanes.pop(key, None)
                continue
            if heap:
                self._order.append(key)
            else:
                self._lanes.pop(key, None)
            return chosen[2]
        return None

    async def _run(self) -> None:
        while True:
            wait = self._next_at - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
            future = self._pick_next()
            if future is None:
                return
            future.set_result(None)
            self._next_at = self._monotonic() + self.min_interval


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
        lane: object | None = None,
    ):
        self._account, self._stack = account, stack
        self._gate, self.priority = gate, int(priority)     # priority = ранг тарифа; выставляет ConnectionManager
        self.lane = lane                                    # арендатор для честной очереди ApiGate (user_id)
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
        # deal_id -> (expires_at, full_deal): не повторять deals.get при повторном чтении истории.
        self._deal_detail_cache: dict[str, tuple[float, dict]] = {}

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
            await self._gate.acquire(self.priority, lane=self.lane if self.lane is not None else id(self))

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

    async def _api_call(self, method, *args, retry_on_rate_limit: bool = True,
                        _max_attempts: int | None = None, _before_mutation: Callable[[], None] | None = None,
                        _before_read: Callable[[], None] | None = None, **kwargs):
        """Единый retry/rate-limit слой; SDK retries отключены в фабрике.

        Повторяются только чтения: сетевой сбой, 5xx и один раз 429 после
        Retry-After. При 401 нужен новый ключ.
        Любая мутация выполняется ровно один раз — неопределённый результат
        нельзя повторять автоматически. Read-слот удерживается только на одну
        попытку, чтобы ретраи чтений не блокировали мутации.
        """
        if _before_mutation is not None and (retry_on_rate_limit or not callable(_before_mutation)):
            raise ValueError("invalid mutation guard")
        if _before_read is not None and (not retry_on_rate_limit or not callable(_before_read)):
            raise ValueError("invalid read guard")
        configured_attempts = self._read_retry_attempts if retry_on_rate_limit else 1
        max_attempts = configured_attempts if _max_attempts is None else max(1, int(_max_attempts))
        attempt = 0
        rate_limit_retry_used = False

        async def invoke(use_read_slot: bool):
            nonlocal attempt, max_attempts, rate_limit_retry_used
            while attempt < max_attempts:
                attempt += 1
                await self._reserve_api_slot()
                try:
                    if use_read_slot:
                        async with self._read_slots:
                            if _before_read is not None:
                                _before_read()
                            result = await method(*args, **kwargs)
                    else:
                        # All awaited admission (write/read locks and rate gate)
                        # is complete. Recheck revocable authorization here,
                        # immediately before dispatch to the SDK.
                        if _before_mutation is not None:
                            _before_mutation()
                        result = await method(*args, **kwargs)
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001

                    translated = _translate(error)
                    if isinstance(translated, ClientAuthError):
                        translated.source_client = self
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
            return await invoke(True)

        # Эксклюзивная мутация: дождаться всех чтений и не допустить параллельных записей.
        async with self._write_lock:
            acquired = 0
            try:
                for _ in range(3):
                    await self._read_slots.acquire()
                    acquired += 1
                return await invoke(False)
            finally:
                for _ in range(acquired):
                    self._read_slots.release()

    async def _safe_history_read(self, method, *args, **kwargs):
        """Ограниченный по времени безопасный повтор для истории/отзывов.

        Внешний слой делает не более двух одиночных попыток с общим бюджетом
        HISTORY_READ_BUDGET_SECONDS вместо двойного retry-цикла (до 8 попыток).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HISTORY_READ_BUDGET_SECONDS

        async def one_attempt():
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ClientTransientError("Playerok не ответил в отведённое время.")
            try:
                return await asyncio.wait_for(
                    self._api_call(method, *args, _max_attempts=1, **kwargs),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                raise ClientTransientError("Playerok не ответил в отведённое время.") from None

        try:
            return await one_attempt()
        except ClientForbidden:
            raise
        except ClientTransientError:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise
            await self._sleep(min(0.8, remaining))
            return await one_attempt()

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
        """Каталог игр через PlayerokAPI 0.6.1 games.search; legacy fallback оставлен."""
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
            # PlayerokAPI 0.6.1's REST Page wrapper does not populate total_count.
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
                    fallback_errors: list[ClientForbidden] = []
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
        # A client belongs to one credential. ConnectionManager verifies it
        # on connect and replaces the client on rotation. Cache only the ID.
        self._me_id = str(account_id)
        return self._me_id

    def verified_account_id(self) -> str | None:
        """Cached account identity; never fetch or infer an account on this path."""
        return getattr(self, "_me_id", None)

    async def _my_id(self) -> str:
        if getattr(self, "_me_id", None):
            return self._me_id
        self._me_id = _identifier(await self._api_call(self._account.get_me))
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
                        operation_name="MyItemsWithMetrics", _max_attempts=1,
                    )
                except (ClientForbidden, ClientRateLimited):
                    raise
                except (ClientTransientError, ClientValidationError):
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
                    "created_at", "approval_date", "description", "views_counter", "deals_counter", "quantity", "photo_url"
                ) if k in d})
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
            owner_id = str(_value(_value(raw, "user"), "id", "") or "")
            is_mine = _value(raw, "is_mine") is True
            if not ((owner_id and owner_id == me_id) or (not owner_id and is_mine)):
                raise ClientTransientError("Товар не принадлежит подключённому аккаунту.")
        except ClientTransientError:
            raise
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        if d is None:
            raise ClientTransientError("Товар не найден.")
        fields = ("id", "name", "price", "raw_price", "prev_price", "status", "created_at",
                  "approval_date", "description", "quantity", "views_counter", "deals_counter", "photo_url")
        result = {key: d[key] for key in fields if key in d}
        # SDK 0.6.1 also sets keep_in_sale=False when the field was omitted.
        source = _value(raw, "raw", raw)
        keep = _value(source, "keepInSale")
        if isinstance(keep, bool):
            result["keep_in_sale"] = keep
        return result

    async def get_public_item_summary(self, item_id: str, *, require_competitor: bool = False) -> dict[str, Any]:
        """Минимальные публичные поля товара конкурента; приватные данные и поля выдачи не читаются."""
        try:
            raw = await self._api_call(self._account.items.get, **_lookup(item_id))
            data = _item_dict(raw)
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        if data is None or not data.get("id"):
            raise ClientItemNotFound("Товар не найден.")
        if require_competitor:
            viewer = await self._my_id()
            seller = _identifier(_value(raw, "user"))
            lookup = _lookup(item_id)
            actual = _value(raw, "slug") if "slug" in lookup else data["id"]
            if (not viewer or not seller or viewer == seller or _value(raw, "is_mine")
                    or actual != item_id or data.get("status") != "APPROVED"
                    or _value(raw, "deleted_at")):
                raise ValueError("invalid_competitor")
        fields = ("id", "name", "price", "status", "created_at", "approval_date",
                  "views_counter", "deals_counter", "quantity")
        return {key: data[key] for key in fields if key in data}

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

    async def get_procurement_listing_observation(self, item_id: str, *, expected_account: str):
        """Current, own exact listing observation; no inferred product identity."""
        from playerok.procurement_identity import listing_observation

        if (not isinstance(item_id, str) or not _UUID_RE.fullmatch(item_id)
                or not expected_account or self.verified_account_id() != expected_account):
            raise ValueError("listing_connection_unverified")
        raw = await self._graphql(_PROCUREMENT_LISTING_QUERY, item_id, "ProcurementListingIdentity")
        if self.verified_account_id() != expected_account:
            raise ValueError("listing_connection_changed")
        return listing_observation(raw, expected_item=item_id, expected_account=expected_account)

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
            owner_id = str(_value(_value(raw, "user"), "id", "") or "")
            is_mine = _value(raw, "is_mine") is True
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

        if is_quantity_item(d):
            return {**d, "blockers": [QUANTITY_ITEM_NOTICE]}
        real_id = d["id"] or str(item_id)
        # The pinned Item query already selects all copy fields. Never combine a
        # complete response with a second, potentially different revision.
        payload = _value(raw, "raw", {})
        required = {"quantity", "attributes", "dataFields", "dataMask", "obtainingType", "approvalDate"}
        if isinstance(payload, dict) and payload.get("id") == real_id and required <= payload.keys():
            details = payload
        else:
            details = await self._graphql(_RECREATE_SNAPSHOT_DETAILS_QUERY, real_id, "RecreateItemSnapshotDetails")
            if details.get("id", real_id) != real_id:
                raise ClientTransientError("Playerok вернул другую карточку.")
        if is_quantity_item(details):
            return {**d, "quantity": details["quantity"], "blockers": [QUANTITY_ITEM_NOTICE]}
        # PlayerokAPI 0.6.1 нормализует отсутствующий `attributes` в `{}`.
        # Отличаем реально прочитанный пустой объект (у категории нет опций)
        # от отсутствующего в ответе поля — иначе валидные карточки нельзя копировать.
        raw_payload = raw if isinstance(raw, dict) else _value(raw, "raw", {})
        raw_payload = raw_payload if isinstance(raw_payload, dict) else {}
        raw_attributes_present = "attributes" in raw_payload
        raw_attributes = raw_payload.get("attributes") if raw_attributes_present else _value(raw, "attributes")
        details_attributes_present = "attributes" in details
        details_attributes = details.get("attributes")
        # У Playerok для категорий без характеристик поле может приходить как null,
        # а PlayerokAPI 0.6.1 нормализует его в {}. Явный null — это прочитанное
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

        # В 0.6.1 Item.data_fields уже содержит разобранные ItemDataField.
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
        if is_masked: blockers.append("Playerok скрыл данные для выдачи товара")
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

    # Правила продажи: https://playerok.com/terms-of-sale
    # Новый удалённый черновик также является созданием товара, а не локальным шаблоном.
    async def create_recreated_item(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Запрещённая правилами Playerok запись; не выполняет даже предварительных чтений."""
        raise ClientValidationError(
            "Playerok: правила запрещают программное создание новой карточки при копировании. "
            "Выполните операцию вручную в Playerok."
        )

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
            owner_id = str(_value(_value(raw, "user"), "id", "") or "")
            is_mine = _value(raw, "is_mine") is True
            if not ((owner_id and owner_id == me_id) or (not owner_id and is_mine)):
                raise ClientTransientError("Товар не принадлежит подключённому аккаунту.")
            current = _item_dict(raw) or {}
            if "price" in changes:
                require_standard_item(current)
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
        return {k: result[k] for k in ("id", "name", "price", "status", "quantity") if k in result}

    async def _free_relist_status(self, item_id: str) -> str | None:
        item = await self.get_item(item_id)
        require_standard_item(item)
        if (not item_id or item.get("id") != item_id or item.get("status") != "EXPIRED"
                or item.get("keep_in_sale") is not False):
            return None
        try:
            price = Decimal(str(item.get("price")))
            if not price.is_finite() or price <= 0 or Decimal(str(float(price))) != price:
                return None
        except (InvalidOperation, ValueError, OverflowError):
            return None
        statuses = await self._api_call(self._account.items.priority_statuses, float(price), item_id=item_id)
        # The SDK defaults missing/malformed prices to zero, including in is_free.
        # Only a unique DEFAULT with an explicit zero in the response is admissible.
        defaults = [st for st in statuses or [] if _enum(_value(st, "type")) == "DEFAULT"]
        if len(defaults) != 1:
            return None
        status = defaults[0]
        status_id = _value(status, "id")
        if (not isinstance(status_id, str) or not status_id.strip() or status_id.strip() != status_id
                or sum(_value(st, "id") == status_id for st in statuses) != 1
                or _value(status, "is_free") is not True):
            return None
        amount = _value(_value(status, "raw", status), "price")
        if not re.fullmatch(r"0(?:[.]0+)?", str(amount)):
            return None
        return status_id

    async def free_priority_status(self, item_id: str, price) -> str | None:
        """Use the current owned item price, never the caller's cached price."""
        try:
            return await self._free_relist_status(item_id)
        except Exception as error:
            raise _translate(error) from None

    async def publish_item(self, item_id: str, priority_status_id: str, *, keep_in_sale: bool = False) -> None:
        """Only relist an existing expired item. Never enable recurring charges."""
        if keep_in_sale is not False:
            raise ClientValidationError("Включение keepInSale недоступно. Проверьте настройки в Playerok.")
        if not isinstance(priority_status_id, str) or not priority_status_id.strip():
            raise ClientValidationError("Не указан тариф публикации.")
        try:
            # Recheck immediately before the single write, even after a free preview.
            free_id = await self._free_relist_status(item_id)
            if free_id is None or priority_status_id != free_id:
                raise ClientValidationError(
                    "Бесплатное перевыставление не подтверждено. Проверьте карточку, тариф и keepInSale в Playerok."
                )
            await self._api_call(
                self._account.items.publish, item_id,
                priority_statuses=[free_id], retry_on_rate_limit=False,
            )
        except Exception as error:
            raise _translate(error) from None

    async def list_my_deals(self, cursor: str | None = None, first: int = 20) -> dict:
        """История исходящих сделок с updatedAt для корректного учёта возвратов."""
        deals_api = getattr(self._account, "deals", None)
        graphql = getattr(self._account, "graphql", None) or getattr(deals_api, "_graphql", None)
        execute = getattr(graphql, "execute", None)
        safe_first = max(1, min(int(first), 24))
        if callable(execute):
            seller_id = await self._my_id()
            if not seller_id:
                raise ClientTransientError("Не удалось определить продавца.")
        try:
            if callable(execute):
                response = await self._api_call(
                    execute,
                    _DEALS_WITH_UPDATED_AT_QUERY,
                    {"filter": {"direction": "OUT", "userId": seller_id},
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
                return await self._deals_from_chats(cursor, safe_first)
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
                "end_cursor": str(end_cursor) if end_cursor else None, "total": total,
                "page_count": len(raw_deals)}

    async def _enrich_deal_page(self, candidates: list[tuple[dict, Any]]) -> list[dict]:
        """Обогащает одну страницу сделок ограниченным параллелизмом и бюджетом запросов."""
        semaphore = asyncio.Semaphore(3)
        budget = MAX_DEAL_DETAIL_ENRICH_PER_PAGE
        budget_lock = asyncio.Lock()

        async def enrich(deal: dict, raw: Any) -> dict:
            nonlocal budget
            if not self._needs_deal_details(deal):
                return deal
            cached = self._cached_deal_details(deal.get("id"))
            if cached is not None:
                self._apply_deal_details(deal, cached, raw)
                return deal
            async with budget_lock:
                if budget <= 0:
                    # Неполные поля остаются неизвестными (None), без N+1 по всей странице.
                    return deal
                budget -= 1
            async with semaphore:
                return await self._enrich_deal_details(deal, raw)

        return await asyncio.gather(*(enrich(deal, raw) for deal, raw in candidates))

    @staticmethod
    def _needs_deal_details(deal: dict) -> bool:
        return (
            deal.get("item_price") is None or not deal.get("item_name") or not deal.get("item_id")
            or (deal.get("status") == "CONFIRMED" and not deal.get("completed_at"))
            or (deal.get("status") == "FAILED" and not deal.get("cancel_at"))
            or (deal.get("status") == "ROLLED_BACK" and not deal.get("refund_at"))
        )

    def _cached_deal_details(self, deal_id: Any) -> dict | None:
        key = str(deal_id or "")
        if not key:
            return None
        entry = self._deal_detail_cache.get(key)
        if entry is None:
            return None
        expires_at, full = entry
        if self._monotonic() >= expires_at:
            self._deal_detail_cache.pop(key, None)
            return None
        return full

    def _remember_deal_details(self, deal_id: Any, full: Any) -> None:
        key = str(deal_id or "")
        if not key or not isinstance(full, dict):
            return
        if len(self._deal_detail_cache) >= DEAL_DETAIL_CACHE_SIZE:
            oldest = min(self._deal_detail_cache, key=lambda k: self._deal_detail_cache[k][0])
            self._deal_detail_cache.pop(oldest, None)
        self._deal_detail_cache[key] = (self._monotonic() + DEAL_DETAIL_CACHE_TTL, dict(full))

    @staticmethod
    def _apply_deal_details(deal: dict, full: dict, raw: Any = None) -> dict:
        if (full.get("id") != deal.get("id") or full.get("direction") != "OUT"
                or (deal.get("item_id") and full.get("item_id") and deal["item_id"] != full["item_id"])):
            deal.pop("confirmed_at", None)
        elif full.get("completed_at"):
            deal["confirmed_at"] = full.get("confirmed_at")
        for field in ("quantity", "completed_at", "created_at", "refund_at", "cancel_at", "item_name", "item_id"):
            value = full.get(field)
            if value not in (None, ""):
                deal[field] = value
        # The price/fee are a pair. Do not replace verified gross with a
        # net-only detail response or combine amounts from different responses.
        if full.get("item_price") is not None and (
                full.get("transaction_fee") is not None or
                (deal.get("transaction_fee") is None and
                 (deal.get("amount_basis") != "net" or full.get("amount_basis") == "net"))):
            deal["item_price"] = full["item_price"]
            deal["amount_basis"] = full.get("amount_basis")
            if full.get("transaction_fee") is not None:
                deal["transaction_fee"] = full["transaction_fee"]
        deal["chat_id"] = deal.get("chat_id") or full.get("chat_id") or ""
        # SDK 0.6.1 DealQuantity.total is the fixed purchase total in RUB.
        # The SDK defaults missing totals to zero, so zero alone is not evidence of a price.
        total_minor = (deal.get("quantity") or {}).get("totalMinor")
        if deal.get("item_price") is None and type(total_minor) is int and 0 < total_minor < 2**63:
            deal["item_price"] = total_minor / 100
        if raw is not None:
            raw_updated = _utc_iso(_value(raw, "updated_at") or _value(raw, "updatedAt"))
            if deal.get("status") == "CONFIRMED" and not deal.get("completed_at"):
                deal["completed_at"] = raw_updated
            elif deal.get("status") == "ROLLED_BACK" and not deal.get("refund_at"):
                deal["refund_at"] = raw_updated
        return deal

    async def _enrich_deal_details(self, deal: dict, raw: Any = None) -> dict:
        """Добирает отсутствующие цену/название/дату события через deals.get, не угадывая поля."""
        if not self._needs_deal_details(deal):
            return deal
        cached = self._cached_deal_details(deal.get("id"))
        if cached is not None:
            return self._apply_deal_details(deal, cached, raw)
        full = None
        try:
            full = await self.get_deal(deal["id"])
            self._remember_deal_details(deal.get("id"), full)
        except (ClientAuthError, ClientRateLimited):
            raise
        except (ClientForbidden, ClientTransientError):
            # Дополнительная карточка закрыта: оставляем недостающие данные неизвестными.
            pass
        if full:
            self._apply_deal_details(deal, full, raw)
            return deal
        # Fallback по доступным полям, если deals.get не дал полной карточки.
        total_minor = (deal.get("quantity") or {}).get("totalMinor")
        if deal.get("item_price") is None and type(total_minor) is int and 0 < total_minor < 2**63:
            deal["item_price"] = total_minor / 100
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
        return {"items": items, "has_next": chats["has_next"], "end_cursor": chats["end_cursor"],
                "total": None, "history_source": "chats"}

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

    async def get_procurement_paid_evidence_availability(self, deal_id: str, *, expected_item: str | None, expected_account: str,
                                                         before_read: Callable[[], None] | None = None):
        """Inspect own outgoing deal's documented projection; no invented fields."""
        from dataclasses import replace
        from playerok.payment_evidence import (paid_evidence_availability,with_item_sale,
                                              with_transaction_detail,with_listing_owner,explicit_item_owner_conflict,ITEM_SALE_PAGE_LIMIT)

        if (not isinstance(deal_id,str) or not _UUID_RE.fullmatch(deal_id)
                or (expected_item is not None and (not isinstance(expected_item,str) or not _UUID_RE.fullmatch(expected_item)))
                or not expected_account or self.verified_account_id()!=expected_account):
            raise ValueError("paid_evidence_scope")
        graphql=getattr(self._account,"graphql",None) or getattr(getattr(self._account,"deals",None),"_graphql",None)
        execute=getattr(graphql,"execute",None)
        if not callable(execute):
            raise ValueError("paid_evidence_unavailable")
        # Keep enough of the outer 15s diagnostic budget for the optional sale lookup.
        result=await asyncio.wait_for(self._api_call(execute,_PROCUREMENT_DEAL_EVIDENCE_QUERY,{"id":deal_id},
                                    operation_name="Deal",auth=True,_before_read=before_read,_max_attempts=1),timeout=10)
        raw=result.get("deal") if isinstance(result,dict) else None
        item=raw.get("item") if isinstance(raw,dict) else None
        if (self.verified_account_id()!=expected_account or not isinstance(raw,dict)
                or raw.get("id")!=deal_id or raw.get("direction")!="OUT"
                or not isinstance(item,dict) or item.get("__typename")!="MyItem"
                or not isinstance(item.get("id"),str) or not _UUID_RE.fullmatch(item["id"])
                or (expected_item is not None and item["id"]!=expected_item)
                or explicit_item_owner_conflict(item,expected_account)):
            raise ValueError("paid_evidence_scope")
        resolved_item=item["id"]  # only from this authenticated own MyItem
        report=paid_evidence_availability(raw,expected_deal=deal_id,expected_item=resolved_item,expected_account=expected_account)
        # Bounded parallel optional documented reads. Keep the primary report if
        # either is temporarily unavailable; authorization failures abort all.
        # Direct documented SDK REST transport: one page only, without SDK collect()
        # silently requesting additional pages to reach a target row count.
        sales=getattr(getattr(self._account,"rest",None),"get",None)
        tx_read=getattr(getattr(self._account,"transactions",None),"get",None)
        tx=raw.get("transaction")
        tx_id=tx.get("id") if type(tx) is dict else None
        async def optional(method,*args,_timeout=3,**kwargs):
            try:
                return await asyncio.wait_for(self._api_call(method,*args,_max_attempts=1,
                    _before_read=before_read,**kwargs),timeout=_timeout),None
            except ClientForbidden:
                return None,"forbidden"
            except ClientRateLimited:
                return None,"rate_limited"
            except (ClientTransientError,ClientValidationError,TimeoutError):
                return None,"unavailable"
        async def optional_sales():
            from PlayerokAPI.common.endpoints import Service
            started=False
            async def read():
                nonlocal started
                started=True
                return await sales(Service.BFF,"/item/{id}/deals",path_params={"id":resolved_item},
                    params={"status":report.deal_status.lower(),"limit":ITEM_SALE_PAGE_LIMIT,"cursor":None},auth=True)
            try:
                return await asyncio.wait_for(self._api_call(read,_max_attempts=1,
                    _before_read=before_read),timeout=3),None
            except ClientForbidden:
                return None,"forbidden"
            except ClientRateLimited:
                return None,"rate_limited"
            except ClientValidationError:
                return None,"rejected"
            except TimeoutError:
                return None,"read_timeout" if started else "admission_timeout"
            except ClientTransientError:
                return None,"unavailable"
        tasks={}
        if report.exact_own_out and report.deal_status in ("PAID","SENT","CONFIRMED") and report.has_explicit_single_quantity:
            if callable(sales):
                tasks["sale"]=asyncio.create_task(optional_sales())
            if callable(tx_read) and isinstance(tx_id,str) and _UUID_RE.fullmatch(tx_id) and report.has_transaction_operation_sell:
                tasks["transaction"]=asyncio.create_task(optional(tx_read,tx_id))
        # Use only the exact item from the verified outgoing deal. Check the
        # SDK exposes Item GET; request just its documented owner fields, not
        # the full listing or private delivery data.
        if (report.exact_own_out and not report.has_explicit_seller_id
                and callable(getattr(getattr(self._account,"items",None),"get",None))):
            tasks["listing"]=asyncio.create_task(optional(execute,_PROCUREMENT_ITEM_OWNER_QUERY,
                {"id":resolved_item},operation_name="Item",auth=True,_timeout=4))
        if tasks:
            try:
                await asyncio.gather(*tasks.values())
                if self.verified_account_id()!=expected_account:
                    raise ValueError("paid_evidence_scope")
                if "sale" in tasks:
                    page,probe=tasks["sale"].result()
                    report=(replace(report,item_sale_probe=probe) if probe else
                            with_item_sale(report,page,raw,expected_deal=deal_id))
                if "transaction" in tasks:
                    detail,probe=tasks["transaction"].result()
                    report=(replace(report,transaction_detail_probe=probe) if probe else
                            with_transaction_detail(report,detail,raw,expected_account=expected_account))
                if "listing" in tasks:
                    detail,probe=tasks["listing"].result()
                    report=(replace(report,listing_owner_probe=probe) if probe else
                            with_listing_owner(report,detail,expected_item=resolved_item,expected_account=expected_account))
            finally:
                for task in tasks.values():
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks.values(),return_exceptions=True)
        return report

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
        # PlayerokAPI 0.6.1 использует viewer.get_user(user_id=...), старые сборки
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
            page = await self._api_call(self._account.deals.problem_types, finished=finished)
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None
        raw_rows = page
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
        method = getattr(self._account.deals, "report_problem", None)
        if not callable(method):
            raise ClientValidationError("Текущая версия Playerok SDK не поддерживает обращения по сделкам.")
        try:
            updated = await self._api_call(
                method, deal_id, problem_type_id, description, retry_on_rate_limit=False,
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
            single = getattr(chat, "active_deal", None) or getattr(chat, "deal", None)
            if single is not None and single not in deals:
                deals.append(single)
            raw_messages = _value(chat, "messages", None)
            if raw_messages is None:
                raw_messages = _value(chat, "items", None)
            if raw_messages is None and callable(getattr(chats_api, "messages", None)):
                page = await self._api_call(chats_api.messages, str(chat_id), limit=30)
                raw_messages = page.items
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
                        **({"system_message": True} if _chat_platform_message(raw_message) else {}),
                    })
            return {
                "id": str(getattr(chat, "id", "") or ""),
                **({"chat_type": kind} if (kind := _chat_type(chat)) else {}),
                "user_ids": [str(getattr(user, "id", "") or "") for user in
                             (getattr(chat, "participants", None) or getattr(chat, "users", None) or [])],
                "deal_ids": [str(getattr(deal, "id", deal) or "") for deal in deals],
                "messages": messages, "messages_available": isinstance(raw_messages, (list, tuple)),
                "texting_allowed": (_value(chat, "raw").get("isTextingAllowed")
                                    if isinstance(_value(chat, "raw"), dict) else _value(chat, "is_texting_allowed")),
            }
        except ClientError:
            raise
        except Exception as error:  # noqa: BLE001
            raise _translate(error) from None

    @staticmethod
    def _chat_observation_time(value: Any) -> str | None:
        # Require actual explicit-offset timestamp, not a defaulted or inferred date.
        if not isinstance(value,str) or len(value)>40 or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})",value
        ):
            return None
        try:
            parsed=datetime.fromisoformat(value.replace("Z","+00:00"))
            return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00","Z")
        except (ValueError,OverflowError):
            return None

    async def list_chat_observation_page(self, first: int = 20) -> dict:
        """Exactly one minimal read, never starts recovery, marks read or sends."""
        if type(first) is not int or not 1<=first<=24:
            raise ClientValidationError("Некорректный размер страницы.")
        owner=self.verified_account_id()
        if not isinstance(owner,str) or not owner.strip() or owner!=owner.strip():
            raise ClientAuthError("Не подтверждён аккаунт.")
        chats_api=getattr(self._account,"chats",None)
        graphql=getattr(self._account,"graphql",None) or getattr(chats_api,"_graphql",None)
        execute=getattr(graphql,"execute",None)
        if not callable(execute):
            raise ClientTransientError("Ограниченный просмотр чатов недоступен.")
        try:
            data=await self._api_call(execute,_CHAT_OBSERVATION_PAGE,
                {"pagination":{"first":first},"filter":{}},operation_name="Chats",auth=True,_max_attempts=1)
        except ClientError:
            raise
        except Exception as error:
            raise _translate(error) from None
        if self.verified_account_id()!=owner:
            raise ClientAuthError("Аккаунт изменился.")
        page=data.get("chats") if isinstance(data,dict) else None
        edges=page.get("edges") if isinstance(page,dict) else None
        if not isinstance(edges,list) or len(edges)>first:
            raise ClientTransientError("Некорректная страница чатов.")
        page_info=page.get("pageInfo")
        more=page_info.get("hasNextPage") if isinstance(page_info,dict) else None
        if type(more) is not bool:
            more=None
        nodes=[edge.get("node") if isinstance(edge,dict) else None for edge in edges]
        counts={}
        for node in nodes:
            chat_id=node.get("id") if isinstance(node,dict) else None
            if isinstance(chat_id,str) and _CHAT_UUID.fullmatch(chat_id):
                counts[chat_id]=counts.get(chat_id,0)+1
        items=[]
        for node in nodes:
            if not isinstance(node,dict):
                continue
            chat_id=node.get("id")
            if not isinstance(chat_id,str) or counts.get(chat_id)!=1:
                continue
            participants=node.get("participants")
            if (not isinstance(participants,list) or not 1<=len(participants)<=64
                    or not any(isinstance(p,dict) and p.get("id")==owner for p in participants)):
                continue
            unread=node.get("unreadMessagesCounter")
            if type(unread) is not int or not 0<=unread<=100000:
                unread=None
            last=node.get("lastMessage")
            timestamp=self._chat_observation_time(last.get("createdAt")) if isinstance(last,dict) else None
            # Do not request or project nested deal history: the child list has
            # no proven bound. Ignore any extra response fields defensively.
            items.append({"id":chat_id,"unread":unread,"last_message_at":timestamp})
        return {"items":items,"loaded_count":len(edges),"excluded_count":len(edges)-len(items),
                "has_next":more,"coverage":"first_page_only"}

    async def list_chats(self, cursor: str | None = None, first: int = 20) -> dict:
        """Страница чатов через документированный PlayerokAPI 0.6.1 chats.search."""
        try:
            page = await self._api_call(self._account.chats.search, first=first, after=cursor)
        except ClientError:
            raise
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        raw_chats = getattr(page, "items", getattr(page, "chats", None))
        if not isinstance(raw_chats, list):
            raise ClientTransientError("Playerok вернул некорректную страницу чатов.")
        items = []
        for chat in raw_chats:
            deals = list(getattr(chat, "deals", None) or [])
            single = getattr(chat, "active_deal", None) or getattr(chat, "deal", None)
            if single is not None and single not in deals:
                deals.append(single)
            items.append({"id": str(getattr(chat, "id", "") or ""),
                          **({"chat_type": kind} if (kind := _chat_type(chat)) else {}),
                          "user_ids": [str(getattr(u, "id", "") or "") for u in
                                       (getattr(chat, "participants", None) or getattr(chat, "users", None) or [])],
                          "deal_ids": [str(getattr(d, "id", d) or "") for d in deals],
                          "unread": _unread_count(chat, "unreadMessagesCounter", "unread_messages_counter")})
        end = getattr(page, "end_cursor", None)
        return {"items": items, "has_next": bool(getattr(page, "has_next_page", False)), "end_cursor": end and str(end)}

    async def count_unread_chats(self) -> int:
        """Число непрочитанных чатов или -1, если получен сокращённый viewer."""
        try:
            me = await self._api_call(self._account.get_me)
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None
        count = _unread_count(me, "unreadChatsCounter", "unread_chats_counter")
        return count if count is not None else -1

    async def mark_chat_read(self, chat_id: str) -> bool:
        """Засчитываем только подтверждённый ноль для запрошенного чата."""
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
        left = _unread_count(chat, "unreadMessagesCounter", "unread_messages_counter")
        return _value(chat, "id", chat_id) == chat_id and left == 0

    async def mark_all_chats_read(self, limit: int = 50) -> dict:
        """Отмечает прочитанными до `limit` чатов с unread > 0. Остановка при 429/потере доступа.
        Возвращает {"marked", "failed", "unread_left"}; повторный вызов безопасен (операция идемпотентна)."""
        limit = max(1, min(int(limit), 200))
        marked = failed = 0
        cursor: str | None = None
        cursors = set()
        attempted = set()
        while marked + failed < limit:
            page = await self.list_chats(cursor, first=20)
            for chat in page["items"]:
                if not chat.get("unread") or not chat.get("id") or chat["id"] in attempted:
                    continue
                if marked + failed >= limit:
                    break
                attempted.add(chat["id"])
                try:
                    if await self.mark_chat_read(chat["id"]):
                        marked += 1
                    else:
                        failed += 1
                except (ClientRateLimited, ClientAuthError, ClientForbidden):
                    raise
                except ClientError:
                    failed += 1
            if not page["has_next"] or not page["end_cursor"]:
                break
            cursor = page["end_cursor"]
            if cursor in cursors:
                raise ClientTransientError("Playerok повторил страницу чатов.")
            cursors.add(cursor)
        try:
            left = await self.count_unread_chats()
        except (ClientRateLimited, ClientAuthError, ClientForbidden):
            raise
        except ClientError:
            left = -1
        return {"marked": marked, "failed": failed, "unread_left": left}

    async def send_message(self, chat_id: str, text: str, *, before_send: Callable[[], None] | None = None) -> None:
        """Отправка через chats.send; опциональная проверка после ожидания слота."""
        try:
            if before_send is None:
                await self._api_call(self._account.chats.send, chat_id, text, retry_on_rate_limit=False)
            else:
                await self._api_call(self._account.chats.send, chat_id, text, retry_on_rate_limit=False,
                                     _before_mutation=before_send)
        except Exception as error:   # noqa: BLE001
            raise _translate(error) from None

    async def create_item(self, payload: dict[str, Any]) -> dict:
        """Запрещённая правилами Playerok запись; не выполняет даже предварительных чтений."""
        raise ClientValidationError(
            "Playerok: правила запрещают программное создание новой карточки, включая черновик. "
            "Выполните операцию вручную в Playerok."
        )

    async def remove_item(self, item_id: str, expected_status: str | None = None) -> bool:
        """Запрещённая правилами Playerok запись; не выполняет даже предварительных чтений."""
        raise ClientValidationError(
            "Playerok: правила запрещают программное удаление карточки. "
            "Выполните операцию вручную в Playerok."
        )

    async def mark_deal_sent(self, deal_id: str) -> dict:
        """Фиксирует отправку товара продавцом только для свежей оплаченной исходящей сделки."""
        try:
            deal = await self.get_deal(deal_id)
            if deal.get("quantity") is not None:
                raise ClientTransientError("Количественная сделка требует ручной проверки.")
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
            try:
                fresh = await self.get_deal(deal_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                raise ClientTransientError("Запрос отправки товара принят, итог сверки неизвестен.") from None
            if fresh.get("direction") == "OUT" and fresh.get("status") == "SENT":
                return fresh
            raise ClientTransientError("Playerok не подтвердил перевод сделки в SENT.")
        except ClientTransientError:
            raise
        except Exception as error:  # noqa: BLE001 — запрос мутации не повторяем автоматически
            raise _translate(error) from None

    async def confirm_deal(self, deal_id: str, *, manual: bool = False) -> dict:
        """Подтверждает только свежую исходящую сделку в статусе SENT."""
        try:
            deal = await self.get_deal(deal_id)
            if not manual and deal.get("quantity") is not None:
                raise ClientTransientError("Количественная сделка требует ручной проверки.")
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
            try:
                fresh = await self.get_deal(deal_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                raise ClientTransientError("Запрос возврата отправлен, результат проверки неизвестен.") from None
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
        # Short viewer responses supply only id/username. Read the retained
        # payload first: SDK defaults would invent zero counts and false flags.
        sources = (raw_payload if isinstance(raw_payload, dict) else raw,
                   profile_payload if isinstance(profile_payload, dict) else profile)
        for name in fields:
            parts = name.split("_")
            camel = parts[0] + "".join(part.title() for part in parts[1:])
            value = first_value(sources, (camel, name))
            if name.startswith(("is_", "has_", "can_")) and name != "is_blocked_for" and not isinstance(value, bool):
                continue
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

        rating = first_value(sources, ("rating",))
        reviews_count = first_value(
            sources,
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
        for flag in phone_flags:
            if flag is not None:
                result["has_confirmed_phone_number"] = flag
                break
        # Identity presence alone says nothing about verification. Never
        # expose displayName, remoteId or an unmasked number.
        if any(_enum(_value(identity, "provider")) == "PHONE"
               and not _value(identity, "deleted_at") and not _value(identity, "deletedAt")
               for identity in identities):
            result["phone_linked"] = True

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
        """0.6.1 uses testimonials.search filtered by the current viewer."""
        seller_id = None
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
                    seller_id = await self._my_id()
                    if not seller_id:
                        raise ClientTransientError("Playerok не вернул ID текущего аккаунта для резервного поиска отзывов.")
                    page = await self._safe_history_read(search, filter={"userId": seller_id}, first=safe_first, after=cursor)
            elif callable(search):
                seller_id = await self._my_id()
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
            recipient = _identifier(_value(review, "user"))
            if seller_id and recipient and recipient != seller_id:
                continue
            creator = _value(review, "creator", None)
            status = _enum(_value(review, "status", ""))
            if status != "APPROVED" and (status or isinstance(_value(review, "raw"), dict)):
                # Keep a tombstone so an older approved review stops counting.
                rows.append({"id": str(_value(review, "id") or "")[:128],
                             "status": status or "UNKNOWN", "rating": None, "text": ""})
                continue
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
        # 0.6.1 признак следующей страницы находится в TransactionPageInfo.
        if not end_cursor:
            has_next = False
        return {"items": rows, "has_next": bool(has_next),
                "end_cursor": str(end_cursor) if end_cursor else None, "total": total}

    async def list_transactions(self, cursor: str | None = None, first: int = 24) -> dict[str, Any]:
        """История собственного кошелька через SDK."""
        safe_first = max(1, min(int(first), 24))
        legacy = getattr(self._account, "get_transactions", None)
        search = getattr(getattr(self._account, "transactions", None), "search", None)

        async def read_search() -> dict[str, Any]:
            get_me = getattr(self._account, "get_me", None)
            if callable(get_me):
                seller_id = await self._my_id()
            else:
                seller_id = str(_value(self._account, "id", "") or "").strip()
            if not seller_id:
                raise ClientTransientError(
                    "Playerok не вернул ID текущего аккаунта для истории кошелька."
                )
            return await self._safe_history_read(
                search, filter={"userId": seller_id}, first=safe_first, after=cursor
            )

        try:
            if callable(legacy):
                page = await self._safe_history_read(legacy, count=safe_first, after_cursor=cursor)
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
            payload = _value(transaction, "raw")
            amounts = payload if isinstance(payload, dict) else transaction
            value_raw = _value(amounts, "value")
            fee_raw = _value(amounts, "fee")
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
        can_continue = bool(has_next and rows and isinstance(end_cursor, str)
                            and end_cursor.strip() and len(end_cursor) <= 512 and end_cursor != cursor)
        return {"items": rows, "has_next": can_continue, "incomplete": bool(has_next and not can_continue),
                "end_cursor": str(end_cursor) if end_cursor else None, "total": total}

    async def get_item_testimonial_stats(self, item_id: str) -> dict[str, Any]:
        """0.6.1 has no marketplace item aggregate. Local matches belong to UserScope."""
        return {"available": False, "reviews_count": None, "rating": None}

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
                "purchase_available": False, "note": PROMOTION_NOTICE}

    async def purchase_promotion(self, item_id: str, priority_status_id: str) -> dict[str, Any]:
        """An item status cannot prove the debit or enforce an agreed price."""
        item_id = str(item_id or "").strip()
        priority_status_id = str(priority_status_id or "").strip()
        if (not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id)
                or not priority_status_id or len(priority_status_id) > 128
                or any(ch.isspace() for ch in priority_status_id)):
            raise ClientValidationError("Некорректная карточка или тариф продвижения.")
        raise ClientValidationError(PROMOTION_NOTICE)

    async def send_message_with_image(self, chat_id: str, image_bytes: bytes, text: str | None = None) -> None:
        """Отправляет изображение через chats.send без повторов."""
        if not isinstance(image_bytes, bytes) or not image_bytes or len(image_bytes) > 4 * 1024 * 1024:
            raise ClientValidationError("Размер изображения должен быть до 4 МБ.")
        from PlayerokAPI.transport import Upload
        try:
            png = image_bytes.startswith(b"\x89PNG")
            webp = image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP"
            ext, mime = ("webp", "image/webp") if webp else ("png", "image/png") if png else ("jpg", "image/jpeg")
            image = Upload(image_bytes, f"image.{ext}", mime)
            await self._api_call(self._account.chats.send, str(chat_id), text=str(text or "").strip() or None,
                                 images=[image], retry_on_rate_limit=False)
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
                except (ClientAuthError, ClientForbidden, ClientRateLimited):
                    raise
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
            stamp = {"ROLLED_BACK": "refund_at", "FAILED": "cancel_at"}.get(deal.get("status"))
            if stamp and not deal.get(stamp):
                # PlayerokAPI 0.6.1's DEAL_UPDATED subscription omits updatedAt.
                try:
                    fresh = await self.get_deal(deal["id"])
                except (ClientForbidden, ClientRateLimited, ClientTransientError):
                    fresh = None
                if fresh and fresh.get(stamp):
                    deal[stamp] = fresh[stamp]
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
        self._me_id = None
        await self._stack.aclose()


class PlayerokClientFactory:
    def __init__(self, *, min_request_interval: float = 0.0, read_retry_attempts: int = 1, gate: ApiGate | None = None):
        self.gate = gate
        self.min_request_interval = max(0.0, float(min_request_interval))
        self.read_retry_attempts = max(1, int(read_retry_attempts))

    async def create(self, credentials: str) -> PlayerokClient:
        from PlayerokAPI import Account

        from playerok.auth import api_key_from_secret

        key = api_key_from_secret(credentials)
        stack = contextlib.AsyncExitStack()
        try:
            account = await stack.enter_async_context(
                Account(api_key=key, retries=0, rate_limit=None)
            )
            if account.api_key != key:
                raise ClientAuthError("Клиент использует другой ключ.")
            account.http.client.follow_redirects = False
            if hasattr(account, "ws"):
                from playerok.auth import secure_subscriptions
                secure_subscriptions(account)
        except BaseException as error:
            await stack.aclose()
            if isinstance(error, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
                raise
            raise _translate(error) from None
        return PlayerokClient(account, stack, min_request_interval=self.min_request_interval,
                              read_retry_attempts=self.read_retry_attempts, gate=self.gate)
