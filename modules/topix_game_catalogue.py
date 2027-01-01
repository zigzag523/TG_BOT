"""Connected Topix games and one selected game's denomination prices, read only.

Official https://topix.one/topix-api-docs.pdf pp.5–7, 14.
Exact returned denomination strings can include named passes. No stock, region,
unit/face amount, fulfillment or purchase permission is inferred.
"""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import re

import httpx
from core.permissions import AccessDenied, Feature
from core.secret_store import SecretStoreError
from modules.partner_catalogs import _catalog_error, _read, scoped_key
from modules.topix_rate import admit_topix_read

BASE = "https://api.topix.one/"
PAGE_SIZE, GAME_CAP, DETAIL_CAP, HARD_CAP = 20, 600, 100, 5000
ID = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,8})?\Z")
# The documented successful denomination response is a flat name -> price map.
# Service envelope fields must invalidate the *whole* map, including mixed rows.
SERVICE_FIELDS = frozenset({"code", "message", "messages", "status", "statuscode", "success", "ok",
    "error", "errors", "errorcode", "errormessage", "errordescription", "retryafter", "retryin",
    "retry", "detail", "details", "data", "info", "result", "response", "requestid", "timestamp"})


def _is_service_map(prices):
    return any(re.sub(r"[^a-z0-9]", "", key.casefold()) in SERVICE_FIELDS
               or isinstance(value, (dict, list)) for key, value in prices.items())


ORIGIN = re.compile(r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+\Z")


def _scope(ctx,shop):
    if ctx.team_role is not None or Feature.PLUGINS not in ctx.enabled_features or ctx.scope.user_id!=ctx.user_id:
        raise AccessDenied("owner_required","Каталог поставщика доступен владельцу.")
    cid=ctx.scope.connection_id
    store=ctx.scope.get_connection(cid) if cid is not None else None
    if (not store or str(cid)!=shop or store.user_id!=ctx.user_id or store.status!="active"
            or not store.playerok_account_id or not store.credentials_ref):
        raise AccessDenied("connection_scope","Выберите подтверждённый магазин.")
    key=scoped_key(ctx.scope,"topix")
    connection=ctx.scope.get_plugin_connection(key)
    if not connection or connection.get("status")!="active" or not connection.get("secret_ref"):
        raise ValueError("Сначала подключите Topix.")
    return (ctx.telegram_id,ctx.user_id,cid,store.playerok_account_id,store.credentials_ref,key,connection)


def _text(value):
    return value if isinstance(value,str) and 0<len(value)<=180 and value.strip() and value.isprintable() else None


def _game(code,raw,observed):
    if not isinstance(code,str) or not ID.fullmatch(code) or ".." in code or not isinstance(raw,str):return None
    title=_text(raw.partition("|")[0].strip())
    if not title:return None
    return dict(product_id=code,title=title,region=None,from_price_usd=None,currency=None,
                reported_availability=None,observed_at=observed,can_submit=False)


def _variant(code,denom,raw,observed):
    if not _text(denom) or type(raw) not in (int,Decimal):return None
    price=str(raw)
    if not PRICE.fullmatch(price) or not price.strip("0."):return None
    return dict(product_id=code,variant_id=denom,title=denom,supplier_price_usd=price,currency="USD",
                region=None,face_amount=None,face_currency=None,fulfillment=None,reported_availability=None,
                price_basis="account_reference",observed_at=observed,can_submit=False)


async def browse_topix_games(ctx,secrets,*,shop,page=1,search="",product_id=None,reauthorize,
                             client_factory=httpx.AsyncClient,clock=lambda:datetime.now(timezone.utc)):
    if (not isinstance(shop,str) or not re.fullmatch(r"[1-9][0-9]{0,15}",shop)
            or type(page) is not int or not 1<=page<=GAME_CAP//PAGE_SIZE
            or not isinstance(search,str) or len(search)>120 or search and not search.isprintable()
            or product_id is not None and (not isinstance(product_id,str) or not ID.fullmatch(product_id) or ".." in product_id)):
        raise ValueError("Некорректные параметры каталога Topix.")
    identity=_scope(ctx,shop)
    def guard():
        if _scope(reauthorize(),shop)!=identity:
            raise AccessDenied("connection_scope","Подключение Topix изменилось.")
    guard()
    try:
        parts=json.loads(secrets.get(identity[-1]["secret_ref"],ctx.user_id))
        if (not isinstance(parts,list) or len(parts)!=2 or not isinstance(parts[0],str)
                or not 8<=len(parts[0])<=512 or not parts[0].isascii() or not parts[0].isprintable() or " " in parts[0]
                or not isinstance(parts[1],str) or not ORIGIN.fullmatch(parts[1])):
            raise ValueError("invalid_topix_credentials")
        key,origin=parts
        async with asyncio.timeout(20), client_factory(headers={"Origin":origin},
                timeout=7,follow_redirects=False,trust_env=False) as client:
            async def read(path,payload):
                guard()
                await admit_topix_read(key)
                guard()
                reply=await _read(client,BASE+path,dict(api_key=key)|payload)
                guard()
                encoded=json.dumps(reply,ensure_ascii=False,default=str)
                if any(part in encoded for part in parts):raise ValueError("unexpected_response")
                return reply
            data=await read("topix_games_data",{})
            source=data.get("info")
            if str(data.get("code"))!="200" or not isinstance(source,dict) or len(source)>HARD_CAP:
                raise ValueError("invalid_games")
            observed=clock().isoformat()
            games=[item for code,raw in list(source.items())[:GAME_CAP] if (item:=_game(code,raw,observed))]
            needle=search.strip().casefold()
            matched=[row for row in games if not needle or needle in row["title"].casefold() or needle in row["product_id"].casefold()]
            offset=(page-1)*PAGE_SIZE
            products=matched[offset:offset+PAGE_SIZE]
            detail=None
            if product_id is not None:
                selected=next((row for row in products if row["product_id"]==product_id),None)
                if selected is None:raise ValueError("game_not_on_page")
                prices=await read("topix_api_denominations",{"game":product_id,"currency":"USD"})
                if len(prices)>HARD_CAP or _is_service_map(prices):
                    raise ValueError("invalid_prices")
                stamp=clock().isoformat()
                variants=[item for denom,raw in list(prices.items())[:DETAIL_CAP] if (item:=_variant(product_id,denom,raw,stamp))]
                detail=dict(product_id=product_id,title=selected["title"],variants=variants,
                            partial=len(prices)!=len(variants),omitted_variants=len(prices)-len(variants),
                            observed_at=stamp,can_submit=False)
        guard()
    except (httpx.HTTPError,TimeoutError,SecretStoreError,ValueError,KeyError,TypeError,AttributeError) as error:
        raise _catalog_error("topix",error) from None
    return dict(shop=shop,provider="topix",page=page,page_size=PAGE_SIZE,reported_total=len(source),
                has_more=offset+PAGE_SIZE<len(matched),limit_hit=len(source)>GAME_CAP,partial=True,
                omitted_on_page=len(source)-len(games),products=products,detail=detail,
                observed_at=observed,coverage_complete=False,can_submit=False)
