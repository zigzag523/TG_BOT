"""Authenticated selected ReSellCodes gift-card catalogue, read only.

Contract: https://resell.codes/api/v1/openapi.json.
Categories support q and limit<=600, not cursor. No order/quote/cache writes.
"""
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import re
from urllib.parse import quote

from core.permissions import AccessDenied, Feature
from core.secret_store import SecretStoreError
from modules.plugin_manager import PluginError, ReSellCodesClient

PAGE_SIZE, CATEGORY_CAP, DETAIL_CAP, HARD_CAP = 20, 600, 100, 5000
ID = re.compile(r"[A-Za-z0-9._-]{1,120}\Z")
PRICE = re.compile(r"[0-9]{1,12}\.[0-9]{4}\Z")


def _id(value):
    return value if isinstance(value,str) and ID.fullmatch(value) and ".." not in value else None


def _text(value):
    return value if isinstance(value,str) and 0<len(value)<=180 and value.strip() and value.isprintable() else None


def _scope(ctx,shop):
    if ctx.team_role is not None or Feature.PLUGINS not in ctx.enabled_features or ctx.scope.user_id!=ctx.user_id:
        raise AccessDenied("owner_required","Каталог поставщика доступен владельцу.")
    cid=ctx.scope.connection_id
    store=ctx.scope.get_connection(cid) if cid is not None else None
    if (not store or str(cid)!=shop or store.user_id!=ctx.user_id or store.status!="active"
            or not store.playerok_account_id or not store.credentials_ref):
        raise AccessDenied("connection_scope","Выберите подтверждённый магазин.")
    # ReSellCodes existing connection is seller-scoped, not an invented per-shop key.
    connection=ctx.scope.get_plugin_connection("resellcodes_rest")
    if not connection or connection.get("status")!="active" or not connection.get("secret_ref"):
        raise ValueError("Сначала подключите ReSellCodes.")
    return (ctx.telegram_id,ctx.user_id,cid,store.playerok_account_id,store.credentials_ref,connection)


def _category(row,observed):
    if not isinstance(row,dict) or not _id(row.get("category_id")) or not _text(row.get("name")):return None
    return dict(product_id=row["category_id"],title=row["name"],region=None,
                from_price_usd=None,currency=None,reported_availability=None,observed_at=observed,can_submit=False)


def _variant(row,category,observed):
    if not isinstance(row,dict) or not _id(row.get("card_id")) or not _text(row.get("name")):return None
    if "category_id" in row and row.get("category_id")!=category:return None
    raw=row.get("price_usd")
    price=raw if isinstance(raw,str) and PRICE.fullmatch(raw) and raw.strip("0.") else None
    stock=row.get("stock")
    stock=stock if type(stock) is int and 0<=stock<=9007199254740991 else None
    minimum,maximum=row.get("min_quantity"),row.get("max_quantity")
    if not (type(minimum) is int and type(maximum) is int and 1<=minimum<=maximum<=100):
        minimum=maximum=None
    return dict(product_id=category,variant_id=row["card_id"],title=row["name"],supplier_price_usd=price,
                currency="USD" if price else None,stock=stock,min_quantity=minimum,max_quantity=maximum,
                reported_availability=stock>0 if stock is not None else None,
                region=None,face_amount=None,face_currency=None,fulfillment="gift_card_code",
                observed_at=observed,price_basis="account_reference",can_submit=False)


async def browse_resellcodes_giftcards(ctx,secrets,*,shop,page=1,search="",product_id=None,reauthorize,
                                      client_factory=ReSellCodesClient,clock=lambda:datetime.now(timezone.utc)):
    if (not isinstance(shop,str) or not re.fullmatch(r"[1-9][0-9]{0,15}",shop)
            or type(page) is not int or not 1<=page<=CATEGORY_CAP//PAGE_SIZE
            or not isinstance(search,str) or len(search)>120 or search and not search.isprintable()
            or product_id is not None and not _id(product_id)):
        raise ValueError("Некорректные параметры каталога ReSellCodes.")
    identity=_scope(ctx,shop)
    def guard():
        if _scope(reauthorize(),shop)!=identity:
            raise AccessDenied("connection_scope","Подключение ReSellCodes изменилось.")
    guard()
    try:
        key=secrets.get(identity[-1]["secret_ref"],ctx.user_id)
        if not isinstance(key,str) or not re.fullmatch(r"rsc_live_[0-9a-fA-F]{48}",key):
            raise ValueError("invalid_key")
        client=client_factory(key)
        async def read(path,params=None):
            guard()
            response=await client._get(path,params=params,before_send=guard)
            guard()
            if not isinstance(response,dict) or key in json.dumps(response,ensure_ascii=False):
                raise ValueError("invalid_catalogue")
            return response
        async with asyncio.timeout(25):
            params={"limit":CATEGORY_CAP}
            if search.strip():params["q"]=search.strip()
            data=await read("/gift-cards/categories",params)
            source,total=data.get("data"),data.get("total")
            if (data.get("object")!="list" or not isinstance(source,list) or len(source)>CATEGORY_CAP
                    or type(total) is not int or total<0 or len(source)>total):
                raise ValueError("invalid_category_list")
            observed=clock().isoformat()
            ids=Counter(row.get("category_id") for row in source if isinstance(row,dict) and _id(row.get("category_id")))
            rows=[item for raw in source if (item:=_category(raw,observed)) and ids[item["product_id"]]==1]
            offset=(page-1)*PAGE_SIZE
            products=rows[offset:offset+PAGE_SIZE]
            detail=None
            if product_id is not None:
                selected=next((row for row in products if row["product_id"]==product_id),None)
                if not selected:raise ValueError("category_not_in_page")
                result=await read(f"/gift-cards/categories/{quote(product_id,safe='')}/cards")
                variants=result.get("offers")
                if (result.get("object")!="gift_card_offers" or result.get("category_id")!=product_id
                        or result.get("name")!=selected["title"] or not isinstance(variants,list) or len(variants)>HARD_CAP):
                    raise ValueError("invalid_category_detail")
                ids=Counter(row.get("card_id") for row in variants if isinstance(row,dict) and _id(row.get("card_id")))
                stamp=clock().isoformat()
                cards=[item for raw in variants[:DETAIL_CAP] if (item:=_variant(raw,product_id,stamp)) and ids[item["variant_id"]]==1]
                detail=dict(product_id=product_id,title=selected["title"],variants=cards,
                            omitted_variants=len(variants)-len(cards),partial=len(cards)!=len(variants),
                            observed_at=stamp,can_submit=False)
        guard()
    except (TimeoutError,SecretStoreError,ValueError,TypeError,KeyError,AttributeError) as error:
        raise PluginError("invalid_catalogue","Каталог ReSellCodes недоступен или изменился.",status=502) from None
    return dict(shop=shop,provider="resellcodes_rest",page=page,page_size=PAGE_SIZE,reported_total=total,
                has_more=offset+PAGE_SIZE<len(rows),limit_hit=total>len(source),partial=True,
                omitted_on_page=len(source)-len(rows),products=products,detail=detail,
                observed_at=observed,coverage_complete=False,can_submit=False)
