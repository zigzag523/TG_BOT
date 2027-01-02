"""Bounded account catalogue reads, no comparison authority or purchase.

https://foxreload.com/ru/docs/api documents GET /api/categories/ and
/api/products/?category_id_or_slug=... . Page schema uses existing adapter.
Only selected categories from the current list may be read; no game allowlist.
"""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import asyncio
import json
import re

from core.permissions import AccessDenied, Feature
from core.secret_store import SecretStoreError
from modules.plugin_manager import FoxReloadClient, PluginError

ID = re.compile(r"[A-Za-z0-9._-]{1,120}\Z")
PAGE_SIZE = 20


def _id(value):
    return isinstance(value, str) and ID.fullmatch(value) and ".." not in value


def _title(value):
    return isinstance(value, str) and 0 < len(value) <= 180 and value.strip() and value.isprintable()


def _scope(ctx, shop):
    cid = ctx.scope.connection_id
    store = ctx.scope.get_connection(cid) if cid is not None else None
    connection = ctx.scope.get_plugin_connection("foxreload_rest")
    if (ctx.team_role is not None or Feature.PLUGINS not in ctx.enabled_features
            or ctx.scope.user_id != ctx.user_id or not store or str(cid) != shop
            or store.user_id != ctx.user_id or store.status != "active"
            or not store.playerok_account_id or not store.credentials_ref
            or not connection or connection.get("status") != "active" or not connection.get("secret_ref")):
        raise AccessDenied("connection_scope", "Выберите подтверждённый магазин и подключите FoxReload.")
    return (ctx.telegram_id, ctx.user_id, cid, store.playerok_account_id, store.credentials_ref,
            connection["secret_ref"])


def _product(row, observed):
    if not _id(row.get("id")) or not _title(row.get("name")):
        return None
    raw = row.get("price")
    price = None
    if type(raw) in (str, int, float) and len(str(raw)) <= 32 and row.get("currency") == "RUB":
        try:
            value = Decimal(str(raw))
            if value.is_finite() and 0 < value <= 10**12 and value.as_tuple().exponent >= -6:
                price = format(value, "f")
        except InvalidOperation:
            pass
    qty = row.get("quantity")
    stock = qty if type(qty) is int and 0 <= qty <= 9007199254740991 else None
    return dict(product_id=row["id"], title=row["name"], supplier_price_rub=price,
                currency="RUB" if price is not None else None, stock=stock,
                reported_availability=stock > 0 if stock is not None else None, region=None,
                face_amount=None, face_currency=None, fulfillment=None, observed_at=observed,
                price_basis="account_reference", can_submit=False)


async def browse_foxreload_products(ctx, secrets, *, shop, reauthorize, category_id=None,
                                    category_cursor=None, product_cursor=None,
                                    client_factory=FoxReloadClient, clock=lambda: datetime.now(timezone.utc)):
    if not isinstance(shop, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", shop) or (
            category_id is not None and not _id(category_id)):
        raise ValueError("Некорректные параметры каталога FoxReload.")
    for cursor in (category_cursor, product_cursor):
        if cursor is not None and (not isinstance(cursor, str) or not 0 < len(cursor) <= 512 or not cursor.isprintable()):
            raise ValueError("Некорректный курсор FoxReload.")
    if product_cursor is not None and category_id is None:
        raise ValueError("Сначала выберите категорию.")
    identity = _scope(ctx, shop)
    key = None

    def guard():
        if _scope(reauthorize(), shop) != identity or (key is not None and secrets.get(identity[-1], ctx.user_id) != key):
            raise AccessDenied("connection_scope", "Подключение FoxReload изменилось.")

    guard()
    try:
        key = secrets.get(identity[-1], ctx.user_id)
        client = client_factory(key)
        client.before_send = guard

        async def read(path, params):
            guard()
            response = await client._get(path, params=params)
            guard()
            if not isinstance(response, dict) or key in json.dumps(response, ensure_ascii=False):
                raise ValueError("invalid_catalogue")
            items, cursor = client._product_page(response)
            if len(items) > PAGE_SIZE:
                raise ValueError("page_limit_exceeded")
            return items, cursor

        async with asyncio.timeout(25):
            category_params = {"limit": PAGE_SIZE}
            if category_cursor is not None:
                category_params["cursor"] = category_cursor
            source, cursor = await read("/api/categories/", category_params)
            if cursor is not None and cursor == category_cursor:
                raise ValueError("repeated_category_cursor")
            observed = clock().isoformat()
            ids = Counter(row.get("id") for row in source if _id(row.get("id")))
            categories = [dict(category_id=row["id"], title=row["name"])
                          for row in source if _id(row.get("id")) and ids[row["id"]] == 1 and _title(row.get("name"))]
            detail = None
            if category_id is not None:
                if not any(row["category_id"] == category_id for row in categories):
                    raise ValueError("category_not_in_page")
                params = {"category_id_or_slug": category_id, "limit": PAGE_SIZE}
                if product_cursor is not None:
                    params["cursor"] = product_cursor
                products, next_product_cursor = await read("/api/products/", params)
                if next_product_cursor is not None and next_product_cursor == product_cursor:
                    raise ValueError("repeated_product_cursor")
                observed = clock().isoformat()
                product_ids = Counter(row.get("id") for row in products if _id(row.get("id")))
                rows = [item for row in products if (item := _product(row, observed))
                        and product_ids[item["product_id"]] == 1]
                detail = dict(category_id=category_id, product_cursor=product_cursor, products=rows, observed_at=observed,
                              omitted=len(products)-len(rows), has_more=next_product_cursor is not None, next_cursor=next_product_cursor,
                              coverage_complete=False, can_submit=False)
        guard()
    except (TimeoutError, SecretStoreError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise PluginError("invalid_catalogue", "Каталог FoxReload недоступен или изменился.", status=502) from None
    return dict(shop=shop, provider="foxreload_rest", category_cursor=category_cursor, categories=categories, detail=detail,
                observed_at=observed, omitted=len(source)-len(categories), has_more=cursor is not None, next_cursor=cursor,
                coverage_complete=False, can_submit=False)
