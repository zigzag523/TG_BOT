"""Authenticated GTD gift-card browse only. No quote, order, funding or cache writes.

Contract: https://www.gametopupdistribution.com/docs/ and
https://api.gametopupdistribution.com/api/v1/openapi.json.
The documented response has USDT purchase prices, but no structured face
amount/currency or delivery method; never infer them from titles.
"""
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import re

import httpx
from core.permissions import AccessDenied, Feature
from core.secret_store import SecretStoreError
from modules.partner_catalogs import _catalog_error, _read, scoped_key

BASE = "https://api.gametopupdistribution.com/api/v1"
PAGE_SIZE, PAGE_CAP, DETAIL_CAP = 20, 1000, 100
ID = re.compile(r"[a-f0-9]{24}\Z")
PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,8})?\Z")
FIELD_TYPES = {"text","email","tel","number","select","textarea","password"}


def _text(value,limit=180):
    return value if isinstance(value,str) and 0<len(value)<=limit and value.strip() and value.isprintable() else None


def _price(value,currency):
    return value if currency=="USDT" and isinstance(value,str) and PRICE.fullmatch(value) and value.strip("0.") else None


def _sku(value):
    return value if isinstance(value,str) and ID.fullmatch(value) else None


def _scope(ctx,shop):
    if ctx.team_role is not None or Feature.PLUGINS not in ctx.enabled_features or ctx.scope.user_id!=ctx.user_id:
        raise AccessDenied("owner_required","Каталог поставщика доступен владельцу.")
    cid=ctx.scope.connection_id
    store=ctx.scope.get_connection(cid) if cid is not None else None
    if (not store or str(cid)!=shop or store.user_id!=ctx.user_id or store.status!="active"
            or not store.playerok_account_id or not store.credentials_ref):
        raise AccessDenied("connection_scope","Выберите подтверждённый магазин.")
    key=scoped_key(ctx.scope,"gtd")
    connection=ctx.scope.get_plugin_connection(key)
    if not connection or connection.get("status")!="active" or not connection.get("secret_ref"):
        raise ValueError("Сначала подключите Game TopUp Distribution.")
    return (ctx.telegram_id,ctx.user_id,cid,store.playerok_account_id,store.credentials_ref,key,connection)


def _fields(value):
    if not isinstance(value,list) or len(value)>20:return None
    rows=[]
    for field in value:
        if (not isinstance(field,dict) or not _text(field.get("key"),64)
                or field.get("type") not in FIELD_TYPES or type(field.get("required")) is not bool
                or any(r["key"]==field["key"] for r in rows)):
            return None
        rows.append(dict(key=field["key"],type=field["type"],required=field["required"]))
    return rows


def _item(row,observed):
    if not isinstance(row,dict) or row.get("type")!="giftcards" or not _sku(row.get("id")) or not _text(row.get("title")):
        return None
    price=_price(row.get("from_price"),row.get("currency"))
    return dict(product_id=row["id"],title=row["title"],region=_text(row.get("region"),191),
        from_price_usdt=price,currency="USDT" if price else None,reported_availability=row.get("available") if type(row.get("available")) is bool else None,
        option_count=row["option_count"] if type(row.get("option_count")) is int and row["option_count"]>=0 else None,
        observed_at=observed,price_basis="catalogue_reference",can_submit=False)


def _variant(row,product,observed):
    if not isinstance(row,dict) or not _sku(row.get("id")) or not _text(row.get("title")):return None
    price=_price(row.get("price"),row.get("currency"))
    fields=_fields(row.get("fields"))
    available=row.get("available") if type(row.get("available")) is bool else None
    region=_text(row.get("region"),191)
    return dict(product_id=product["product_id"],variant_id=row["id"],title=row["title"],region=region,
        supplier_price_usdt=price,currency="USDT" if price else None,face_amount=None,face_currency=None,fulfillment=None,
        field_schema=fields,reported_availability=available,observed_at=observed,
        status="out" if available is False else "reference" if price and available is True else "unknown",
        price_basis="variant_reference",can_submit=False)


