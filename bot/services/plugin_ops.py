"""Плагины провайдеров (KOSell, YuPay, ReSellCodes, FoxReload, G2Bulk) в Mini App (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Ключи провайдеров живут в SecretStore и не возвращаются в ответах; ошибки провайдера
не маскируются под успех, платёжные/торговые операции не повторяются автоматически.
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from decimal import Decimal, InvalidOperation

from core.connections import ConnectionNotFound
from core.permissions import Feature, UserContext
from plugins.g2bulk_steam import CatalogError
from modules.comparison_refresh import refresh_prices
from modules.partner_catalogs import manage_catalog
from modules.plugin_manager import PluginError, kosell_connection_revision, normalize_kosell_cap
from modules.supplier_item import comparison_item, item_scope
from modules.provider_comparison import compare_cached_provider_catalogs

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class PluginOpsMixin:
    def _kosell_pending(self) -> dict[str, dict]:
        pending = getattr(self, "_kosell_confirmation_pending", None)
        if pending is None:
            pending = {}
            self._kosell_confirmation_pending = pending
        return pending

    @staticmethod
    def _kosell_quote_prices(quote: dict) -> dict[str, str]:
        """Extract price-like fields from a KOSell quote for change detection."""
        if not isinstance(quote, dict):
            raise ValueError("KOSell вернул некорректный расчёт.")
        found: dict[str, str] = {}

        def walk(value, prefix: str = "") -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    name = f"{prefix}{str(key).lower()}"
                    if isinstance(item, (dict, list)):
                        walk(item, name + ".")
                    elif "price" in name or "amount" in name or "total" in name or "cost" in name:
                        if isinstance(item, bool) or item is None or not isinstance(item, (str, int, float)):
                            raise ValueError("KOSell вернул некорректную стоимость.")
                        try:
                            number = Decimal(str(item))
                        except InvalidOperation:
                            raise ValueError("KOSell вернул некорректную стоимость.") from None
                        if not number.is_finite():
                            raise ValueError("KOSell вернул некорректную стоимость.")
                        found[name] = format(number.normalize(), "f")
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    walk(item, f"{prefix}{index}.")

        walk(quote)
        if not found:
            raise ValueError("KOSell не вернул стоимость расчёта; подтверждение невозможно.")
        return found

    def _kosell_store_confirmation(self, telegram_id: int, ctx: UserContext, action: str,
                                   binding: dict, prices: dict[str, str], revision: str) -> str:
        pending = self._kosell_pending()
        now = time.monotonic()
        for old_token, old in list(pending.items()):
            if old.get("expires", 0) <= now or old.get("telegram_id") == int(telegram_id):
                pending.pop(old_token, None)
        token = secrets.token_hex(16)
        pending[token] = {
            "telegram_id": int(telegram_id), "user_id": int(ctx.user_id),
            "action": action, "binding": binding, "prices": dict(prices), "revision": revision,
            "expires": now + 300,
        }
        while len(pending) > 100:
            pending.pop(next(iter(pending)))
        return token

    def _kosell_take_confirmation(self, telegram_id: int, token: str, action: str,
                                  binding: dict) -> dict:
        token = str(token or "").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("invalid_kosell_confirmation")
        pending = self._kosell_pending()
        row = pending.get(token)
        if not row or row.get("telegram_id") != int(telegram_id):
            raise ValueError("kosell_confirmation_missing")
        pending.pop(token, None)  # consume before the first await
        if time.monotonic() > float(row.get("expires") or 0):
            raise ValueError("kosell_confirmation_expired")
        if row.get("action") != action or row.get("binding") != binding:
            raise ValueError("kosell_confirmation_mismatch")
        return row
    def _plugin_ctx(self, telegram_id: int) -> UserContext:
        if self.plugin_manager is None:
            raise ValueError("Plugin Manager не подключён.")
        return self.perms.authorize(telegram_id, Feature.PLUGINS)
    async def miniapp_plugin_kosell_connect(self, telegram_id: int, api_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return await self.plugin_manager.connect_kosell(ctx, api_key)
    async def miniapp_plugin_yupay_connect(self, telegram_id: int, api_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return await self.plugin_manager.connect_yupay(ctx, api_key, reauthorize=lambda: self._plugin_ctx(telegram_id))
    async def miniapp_owner_yupay_evidence(self, telegram_id: int) -> dict:
        from modules.yupay_readiness import unknown
        owner = self.perms.require_owner(telegram_id)
        if self.config.mock_mode is not False or self.plugin_manager is None:
            return unknown("diagnostic_unavailable")
        ctx = self._plugin_ctx(telegram_id)
        if not ctx.is_owner or ctx.user_id != owner.id or ctx.team_role:
            return unknown("owner_required")
        result = await self.plugin_manager.owner_yupay_evidence(ctx)
        if self.perms.require_owner(telegram_id).id != owner.id:
            return unknown("owner_changed")
        return result

    async def miniapp_plugin_yupay_me(self, telegram_id: int) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        result = await self.plugin_manager.yupay_me(ctx)
        current = self._plugin_ctx(telegram_id)
        if (current.user_id, current.team_role, current.scope.connection_id) != (ctx.user_id, ctx.team_role, ctx.scope.connection_id):
            raise PluginError("connection_changed", "Контекст магазина изменился.", status=409)
        return result
    async def miniapp_plugin_yupay_catalog(self, telegram_id: int, *, force_refresh: bool = False, game=None) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        result = await self.plugin_manager.yupay_catalog(ctx, force_refresh=force_refresh, reauthorize=lambda: self._plugin_ctx(telegram_id), **({"game": game} if game else {}))
        current = self._plugin_ctx(telegram_id)
        if (current.user_id, current.team_role, current.scope.connection_id) != (ctx.user_id, ctx.team_role, ctx.scope.connection_id):
            raise PluginError("connection_changed", "Контекст магазина изменился; откройте каталог повторно.")
        return result
    async def miniapp_plugin_yupay_estimate(self, telegram_id: int, body: dict) -> dict:
        """Cached product estimate. No refresh, payment, credentials or writes."""
        from modules.catalogue_estimate import estimate_catalogue_product
        from core.permissions import AccessDenied

        def authorize_estimate():
            ctx = self._plugin_ctx(telegram_id)
            profit = self.perms.authorize(telegram_id, Feature.PROFIT, audit=False)
            if (ctx.user_id, ctx.team_role, ctx.scope.connection_id) != (
                    profit.user_id, profit.team_role, profit.scope.connection_id):
                raise AccessDenied("comparison_access", "Проверьте доступ к прибыли и магазину.")
            return ctx

        return await asyncio.to_thread(estimate_catalogue_product, authorize_estimate(), body,
                                       reauthorize=authorize_estimate)

    async def miniapp_plugin_foxreload_connect(self, telegram_id: int, api_key: str) -> dict:
        return await self.plugin_manager.connect_foxreload(self._plugin_ctx(telegram_id), api_key,
            reauthorize=lambda: self.perms.authorize(telegram_id, Feature.PLUGINS, audit=False))
    async def miniapp_plugin_foxreload_me(self, telegram_id: int) -> dict:
        return await self.plugin_manager.foxreload_me(self._plugin_ctx(telegram_id))
    async def miniapp_plugin_foxreload_catalog(self, telegram_id: int, *, game: str | None = None,
                                                 force_refresh: bool = False) -> dict:
        return await self.plugin_manager.foxreload_catalog(
            self._plugin_ctx(telegram_id), game=game, force_refresh=force_refresh)
    async def miniapp_plugin_foxreload_category_products(self, telegram_id: int, category_id: str, *,
                                                          force_refresh: bool = False) -> dict:
        return await self.plugin_manager.foxreload_category_products(
            self._plugin_ctx(telegram_id), category_id, force_refresh=force_refresh)
    async def miniapp_plugin_resellcodes_connect(self, telegram_id: int, api_key: str) -> dict:
        return await self.plugin_manager.connect_resellcodes(self._plugin_ctx(telegram_id), api_key,
            reauthorize=lambda: self.perms.authorize(telegram_id, Feature.PLUGINS, audit=False))
    async def miniapp_plugin_resellcodes_me(self, telegram_id: int) -> dict:
        return await self.plugin_manager.resellcodes_me(self._plugin_ctx(telegram_id))
    async def miniapp_plugin_resellcodes_catalog(self, telegram_id: int, *, game: str | None = None,
                                                  family: str = "topups", force_refresh: bool = False) -> dict:
        return await self.plugin_manager.resellcodes_catalog(
            self._plugin_ctx(telegram_id), game=game, family=family, force_refresh=force_refresh)
    async def miniapp_plugin_resellcodes_category_offers(self, telegram_id: int, category_id: str, *,
                                                          family: str = "topups",
                                                          force_refresh: bool = False) -> dict:
        return await self.plugin_manager.resellcodes_category_offers(
            self._plugin_ctx(telegram_id), category_id, family=family, force_refresh=force_refresh)
    async def miniapp_plugin_g2bulk_catalog(self, telegram_id: int, *, force_refresh: bool = False) -> dict:
        return await self.plugin_manager.g2bulk_catalog(self._plugin_ctx(telegram_id), force_refresh=force_refresh)

    async def miniapp_steam_gifts(self, telegram_id: int, action: str, params: dict) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        try:
            return await self.plugin_manager.steam_gifts.execute(ctx, action, params, "")
        except CatalogError as exc:
            code = {429: "rate_limited", 404: "game_not_found"}.get(exc.status, "catalog_unavailable")
            message = {429: "Слишком много запросов. Повторите позже.", 404: "Игра не найдена."}
            raise PluginError(code, message.get(exc.status, "Каталог Steam временно недоступен."),
                              status=exc.status, retry_after=exc.retry_after) from None

    async def miniapp_steamru_gifts(self, telegram_id: int, action: str, params: dict, *, family: str = "gifts") -> dict:
        ctx = self._plugin_ctx(telegram_id)
        try:
            return await self.plugin_manager.steamru_gifts.execute(ctx, action, params, family=family)
        except CatalogError as exc:
            messages = {409: ("catalog_connection", "Проверьте сохранённое подключение Steam.ru и выбранный магазин."),
                        401: ("provider_auth", "Steam.ru отклонил сохранённый ключ."),
                        403: ("provider_forbidden", "Steam.ru отклонил доступ. Проверьте права и IP сервера."),
                        429: ("rate_limited", "Steam.ru ограничил запросы. Повторите позже."),
                        404: ("game_not_found", "Игра недоступна в вашем каталоге Steam.ru.")}
            code, message = messages.get(exc.status, ("catalog_unavailable", "Каталог Steam.ru временно недоступен."))
            status = 502 if exc.status in (401, 403) else exc.status
            raise PluginError(code, message, status=status, retry_after=exc.retry_after) from None

    async def miniapp_comparison_catalog(self, telegram_id: int, body: dict) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        if not isinstance(body, dict) or set(body) - {"provider", "game", "action", "token", "shop", "api_secret", "country_code"}:
            raise ValueError("Некорректный запрос каталога.")
        if body.get("shop") != str(ctx.scope.connection_id or 0):
            raise ValueError("Магазин изменился. Обновите сравнение.")
        return await manage_catalog(ctx, self.plugin_manager.secrets, body.get("provider"),
                                    body.get("game"), body.get("action"), body.get("token", ""),
                                    body.get("api_secret", ""), body.get("country_code"),
                                    reauthorize=lambda: self.perms.authorize(telegram_id, Feature.PLUGINS, audit=False))

    async def miniapp_refresh_prices(self, telegram_id: int, body: dict) -> dict:
        return await refresh_prices(self, telegram_id, body)

    def miniapp_plugin_provider_comparison(self, telegram_id: int, game: str,
                                           g2bulk_currency: str | None = None) -> dict:
        """Compare cached catalogues using the authenticated user's scope."""
        ctx = self._plugin_ctx(telegram_id)
        result = compare_cached_provider_catalogs(ctx, game, g2bulk_currency_override=g2bulk_currency)
        result["item_scope"] = item_scope(ctx) if ctx.team_role is None else None
        return result

    async def miniapp_supplier_item(self, telegram_id: int, body: dict) -> dict:
        return await comparison_item(self, telegram_id, body)

    async def miniapp_plugin_kosell_mappings(self, telegram_id: int) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            raise ConnectionNotFound("Подключите аккаунт Playerok.")
        return {"mappings": self.repo.list_kosell_mappings(ctx.user_id, connection_id),
                "fulfillments": self.repo.list_kosell_fulfillments(ctx.user_id, connection_id, 30)}
    async def miniapp_plugin_kosell_mapping_add(self, telegram_id: int, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) != {"playerok_item_id", "kosell_product_id", "duration_hours", "currency"}:
            raise ValueError("invalid_kosell_mapping")
        ctx, connection_id, client = await self._api(telegram_id, Feature.PLUGINS)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if connection_id is None or ctx.scope.connection_id != connection_id:
            raise ConnectionNotFound("Подключите и выберите аккаунт Playerok.")
        item_id = str(payload.get("playerok_item_id") or "").strip()
        if not item_id or len(item_id) > 128:
            raise ValueError("Укажите ID своего объявления Playerok.")
        # The Playerok adapter enforces ownership on get_item; mapping public competitor IDs is rejected.
        await client.get_item(item_id)
        try:
            product_id, hours = int(payload["kosell_product_id"]), int(payload["duration_hours"])
        except (ValueError, TypeError):
            raise ValueError("Некорректный товар KOSell или срок аренды.") from None
        currency = str(payload["currency"]).upper()
        result = await asyncio.to_thread(self.repo.save_kosell_mapping, ctx.user_id, connection_id,
                                         item_id, product_id, hours, currency)
        await asyncio.to_thread(ctx.scope.log, "plugin_kosell_mapping", "ok", f"item={item_id};product={product_id};hours={hours}")
        return result
    def miniapp_plugin_kosell_mapping_remove(self, telegram_id: int, item_id: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            raise ConnectionNotFound("Подключите аккаунт Playerok.")
        removed = self.repo.delete_kosell_mapping(ctx.user_id, connection_id, item_id)
        if not removed:
            raise ValueError("Mapping не найден в выбранном аккаунте.")
        return {"removed": True}
    async def miniapp_plugin_kosell_fulfillment_retry(self, telegram_id: int, deal_id: str) -> dict:
        ctx, connection_id, client = await self._api(telegram_id, Feature.PLUGINS)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if connection_id is None or ctx.scope.connection_id != connection_id:
            raise ConnectionNotFound("Переключитесь на аккаунт Playerok, где была оформлена сделка.")
        row = await asyncio.to_thread(self.repo.get_kosell_fulfillment, ctx.user_id, connection_id, str(deal_id))
        if row is None or row["status"] != "waiting":
            raise ValueError("Повторная проверка доступна только для ожидающей подготовки аренды.")
        deal = {"direction": "OUT", "status": "PAID", "item_id": row["playerok_item_id"],
                "playerok_deal_id": row["playerok_deal_id"], "chat_id": row["chat_id"], "buyer_id": row["buyer_id"]}
        return await self.plugin_manager.kosell_auto_fulfill(ctx, client, deal)
    async def miniapp_plugin_kosell_offline_status(self, telegram_id: int) -> dict:
        return await self.plugin_manager.kosell_offline_subscription(self._plugin_ctx(telegram_id))
    async def miniapp_plugin_kosell_offline_catalog(self, telegram_id: int, search: str = "") -> dict:
        return await self.plugin_manager.kosell_offline_catalog(self._plugin_ctx(telegram_id), search)
    async def miniapp_plugin_kosell_offline_library(self, telegram_id: int, buyer_ref: str | None = None) -> dict:
        return await self.plugin_manager.kosell_offline_library(self._plugin_ctx(telegram_id), buyer_ref)
    async def miniapp_plugin_kosell_offline_account(self, telegram_id: int, product_id: int, buyer_ref: str) -> dict:
        return await self.plugin_manager.kosell_offline_account(self._plugin_ctx(telegram_id), product_id, buyer_ref)
    async def miniapp_plugin_kosell_offline_buyers(self, telegram_id: int, search: str = "",
                                                  before: int | None = None) -> dict:
        return await self.plugin_manager.kosell_offline_buyers(
            self._plugin_ctx(telegram_id), search=search, limit=50, before=before)
    async def miniapp_plugin_kosell_offline_quote(self, telegram_id: int, currency: str = "RUB") -> dict:
        return await self.plugin_manager.kosell_offline_subscription_quote(self._plugin_ctx(telegram_id), currency)
    async def miniapp_plugin_kosell_offline_purchase(self, telegram_id: int, quote_id: str,
                                                     operation_key: str) -> dict:
        return await self.plugin_manager.kosell_offline_subscription_purchase(
            self._plugin_ctx(telegram_id), quote_id, operation_key)
    async def miniapp_plugin_kosell_offline_auto_renew(self, telegram_id: int, enabled: bool) -> dict:
        return await self.plugin_manager.kosell_offline_auto_renew(self._plugin_ctx(telegram_id), enabled)
    async def miniapp_plugin_kosell_offline_mappings(self, telegram_id: int) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            raise ConnectionNotFound("Подключите аккаунт Playerok.")
        return {"mappings": self.repo.list_kosell_offline_mappings(ctx.user_id, connection_id),
                "fulfillments": self.repo.list_kosell_offline_fulfillments(ctx.user_id, connection_id, 30)}
    async def miniapp_plugin_kosell_offline_mapping_add(self, telegram_id: int, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) != {"playerok_item_id", "kosell_product_id"}:
            raise ValueError("invalid_kosell_offline_mapping")
        ctx, connection_id, client = await self._api(telegram_id, Feature.PLUGINS)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if connection_id is None or ctx.scope.connection_id != connection_id:
            raise ConnectionNotFound("Подключите и выберите аккаунт Playerok.")
        item_id = str(payload.get("playerok_item_id") or "").strip()
        if not item_id or len(item_id) > 128:
            raise ValueError("Укажите ID своего объявления Playerok.")
        await client.get_item(item_id)  # strict ownership check, not a public listing lookup
        try:
            product_id = int(payload["kosell_product_id"])
        except (TypeError, ValueError):
            raise ValueError("Некорректный ID игры KOSell Offline.") from None
        if product_id <= 0:
            raise ValueError("Некорректный ID игры KOSell Offline.")
        result = await asyncio.to_thread(self.repo.save_kosell_offline_mapping,
            ctx.user_id, connection_id, item_id, product_id)
        await asyncio.to_thread(ctx.scope.log, "plugin_kosell_offline_mapping", "ok",
                                f"item={item_id};product={product_id}")
        return result
    def miniapp_plugin_kosell_offline_mapping_remove(self, telegram_id: int, item_id: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            raise ConnectionNotFound("Подключите аккаунт Playerok.")
        if not self.repo.delete_kosell_offline_mapping(ctx.user_id, connection_id, item_id):
            raise ValueError("Offline mapping не найден в выбранном аккаунте.")
        return {"removed": True}
    async def miniapp_plugin_kosell_offline_fulfillment_retry(self, telegram_id: int, deal_id: str) -> dict:
        ctx, connection_id, client = await self._api(telegram_id, Feature.PLUGINS)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if connection_id is None or ctx.scope.connection_id != connection_id:
            raise ConnectionNotFound("Переключитесь на аккаунт Playerok, где была оформлена сделка.")
        row = await asyncio.to_thread(self.repo.get_kosell_offline_fulfillment,
                                      ctx.user_id, connection_id, str(deal_id))
        if row is None or row["status"] not in {"started", "waiting", "unknown"}:
            raise ValueError("Повторная проверка недоступна для текущего статуса Offline-выдачи.")
        if row["status"] == "unknown" and row.get("issue_id"):
            raise ValueError("Результат отправки уже неизвестен. Сначала проверьте чат Playerok вручную; автоматическая повторная отправка запрещена.")
        return await self.plugin_manager.kosell_offline_resume_fulfillment(
            ctx, client, str(deal_id), created=False)
    async def miniapp_plugin_kosell_offline_guard_rules(self, telegram_id: int, issue_id: int,
                                                        buyer_ref: str) -> dict:
        return await self.plugin_manager.kosell_offline_guard_rules(
            self._plugin_ctx(telegram_id), issue_id, buyer_ref)
    async def miniapp_plugin_kosell_offline_guard(self, telegram_id: int, issue_id: int,
                                                  buyer_ref: str, operation_key: str) -> dict:
        result = await self.plugin_manager.kosell_offline_guard(
            self._plugin_ctx(telegram_id), issue_id, buyer_ref, operation_key)
        return result
    async def miniapp_plugin_kosell_balance(self, telegram_id: int) -> dict:
        return await self.plugin_manager.kosell_balance(self._plugin_ctx(telegram_id))
    async def miniapp_plugin_kosell_catalog(self, telegram_id: int, search: str = "", currency: str = "RUB",
                                            force_refresh: bool = False) -> dict:
        return await self.plugin_manager.kosell_catalog(
            self._plugin_ctx(telegram_id), search, currency, force_refresh=force_refresh
        )
    async def miniapp_plugin_kosell_quote(self, telegram_id: int, product_id: int, hours: int) -> dict:
        return await self.plugin_manager.kosell_quote(self._plugin_ctx(telegram_id), product_id, hours)

    async def miniapp_plugin_kosell_rent_preview(self, telegram_id: int, product_id: int, hours: int,
                                                 currency: str) -> dict:
        if (isinstance(product_id, bool) or not isinstance(product_id, int) or product_id <= 0
                or isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 720
                or currency not in {"RUB", "USD"}):
            raise ValueError("invalid_kosell_rent_preview")
        ctx = self._plugin_ctx(telegram_id)
        revision = kosell_connection_revision(ctx)
        quote = await self.plugin_manager.kosell_quote(ctx, product_id, hours)
        if kosell_connection_revision(self._plugin_ctx(telegram_id)) != revision:
            raise ValueError("kosell_confirmation_stale")
        prices = self._kosell_quote_prices(quote)
        binding = {"product_id": int(product_id), "hours": int(hours), "currency": currency}
        token = self._kosell_store_confirmation(telegram_id, ctx, "rent", binding, prices, revision)
        return {"ready": True, "confirmation_token": token, "expires_in": 300,
                "product_id": int(product_id), "hours": int(hours), "currency": currency,
                "prices": prices, "quote": quote,
                "message": "Проверьте стоимость. Баланс KOSell спишется только после подтверждения."}

    async def miniapp_plugin_kosell_rent(self, telegram_id: int, confirmation_token: str,
                                         operation_key: str, max_price: str) -> dict:
        cap = normalize_kosell_cap(max_price)
        token = str(confirmation_token or "").strip()
        # Parse binding only after finding the pending row (token lookup is user-bound).
        pending_row = self._kosell_pending().get(token)
        if not pending_row or pending_row.get("telegram_id") != int(telegram_id):
            raise ValueError("kosell_confirmation_missing")
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", str(operation_key or "")):
            raise ValueError("invalid_kosell_rent")
        binding = dict(pending_row.get("binding") or {})
        if set(binding) != {"product_id", "hours", "currency"}:
            raise ValueError("kosell_confirmation_mismatch")
        ctx = self._plugin_ctx(telegram_id)
        row = self._kosell_take_confirmation(telegram_id, token, "rent", binding)
        revision = kosell_connection_revision(ctx)
        if int(ctx.user_id) != int(row.get("user_id", -1)) or row.get("revision") != revision:
            raise ValueError("kosell_confirmation_stale")
        quote = await self.plugin_manager.kosell_quote(
            ctx, int(binding["product_id"]), int(binding["hours"]))
        if self._kosell_quote_prices(quote) != row.get("prices"):
            raise ValueError("kosell_price_changed: стоимость изменилась после расчёта. Ничего не списано; создайте расчёт заново.")
        ctx = self._plugin_ctx(telegram_id)
        if kosell_connection_revision(ctx) != revision:
            raise ValueError("kosell_confirmation_stale")
        return await self.plugin_manager.kosell_rent(
            ctx, int(binding["product_id"]), int(binding["hours"]),
            str(binding["currency"]), str(operation_key), expected_revision=revision, max_price=cap)

    async def miniapp_plugin_kosell_operation_retry(self, telegram_id: int, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_retry_operation(self._plugin_ctx(telegram_id), operation_key)
    async def miniapp_plugin_kosell_active(self, telegram_id: int) -> dict:
        return await self.plugin_manager.kosell_active(self._plugin_ctx(telegram_id))
    async def miniapp_plugin_kosell_credentials(self, telegram_id: int, rental_uid: str) -> dict:
        return await self.plugin_manager.kosell_credentials(self._plugin_ctx(telegram_id), rental_uid)
    async def miniapp_plugin_kosell_delivery(self, telegram_id: int, rental_uid: str) -> dict:
        return await self.plugin_manager.kosell_delivery(self._plugin_ctx(telegram_id), rental_uid)
    async def miniapp_plugin_kosell_extend_quote(self, telegram_id: int, rental_uid: str, hours: int) -> dict:
        return await self.plugin_manager.kosell_extend_quote(self._plugin_ctx(telegram_id), rental_uid, hours)

    async def miniapp_plugin_kosell_extend_preview(self, telegram_id: int, rental_uid: str,
                                                   hours: int, currency: str) -> dict:
        rental_uid = str(rental_uid or "").strip()
        if (not rental_uid or len(rental_uid) > 160 or any(ch in rental_uid for ch in ("/", "\\", "\x00"))
                or isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 720
                or currency not in {"RUB", "USD"}):
            raise ValueError("invalid_kosell_extend_preview")
        ctx = self._plugin_ctx(telegram_id)
        revision = kosell_connection_revision(ctx)
        quote = await self.plugin_manager.kosell_extend_quote(ctx, rental_uid, hours)
        if kosell_connection_revision(self._plugin_ctx(telegram_id)) != revision:
            raise ValueError("kosell_confirmation_stale")
        prices = self._kosell_quote_prices(quote)
        binding = {"rental_uid": rental_uid, "hours": int(hours), "currency": currency}
        token = self._kosell_store_confirmation(telegram_id, ctx, "extend", binding, prices, revision)
        return {"ready": True, "confirmation_token": token, "expires_in": 300,
                "rental_uid": rental_uid, "hours": int(hours), "currency": currency,
                "prices": prices, "quote": quote,
                "message": "Проверьте стоимость. Баланс KOSell спишется только после подтверждения."}

    async def miniapp_plugin_kosell_extend(self, telegram_id: int, confirmation_token: str,
                                           operation_key: str, max_price: str,
                                           *, expected_rental_uid: str | None = None) -> dict:
        cap = normalize_kosell_cap(max_price)
        token = str(confirmation_token or "").strip()
        pending_row = self._kosell_pending().get(token)
        if not pending_row or pending_row.get("telegram_id") != int(telegram_id):
            raise ValueError("kosell_confirmation_missing")
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", str(operation_key or "")):
            raise ValueError("invalid_kosell_extend")
        binding = dict(pending_row.get("binding") or {})
        if (set(binding) != {"rental_uid", "hours", "currency"}
                or (expected_rental_uid is not None and binding["rental_uid"] != expected_rental_uid)):
            raise ValueError("kosell_confirmation_mismatch")
        ctx = self._plugin_ctx(telegram_id)
        row = self._kosell_take_confirmation(telegram_id, token, "extend", binding)
        revision = kosell_connection_revision(ctx)
        if int(ctx.user_id) != int(row.get("user_id", -1)) or row.get("revision") != revision:
            raise ValueError("kosell_confirmation_stale")
        quote = await self.plugin_manager.kosell_extend_quote(
            ctx, str(binding["rental_uid"]), int(binding["hours"]))
        if self._kosell_quote_prices(quote) != row.get("prices"):
            raise ValueError("kosell_price_changed: стоимость изменилась после расчёта. Ничего не списано; создайте расчёт заново.")
        ctx = self._plugin_ctx(telegram_id)
        if kosell_connection_revision(ctx) != revision:
            raise ValueError("kosell_confirmation_stale")
        return await self.plugin_manager.kosell_extend(
            ctx, str(binding["rental_uid"]), int(binding["hours"]),
            str(binding["currency"]), str(operation_key), expected_revision=revision, max_price=cap)

    async def miniapp_plugin_kosell_terminate(self, telegram_id: int, rental_uid: str,
                                              operation_key: str) -> dict:
        return await self.plugin_manager.kosell_terminate(self._plugin_ctx(telegram_id), rental_uid, operation_key)

    async def miniapp_plugin_kosell_rotate_password(self, telegram_id: int, rental_uid: str,
                                                   operation_key: str, confirm: bool = False) -> dict:
        if confirm is not True:
            raise ValueError("explicit_rotation_confirmation_required")
        return await self.plugin_manager.kosell_rotate_password(
            self._plugin_ctx(telegram_id), rental_uid, operation_key)
    async def miniapp_plugin_kosell_rotate_password_status(self, telegram_id: int, rental_uid: str) -> dict:
        return await self.plugin_manager.kosell_rotate_password_status(self._plugin_ctx(telegram_id), rental_uid)
    async def miniapp_plugin_kosell_full_logout(self, telegram_id: int, rental_uid: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_full_logout(self._plugin_ctx(telegram_id), rental_uid, operation_key)
    async def miniapp_plugin_kosell_full_logout_status(self, telegram_id: int, rental_uid: str) -> dict:
        return await self.plugin_manager.kosell_full_logout_status(self._plugin_ctx(telegram_id), rental_uid)
    async def miniapp_plugin_kosell_rockstar_code(self, telegram_id: int, rental_uid: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_rockstar_code(self._plugin_ctx(telegram_id), rental_uid, operation_key)
    async def miniapp_plugin_kosell_guard(self, telegram_id: int, rental_uid: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_guard_code(self._plugin_ctx(telegram_id), rental_uid, operation_key)
    def miniapp_plugin_operations(self, telegram_id: int, limit: int = 30) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        try:
            revision = kosell_connection_revision(ctx)
        except PluginError:
            revision = None
        result = []
        for operation in self.repo.list_plugin_operations(ctx.user_id, "kosell_rentals", limit):
            row = dict(operation)
            action, separator, tail = str(row["action"]).rpartition(":")
            bound = bool(separator and re.fullmatch(r"[a-f0-9]{64}", tail)
                         and action.startswith(("rent:", "extend:")))
            capped = False
            if not bound and separator:
                base, _, fingerprint = action.rpartition(":")
                if re.fullmatch(r"[a-f0-9]{64}", fingerprint) and base.startswith(("rent:", "extend:")):
                    try:
                        row["max_price"] = normalize_kosell_cap(tail)
                        action, tail, bound, capped = base, fingerprint, True, True
                    except ValueError:
                        pass
            if bound:
                row["action"] = action
            row["retryable"] = bool(capped and tail == revision and action.startswith("rent:")
                                    and row["status"] in {"started", "unknown"})
            result.append(row)
        return {"operations": result}
    def miniapp_plugin_disconnect(self, telegram_id: int, plugin_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        if plugin_key not in {"kosell_rentals", "yupay_reseller", "foxreload_rest", "resellcodes_rest"}:
            raise ValueError("Неизвестный плагин.")
        if plugin_key in {"resellcodes_rest", "foxreload_rest"}:
            return {"disconnected": self.plugin_manager.disconnect(ctx, plugin_key,
                reauthorize=lambda: self.perms.authorize(telegram_id, Feature.PLUGINS, audit=False))}
        return {"disconnected": self.plugin_manager.disconnect(ctx, plugin_key)}
