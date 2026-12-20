"""Плагины провайдеров (KOSell, YuPay, ReSellCodes, FoxReload, G2Bulk) в Mini App (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Ключи провайдеров живут в SecretStore и не возвращаются в ответах; ошибки провайдера
не маскируются под успех, платёжные/торговые операции не повторяются автоматически.
"""
from __future__ import annotations

import asyncio
import logging

from core.connections import ConnectionNotFound
from core.permissions import Feature, UserContext
from modules.provider_comparison import compare_cached_provider_catalogs

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class PluginOpsMixin:
    def _plugin_ctx(self, telegram_id: int) -> UserContext:
        if self.plugin_manager is None:
            raise ValueError("Plugin Manager не подключён.")
        return self.perms.authorize(telegram_id, Feature.PLUGINS)
    async def miniapp_plugin_kosell_connect(self, telegram_id: int, api_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return await self.plugin_manager.connect_kosell(ctx, api_key)
    async def miniapp_plugin_yupay_connect(self, telegram_id: int, api_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return await self.plugin_manager.connect_yupay(ctx, api_key)
    async def miniapp_plugin_yupay_me(self, telegram_id: int) -> dict:
        return await self.plugin_manager.yupay_me(self._plugin_ctx(telegram_id))
    async def miniapp_plugin_yupay_catalog(self, telegram_id: int, *, force_refresh: bool = False) -> dict:
        return await self.plugin_manager.yupay_catalog(self._plugin_ctx(telegram_id), force_refresh=force_refresh)
    async def miniapp_plugin_foxreload_connect(self, telegram_id: int, api_key: str) -> dict:
        return await self.plugin_manager.connect_foxreload(self._plugin_ctx(telegram_id), api_key)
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
        return await self.plugin_manager.connect_resellcodes(self._plugin_ctx(telegram_id), api_key)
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
    def miniapp_plugin_provider_comparison(self, telegram_id: int, game: str,
                                           g2bulk_currency: str | None = None) -> dict:
        """Compare cached catalogues using the authenticated user's scope."""
        return compare_cached_provider_catalogs(self._plugin_ctx(telegram_id), game,
                                                g2bulk_currency_override=g2bulk_currency)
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
    async def miniapp_plugin_kosell_rent(self, telegram_id: int, product_id: int, hours: int,
                                         currency: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_rent(self._plugin_ctx(telegram_id), product_id, hours,
                                                    currency, operation_key)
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
    async def miniapp_plugin_kosell_extend(self, telegram_id: int, rental_uid: str, hours: int,
                                           currency: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_extend(self._plugin_ctx(telegram_id), rental_uid, hours,
                                                      currency, operation_key)
    async def miniapp_plugin_kosell_terminate(self, telegram_id: int, rental_uid: str,
                                              operation_key: str) -> dict:
        return await self.plugin_manager.kosell_terminate(self._plugin_ctx(telegram_id), rental_uid, operation_key)
    async def miniapp_plugin_kosell_rotate_password(self, telegram_id: int, rental_uid: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_rotate_password(self._plugin_ctx(telegram_id), rental_uid, operation_key)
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
        return {"operations": self.repo.list_plugin_operations(ctx.user_id, "kosell_rentals", limit)}
    def miniapp_plugin_disconnect(self, telegram_id: int, plugin_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        if plugin_key not in {"kosell_rentals", "yupay_reseller", "foxreload_rest", "resellcodes_rest"}:
            raise ValueError("Неизвестный плагин.")
        return {"disconnected": self.plugin_manager.disconnect(ctx, plugin_key)}
