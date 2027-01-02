"""Dormant scoped G2Bulk credential connection and variable voucher reads.

No registry entry, routes, purchase/refund/dispatch or funding logic.
Official docs: https://g2bulk.com/docs/account/get-me,
https://g2bulk.com/docs/catalog/get-product and /get-product-quote.
"""
import asyncio
from decimal import Decimal
import json
import re

import httpx
from core.permissions import AccessDenied, Feature
from core.secret_store import SecretStoreError
from modules.plugin_manager import PluginError

BASE = "https://api.g2bulk.com"
_UID = re.compile(r"USR[0-9]{6}[A-Z0-9]{12}\Z")
_CURRENCY = re.compile(r"[A-Z]{3}\Z")
_DECIMAL = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,8})?\Z")


def _positive_id(value):
    return type(value) is int and 0<value<=9007199254740991


def _money(value, *, allow_zero=False):
    if type(value) not in (str,int,Decimal) or not _DECIMAL.fullmatch(str(value)):
        raise ValueError("invalid_money")
    parsed=Decimal(value)
    if not allow_zero and parsed<=0:raise ValueError("invalid_money")
    return parsed


def _unique(pairs):
    value={}
    for key,item in pairs:
        if key in value:raise ValueError("duplicate_json")
        value[key]=item
    return value


def _valid_key(value):
    return isinstance(value,str) and 8<=len(value)<=512 and value.isascii() and value.isprintable() and not any(c.isspace() for c in value)