async def browse_gtd_giftcards(ctx,secrets,*,shop,page=1,search="",product_id=None,reauthorize,
                               client_factory=httpx.AsyncClient,clock=lambda:datetime.now(timezone.utc)):
    """At most one catalogue page and one explicitly selected product read."""
    if (not isinstance(shop,str) or not re.fullmatch(r"[1-9][0-9]{0,15}",shop)
            or type(page) is not int or not 1<=page<=PAGE_CAP or not isinstance(search,str) or len(search)>150
            or search and not search.isprintable() or product_id is not None and not _sku(product_id)):
        raise ValueError("Некорректные параметры каталога GTD.")
    identity=_scope(ctx,shop)
    def guard():
        if _scope(reauthorize(),shop)!=identity:
            raise AccessDenied("connection_scope","Подключение GTD изменилось.")
    guard()
    try:
        token=secrets.get(identity[-1]["secret_ref"],ctx.user_id)
        async with asyncio.timeout(20), client_factory(headers={"Authorization":"Bearer "+token},
                timeout=7,follow_redirects=False,trust_env=False) as client:
            async def read(path,body):
                guard()
                reply=await _read(client,BASE+path,body)
                guard()
                if (reply.get("success") is not True or not isinstance(reply.get("data"),dict)
                        or token in json.dumps(reply,ensure_ascii=False)):
                    raise ValueError("invalid_gtd_response")
                return reply["data"]
            params=dict(type="giftcards",page=page,per_page=PAGE_SIZE)
            if search.strip():params["q"]=search.strip()
            data=await read("/catalogue",params)
            observed=clock().isoformat()
            source=data.get("products")
            if (not isinstance(source,list) or len(source)>PAGE_SIZE or type(data.get("page")) is not int or data["page"]!=page
                    or type(data.get("per_page")) is not int or data["per_page"]!=PAGE_SIZE
                    or type(data.get("total")) is not int or data["total"]<0
                    or type(data.get("total_pages")) is not int or data["total_pages"]<0
                    or data["total_pages"] not in ({0,1} if data["total"]==0 else {(data["total"]+PAGE_SIZE-1)//PAGE_SIZE})
                    or len(source)>data["total"] or page>max(1,data["total_pages"]) and source):
                raise ValueError("invalid_gtd_page")
            ids=[r.get("id") for r in source if isinstance(r,dict) and _sku(r.get("id"))]
            products=[item for raw in source if (item:=_item(raw,observed)) and ids.count(item["product_id"])==1]
            detail=None
            if product_id is not None:
                selected=next((item for item in products if item["product_id"]==product_id),None)
                if not selected:raise ValueError("product_not_in_page")
                product=await read("/product",{"product":product_id})
                if (product.get("id")!=product_id or product.get("type")!="giftcards" or product.get("title")!=selected["title"]
                        or not isinstance(product.get("variants"),list)
                        or selected["region"] and product.get("region")!=selected["region"]):
                    raise ValueError("product_mismatch")
                variants=product["variants"]
                if len(variants)>5000:raise ValueError("variant_limit")
                variant_ids=[r.get("id") for r in variants if isinstance(r,dict) and _sku(r.get("id"))]
                # Use counts once; duplicate variant ids cannot identify an exact SKU.
                counts=Counter(variant_ids)
                observed_detail=clock().isoformat()
                rows=[item for raw in variants[:DETAIL_CAP] if (item:=_variant(raw,selected,observed_detail)) and counts[item["variant_id"]]==1]
                detail=dict(product_id=product_id,title=selected["title"],region=_text(product.get("region"),191),
                    variants=rows,reported_variants=len(variants),omitted_variants=len(variants)-len(rows),
                    partial=len(rows)!=len(variants) or selected["option_count"]!=len(variants),observed_at=observed_detail,can_submit=False)
        guard()
    except (httpx.HTTPError,TimeoutError,SecretStoreError,ValueError,KeyError,TypeError,AttributeError) as error:
        raise _catalog_error("gtd",error) from None
    return dict(shop=shop,provider="gtd",page=page,page_size=PAGE_SIZE,reported_total=data["total"],
        reported_total_pages=data["total_pages"],has_more=page<min(PAGE_CAP,data["total_pages"]),
        limit_hit=data["total_pages"]>PAGE_CAP,partial=True,omitted_on_page=len(source)-len(products),
        products=products,detail=detail,observed_at=observed,coverage_complete=False,can_submit=False)
