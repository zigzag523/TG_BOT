"""Bounded authenticated giftcard discovery (GET only), no quote or order.

Contract: https://bulkepin.com/api/public/v1/openapi.json.
Offer price_usd is an account price, not a cap or a stock guarantee.
"""
import asyncio
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import json
import re
from urllib.parse import urlencode

import httpx
from core.permissions import AccessDenied, Feature
from core.secret_store import SecretStoreError
from modules.partner_catalogs import _catalog_error, _identifier, _read, scoped_key

BASE = "https://bulkepin.com/api/public/v1"
PAGE_SIZE, PAGE_CAP, DETAIL_CAP = 20, 1000, 100
ID = re.compile(r"[a-zA-Z0-9_.-]{1,56}\Z")
PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,8})?\Z")


def _scope(ctx,shop):
    if ctx.team_role is not None or Feature.PLUGINS not in ctx.enabled_features or ctx.scope.user_id!=ctx.user_id:
        raise AccessDenied("owner_required","Каталог поставщика доступен владельцу.")
    cid=ctx.scope.connection_id
    store=ctx.scope.get_connection(cid) if cid is not None else None
    if (not store or str(cid)!=shop or store.user_id!=ctx.user_id or store.status!="active"
            or not store.playerok_account_id or not store.credentials_ref):
        raise AccessDenied("connection_scope","Выберите подтверждённый магазин.")
    key=scoped_key(ctx.scope,"bulkepin")
    connection=ctx.scope.get_plugin_connection(key)
    if not connection or connection.get("status")!="active" or not connection.get("secret_ref"):
        raise ValueError("Сначала подключите Bulk Epin.")
    return (ctx.telegram_id,ctx.user_id,cid,store.playerok_account_id,store.credentials_ref,key,connection)


def _id(value):
    try:return _identifier(value)
    except ValueError:return None


def _text(value):
    return value if isinstance(value,str) and 0<len(value)<=180 and value.strip() and value.isprintable() else None


def _price(value):
    # Explicit provider USD number, no guessed face denomination.
    if type(value) not in (int,float,str,Decimal):return None
    candidate=str(value)
    return candidate if PRICE.fullmatch(candidate) and candidate.strip("0.") else None


def _product(row,observed):
    if not isinstance(row,dict) or not _id(row.get("category_id")) or not _text(row.get("name") or row.get("title")):return None
    return dict(product_id=_id(row["category_id"]),title=row.get("name") or row["title"],region=_text(row.get("region")),
                from_price_usd=None,currency=None,reported_availability=None,observed_at=observed,can_submit=False)


def _variant(row,category,observed):
    if not isinstance(row,dict) or not _id(row.get("card_id")) or not _text(row.get("name") or row.get("title")):return None
    if "category_id" in row and _id(row["category_id"])!=category:return None
    price=_price(row.get("price_usd"))
    return dict(product_id=category,variant_id=_id(row["card_id"]),title=row.get("name") or row["title"],
                region=_text(row.get("region")),supplier_price_usd=price,currency="USD" if price else None,
                face_amount=None,face_currency=None,fulfillment=None,reported_availability=None,
                observed_at=observed,price_basis="account_reference",can_submit=False)


async def browse_bulkepin_giftcards(ctx,secrets,*,shop,page=1,search="",product_id=None,reauthorize,
                                    client_factory=httpx.AsyncClient,clock=lambda:datetime.now(timezone.utc)):
    if (not isinstance(shop,str) or not re.fullmatch(r"[1-9][0-9]{0,15}",shop)
            or type(page) is not int or not 1<=page<=PAGE_CAP or not isinstance(search,str) or len(search)>120
            or search and not search.isprintable() or product_id is not None and
            (not isinstance(product_id,str) or not ID.fullmatch(product_id))):
        raise ValueError("Некорректные параметры каталога Bulk Epin.")
    identity=_scope(ctx,shop)
    def guard():
        if _scope(reauthorize(),shop)!=identity:
            raise AccessDenied("connection_scope","Подключение Bulk Epin изменилось.")
    guard()
    try:
        token=secrets.get(identity[-1]["secret_ref"],ctx.user_id)
        if not isinstance(token,str) or not token:raise ValueError("empty_key")
        async with asyncio.timeout(20), client_factory(headers={"Authorization":"Bearer "+token},
                timeout=7,follow_redirects=False,trust_env=False) as client:
            async def read(path,params):
                guard()
                response=await _read(client,BASE+path+"?"+urlencode(params))
                guard()
                if (response.get("ok") is not True or response.get("kind")!="giftcards"
                        or token in json.dumps(response,ensure_ascii=False,default=str)):
                    raise ValueError("invalid_bulkepin_response")
                return response
            offset=(page-1)*PAGE_SIZE
            params=dict(kind="giftcards",limit=PAGE_SIZE,offset=offset)
            if search.strip():params["search"]=search.strip()
            data=await read("/products",params)
            observed=clock().isoformat()
            source,total=data.get("items"),data.get("total")
            if (not isinstance(source,list) or len(source)>PAGE_SIZE or type(total) is not int or total<0
                    or type(data.get("limit")) is not int or data["limit"]!=PAGE_SIZE
                    or type(data.get("offset")) is not int or data["offset"]!=offset
                    or len(source)>max(0,total-offset)):
                raise ValueError("invalid_bulkepin_page")
            counts=Counter(_id(r.get("category_id")) for r in source if isinstance(r,dict))
            products=[item for raw in source if (item:=_product(raw,observed)) and counts[item["product_id"]]==1]
            detail=None
            if product_id is not None:
                selected=next((item for item in products if item["product_id"]==product_id),None)
                if not selected:raise ValueError("category_not_in_page")
                offers=await read("/offers",dict(kind="giftcards",id=product_id))
                if "category_id" in offers and _id(offers["category_id"])!=product_id:raise ValueError("category_mismatch")
                variants=offers.get("offers")
                if not isinstance(variants,list) or len(variants)>5000:raise ValueError("variant_limit")
                ids=Counter(_id(r.get("card_id")) for r in variants if isinstance(r,dict))
                observed_detail=clock().isoformat()
                rows=[item for raw in variants[:DETAIL_CAP] if (item:=_variant(raw,product_id,observed_detail)) and ids[item["variant_id"]]==1]
                detail=dict(product_id=product_id,title=selected["title"],variants=rows,
                            partial=len(rows)!=len(variants),omitted_variants=len(variants)-len(rows),
                            observed_at=observed_detail,can_submit=False)
        guard()
    except (httpx.HTTPError,TimeoutError,SecretStoreError,ValueError,KeyError,TypeError,AttributeError) as error:
        raise _catalog_error("bulkepin",error) from None
    return dict(shop=shop,provider="bulkepin",page=page,page_size=PAGE_SIZE,reported_total=total,
                has_more=page<PAGE_CAP and offset+PAGE_SIZE<total,limit_hit=total>PAGE_CAP*PAGE_SIZE,
                partial=True,omitted_on_page=len(source)-len(products),products=products,detail=detail,
                observed_at=observed,coverage_complete=False,can_submit=False)