class G2BulkAccount:
    """Explicit user-owned credentials bound to a single verified Playerok shop."""

    def __init__(self,config,perms,secrets,*,client_factory=httpx.AsyncClient,context_guard=None):
        self.config,self.perms,self.secrets,self.client_factory=config,perms,secrets,client_factory
        self.context_guard=context_guard

    def _scope(self,actor,shop):
        if self.context_guard is not None:self.context_guard()
        if self.config.mock_mode is not False or self.perms.config is not self.config:
            raise AccessDenied("ordinary_required","Подключение G2Bulk доступно только в обычном режиме.")
        if not isinstance(shop,str) or not re.fullmatch(r"[1-9][0-9]{0,15}",shop):
            raise ValueError("invalid_shop")
        ctx=self.perms.authorize(actor,Feature.PLUGINS,audit=False)
        if ctx.team_role is not None or ctx.scope.user_id!=ctx.user_id or Feature.PLUGINS not in ctx.enabled_features:
            raise AccessDenied("owner_required","Подключение G2Bulk доступно владельцу магазина.")
        cid=ctx.scope.connection_id
        store=ctx.scope.get_connection(cid) if cid is not None else None
        if (not store or str(cid)!=shop or store.user_id!=ctx.user_id or store.status!="active"
                or not store.playerok_account_id or not store.credentials_ref):
            raise AccessDenied("connection_scope","Выберите подтверждённый магазин.")
        key=f"g2bulk_account_{cid}"
        identity=(ctx.user_id,ctx.telegram_id,cid,store.playerok_account_id,store.credentials_ref,
                  ctx.scope.get_plugin_connection(key))
        return ctx,key,identity

    def _guard(self,actor,shop,identity):
        if self._scope(actor,shop)[2]!=identity:
            raise AccessDenied("connection_scope","Подключение G2Bulk изменилось.")

    @staticmethod
    def _account(data):
        uid=data.get("user_uid")
        if not isinstance(uid,str) or not _UID.fullmatch(uid) or not _positive_id(data.get("user_id")):
            raise ValueError("invalid_account")
        return uid,data["user_id"],_money(data.get("balance"),allow_zero=True)

    @staticmethod
    def _binding(row,playerok_account_id):
        if not row or row.get("status")!="active" or not row.get("secret_ref"):
            raise ValueError("Сначала подключите аккаунт G2Bulk.")
        config=json.loads(row["config_json"])
        uid=config.get("user_uid") if isinstance(config,dict) else None
        if (not isinstance(uid,str) or not _UID.fullmatch(uid) or not _positive_id(config.get("user_id"))
                or config.get("playerok_account_id")!=playerok_account_id):
            raise ValueError("invalid_account_binding")
        return uid,config["user_id"]

    async def _get(self,client,path,guard,*,token=None,params=None):
        # No credential on public endpoints, no redirects, never trust provider URLs.
        guard()
        headers={"X-API-Key":token} if token is not None else {}
        try:
            response=await client.get(BASE+path,headers=headers,params=params)
            guard()
            if response.status_code!=200:
                status=429 if response.status_code==429 else 502
                raise PluginError("g2bulk_unavailable","G2Bulk отклонил запрос; проверьте доступ или повторите позже.",status=status)
            if len(response.content)>512*1024:raise ValueError("response_too_large")
            data=response.json(parse_float=Decimal,object_pairs_hook=_unique)
            if not isinstance(data,dict) or data.get("success") is not True:
                raise ValueError("invalid_response")
            if token and token in json.dumps(data,ensure_ascii=False,default=str):
                raise ValueError("credential_echo")
            return data
        except (httpx.HTTPError,ValueError,TypeError,KeyError):
            raise PluginError("g2bulk_unavailable","G2Bulk не подтвердил данные.",status=502) from None

    def _client(self):
        return self.client_factory(timeout=7,follow_redirects=False,trust_env=False)

    async def connect(self,actor,shop,token):
        ctx,key,identity=self._scope(actor,shop)
        if not _valid_key(token):raise ValueError("Некорректный ключ G2Bulk.")
        previous=identity[-1]
        # Different merchant UID must not inherit a previously bound journal.
        old_binding=self._binding(previous,identity[3]) if previous is not None else None
        def guard():self._guard(actor,shop,identity)
        async with asyncio.timeout(12), self._client() as client:
            data=await self._get(client,"/v1/getMe",guard,token=token)
        uid,user_id,balance=self._account(data)
        if old_binding is not None and old_binding!=(uid,user_id):
            raise AccessDenied("account_changed","Новый ключ относится к другому аккаунту G2Bulk.")
        guard()
        ref=self.secrets.put(ctx.user_id,token)
        old_ref=previous.get("secret_ref") if previous else None
        try:
            ctx.scope.save_plugin_connection(key,ref,json.dumps(dict(user_uid=uid,user_id=user_id,playerok_account_id=identity[3])),
                                             expected_ref=old_ref,reauthorize=guard)
        except Exception:
            self.secrets.delete(ref,ctx.user_id)
            raise
        if old_ref and old_ref!=ref:
            try:self.secrets.delete(old_ref,ctx.user_id)
            except SecretStoreError:pass
        return dict(connected=True,shop=shop,user_uid=uid,balance_usd=str(balance),can_submit=False)

    def _current(self,actor,shop):
        ctx,_,identity=self._scope(actor,shop)
        uid,user_id=self._binding(identity[-1],identity[3])
        def guard():self._guard(actor,shop,identity)
        guard()
        token=self.secrets.get(identity[-1]["secret_ref"],ctx.user_id)
        if not _valid_key(token):raise ValueError("invalid_key")
        guard()
        return token,(uid,user_id),guard

    def status(self,actor,shop):
        _,_,identity=self._scope(actor,shop)
        if identity[-1] is None:
            return dict(shop=shop,connected=False,can_submit=False)
        uid,_=self._binding(identity[-1],identity[3])
        self._guard(actor,shop,identity)
        return dict(shop=shop,connected=True,user_uid=uid,can_submit=False)

    async def profile(self,actor,shop):
        token,binding,guard=self._current(actor,shop)
        async with asyncio.timeout(12), self._client() as client:
            data=await self._get(client,"/v1/getMe",guard,token=token)
        uid,user_id,balance=self._account(data)
        if (uid,user_id)!=binding:raise AccessDenied("account_changed","Аккаунт G2Bulk изменился.")
        guard()
        return dict(connected=True,shop=shop,user_uid=uid,balance_usd=str(balance),can_submit=False)

    async def variable_preview(self,actor,shop,*,product_id,card_value,value_currency,quantity=1):
        token,binding,guard=self._current(actor,shop)
        if (not _positive_id(product_id) or type(quantity) is not int or quantity!=1
                or not isinstance(value_currency,str) or not _CURRENCY.fullmatch(value_currency)):
            raise ValueError("invalid_variable_selection")
        wanted=_money(card_value)
        async with asyncio.timeout(23), self._client() as client:
            profile=await self._get(client,"/v1/getMe",guard,token=token)
            uid,user_id,balance=self._account(profile)
            if (uid,user_id)!=binding:raise AccessDenied("account_changed","Аккаунт G2Bulk изменился.")
            product=(await self._get(client,f"/v1/products/{product_id}",guard))["product"]
            if (not isinstance(product,dict) or product.get("type")!="variable"
                    or type(product.get("id")) is not int or product["id"]!=product_id
                    or product.get("value_currency")!=value_currency or not _positive_id(product.get("max_cards"))
                    or quantity>product["max_cards"]):
                raise ValueError("invalid_variable_product")
            low,high,step=(_money(product[field]) for field in ("min_value","max_value","value_step"))
            stock=product.get("stock")
            if not(low<=wanted<=high and (wanted-low)%step==0 and type(stock) is int and (stock==-1 or stock>=quantity)):
                raise ValueError("invalid_value_or_stock")
            quote=(await self._get(client,f"/v1/products/{product_id}/quote",guard,
                        params=dict(card_value=str(wanted),quantity=quantity)))["quote"]
            if (not isinstance(quote,dict) or quote.get("type")!="variable"
                    or quote.get("currency")!="USD" or quote.get("value_currency")!=value_currency
                    or type(quote.get("product_id")) is not int or quote["product_id"]!=product_id
                    or type(quote.get("quantity")) is not int or quote["quantity"]!=quantity
                    or _money(quote["card_value"])!=wanted):
                raise ValueError("invalid_quote_identity")
            unit,total=_money(quote["unit_price"]),_money(quote["price"])
            if total!=unit*quantity:raise ValueError("invalid_quote_total")
        guard()
        return dict(shop=shop,user_uid=uid,product_id=product_id,card_value=str(wanted),value_currency=value_currency,
                    quantity=quantity,total_usd=str(total),currency="USD",supplier_balance_usd=str(balance),
                    supplier_balance_sufficient=balance>=total,price_basis="public_variable_preview",
                    quote_reserved=False,can_submit=False)
