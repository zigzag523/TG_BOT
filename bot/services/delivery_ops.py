"""Автовыдача и склады (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Содержимое выдачи никогда не возвращается в ответах и логах; выдача не выполняется
повторно при неизвестном результате — сначала проверяется состояние сделки.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta

from bot.replies import DENIED_OWNER, GENERIC_ERROR, Reply
from core.deal_safety import QUANTITY_NOTICE, QUANTITY_REVIEW
from core.permissions import AccessDenied, Feature
from core.stock_identity import StockImportError, StockLot
from database.models import Plan
from database.repository import iso
from modules.customer_delivery import NAME_PREFIX, CustomerDeliveryError

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


NAME_LOOKUP_SECONDS = 3


class DeliveryOpsMixin:
    async def miniapp_stock_observed(self, telegram_id: int, connection_id: int) -> dict:
        """Read-only stock planning snapshot; no Playerok calls or mutations."""
        def current():
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY, audit=False)
            if (ctx.team_role is not None or ctx.telegram_id != telegram_id
                    or ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id != connection_id):
                raise PermissionError()
            shop = ctx.scope.get_connection(connection_id)
            if (not shop or shop.id != connection_id or shop.user_id != ctx.user_id
                    or shop.status != "active" or not shop.credentials_ref
                    or not shop.credentials_ref.strip()
                    or not shop.playerok_account_id
                    or shop.playerok_account_id != shop.playerok_account_id.strip()):
                raise PermissionError()
            return ctx, shop

        def snapshot():
            ctx, shop = current()
            now = self.repo.clock()
            start, end = iso(now - timedelta(days=30)), iso(now)
            data = ctx.scope.customer_delivery_stock_observed(start, end, shop.playerok_account_id)
            latest, latest_shop = current()
            if (latest.user_id, latest.telegram_id, latest.team_role, latest.scope.connection_id,
                    latest_shop.playerok_account_id, latest_shop.credentials_ref) != (
                    ctx.user_id, ctx.telegram_id, ctx.team_role, ctx.scope.connection_id,
                    shop.playerok_account_id, shop.credentials_ref):
                raise PermissionError()
            return {**data, "connection_id": connection_id, "period_start": start, "period_end": end,
                    "coverage": "partial", "automatic_runway": None}

        if type(connection_id) is not int or connection_id <= 0:
            raise ValueError("invalid_connection_id")
        return await asyncio.to_thread(snapshot)

    async def miniapp_delivery_state(self, telegram_id: int) -> dict:
        """Метаданные шаблонов и проблемных выдач; содержимое секретов не читается и не возвращается."""
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None or ctx.scope.connection_id is None:
            return {"available": False, "templates": [], "attention": []}
        rows = await self.customer_delivery.list_items(ctx)
        stock_rows = await asyncio.to_thread(ctx.scope.customer_delivery_stock_summary)
        coverage = getattr(ctx.scope, "customer_delivery_stock_unverified", None)
        unverified = await asyncio.to_thread(coverage) if callable(coverage) else 0
        stock_by_template = {str(row["item_id"]): row for row in stock_rows}
        stock_ids_by_template = (await asyncio.to_thread(ctx.scope.delivery_stock_preview)
                                 if any(row.get("available") for row in stock_rows) else {})
        specific_item_ids = [str(row.get("item_id") or "") for row in rows
                             if row.get("item_id") and row.get("item_id") != "*"
                             and not str(row.get("item_id") or "").startswith(NAME_PREFIX)]
        name_reader = getattr(ctx.scope, "items_cache_names", None)
        cached_names = (await asyncio.to_thread(name_reader, specific_item_ids)
                        if callable(name_reader) else {})

        # Старые шаблоны могли быть созданы до заполнения items_cache. Для таких
        # записей получаем название из Playerok по ID; get_item в адаптере проверяет
        # владельца карточки, поэтому чужое название не попадёт в шаблон.
        missing_names = [item_id for item_id in specific_item_ids
                         if not str(cached_names.get(item_id) or "").strip()]
        api_reader = getattr(self, "_api", None)
        cache_rows: list[dict] = []
        if missing_names and callable(api_reader):
            try:
                async with asyncio.timeout(NAME_LOOKUP_SECONDS):
                    _, connection_id, client = await api_reader(telegram_id, Feature.AUTO_DELIVERY)
                    if connection_id == ctx.scope.connection_id:
                        for item_id in missing_names[:4]:
                            item = await client.get_item(item_id)
                            if not isinstance(item, dict) or str(item.get("id") or "") != item_id:
                                continue
                            name = str(item.get("name") or "").strip()[:180]
                            if name:
                                cached_names[item_id] = name
                                cache_rows.append({key: item.get(key) for key in (
                                    "id", "name", "price", "status", "created_at", "approval_date"
                                )})
                if cache_rows:
                    await asyncio.to_thread(ctx.scope.items_cache_upsert, cache_rows)
            except Exception as error:  # noqa: BLE001 — локальные шаблоны доступны даже без Playerok
                log.debug("Delivery template names unavailable: %s", type(error).__name__)
        templates = []
        for row in rows:
            item_id = str(row.get("item_id") or "")[:128]
            if item_id == "*":
                label, kind = "Общий шаблон", "global"
            elif item_id.startswith(NAME_PREFIX):
                label, kind = f"Название содержит: {item_id[len(NAME_PREFIX):]}"[:150], "name"
            else:
                product_name = cached_names.get(item_id)
                label, kind = (str(product_name)[:140], "item") if product_name else (f"Товар {item_id}", "item")
            templates.append({
                "product_name": cached_names.get(item_id, "") if kind == "item" else "",
                "item_id": item_id, "label": label, "kind": kind,
                "revision": row.get("revision") if ctx.team_role is None and kind == "item" else None,
                "enabled": bool(row.get("enabled")), "stock_left": row.get("stock_left"),
                "stock_mode": str(row.get("stock_mode") or "static"),
                "pool": {key: int(stock_by_template.get(item_id, {}).get(key, 0))
                         for key in ("available", "reserved", "sent", "unknown", "abandoned", "quarantined")},
                "available_stock": [{"id": int(entry["id"]), "created_at": entry["created_at"]}
                                    for entry in stock_ids_by_template.get(item_id, [])],
                "updated_at": row.get("updated_at"),
            })
        attention = await asyncio.to_thread(ctx.scope.customer_deliveries_needing_attention)
        settings_reader = getattr(ctx.scope, "get_settings", None)
        delivery_settings = await asyncio.to_thread(settings_reader) if callable(settings_reader) else {}
        return {
            "available": True, "connection_id": ctx.scope.connection_id, "stock_unverified": unverified,
            "auto_pause_on_empty": isinstance(delivery_settings, dict) and delivery_settings.get("stock_auto_pause") is True,
            "templates": templates,
            "attention": [{
                "deal_id": str(row.get("playerok_deal_id") or "")[:100],
                "item_id": str(row.get("item_id") or "")[:128],
                "status": str(row.get("status") or "")[:24],
                "updated_at": row.get("updated_at"),
            } for row in attention[:20]],
        }
    async def miniapp_delivery_set_auto_pause(self, telegram_id: int, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("enabled_must_be_boolean")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        await asyncio.to_thread(ctx.scope.update_settings, {"stock_auto_pause": enabled})
        await asyncio.to_thread(ctx.scope.log, "customer_delivery_auto_pause_setting", "ok",
                                f"enabled={int(enabled)}")
        return {"enabled": enabled, "message": "Автопауза правила автовыдачи включена." if enabled
                else "Автопауза правила автовыдачи выключена."}
    async def miniapp_delivery_save_template(self, telegram_id: int, item_id: str, payload: str) -> dict:
        """Сохраняет шаблон через CustomerDelivery и SecretStore, не записывая текст в БД/логи."""
        if not isinstance(item_id, str) or not isinstance(payload, str):
            raise ValueError("invalid_delivery_template")
        key = item_id.strip()
        if not key or len(key) > 128:
            raise ValueError("invalid_delivery_item")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        if key.startswith(NAME_PREFIX):
            name_part = key[len(NAME_PREFIX):]
            saved = await self.customer_delivery.add_by_name(ctx, client, name_part, payload)
            key = NAME_PREFIX + saved
        else:
            await self.customer_delivery.add_item(ctx, client, key, payload)
        return {"saved": True, "item_id": key, "message": "Шаблон зашифрованно сохранён. Его содержимое не отображается в панели."}
    async def miniapp_delivery_toggle_template(self, telegram_id: int, item_id: str, enabled: bool) -> dict:
        if not isinstance(item_id, str) or not isinstance(enabled, bool):
            raise ValueError("invalid_delivery_toggle")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        changed = await self.customer_delivery.toggle_item(ctx, item_id, enabled)
        return {"changed": bool(changed), "enabled": enabled, "message": "Настройка обновлена." if changed else "Шаблон не найден."}
    async def miniapp_delivery_set_limit(self, telegram_id: int, item_id: str, left: int | None) -> dict:
        if not isinstance(item_id, str) or (left is not None and (isinstance(left, bool) or not isinstance(left, int))):
            raise ValueError("invalid_delivery_limit")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        changed = await self.customer_delivery.set_limit(ctx, item_id, left)
        return {"changed": bool(changed), "stock_left": left,
                "message": "Лимит обновлён." if changed else "Шаблон не найден."}
    async def miniapp_delivery_stock_import(self, telegram_id: int, item_id: str, raw_entries: str,
                                            connection_id: int, *, lot: StockLot = StockLot()) -> dict:
        if not isinstance(item_id, str) or not item_id.strip() or not isinstance(raw_entries, str):
            raise ValueError("invalid_delivery_stock_import")
        entries = [line.strip() for line in raw_entries.replace("\r", "").split("\n") if line.strip()]
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.AUTO_DELIVERY)
        if ctx.team_role is not None or ctx.telegram_id != telegram_id:
            raise PermissionError()
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        if type(connection_id) is not int or connection_id <= 0 or ctx.scope.connection_id != connection_id:
            raise StockImportError("stock_scope_changed")
        result = await self.customer_delivery.add_stock(ctx, item_id.strip(), entries, require_selected=True, lot=lot)
        return {"saved": True, **result, "message": f"Добавлено одноразовых позиций: {result['added']}."}
    async def miniapp_delivery_stock_clear(self, telegram_id: int, item_id: str) -> dict:
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("invalid_delivery_stock_template")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        removed = await self.customer_delivery.clear_stock(ctx, item_id.strip())
        return {"removed": int(removed), "message": f"Удалено неиспользованных позиций: {removed}. Зарезервированные и выданные позиции сохранены."}
    async def miniapp_delivery_stock_remove(self, telegram_id: int, stock_id: int) -> dict:
        if isinstance(stock_id, bool) or not isinstance(stock_id, int) or stock_id <= 0:
            raise ValueError("invalid_delivery_stock_id")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        removed = await self.customer_delivery.remove_stock(ctx, stock_id)
        return {"removed": bool(removed), "message": "Позиция удалена." if removed else "Позиция уже зарезервирована или не найдена."}
    async def miniapp_delivery_remove_template(self, telegram_id: int, item_id: str) -> dict:
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("invalid_delivery_item")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        removed = await self.customer_delivery.remove_item(ctx, item_id)
        return {"removed": bool(removed), "message": "Шаблон удалён." if removed else "Шаблон не найден."}
    async def customer_delivery_flip(self, telegram_id: int, item_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            rows = await self.customer_delivery.list_items(ctx)
            row = None
            if item_id.startswith("_row_") and item_id[5:].isdigit():
                index = int(item_id[5:]) - 1
                if 0 <= index < len(rows):
                    row = rows[index]
            else:
                row = next((r for r in rows if str(r["item_id"]) == item_id), None)
            if row is not None:
                await self.customer_delivery.toggle_item(ctx, str(row["item_id"]), not row["enabled"])
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        return await self.customer_delivery_list(telegram_id)
    def _delivery_settings(self, telegram_id: int):
        owner = self._owner(telegram_id)
        scope = self.repo.scope(owner.id)
        items = scope.get_settings().get("delivery_items")
        return scope, dict(items) if isinstance(items, dict) else {}
    def delivery_add(self, telegram_id: int, item_id: str, plan: str, days: str = "30") -> Reply:
        try:
            scope, items = self._delivery_settings(telegram_id)
            mapping = {"plan": Plan(plan.strip().upper()).value, "days": int(days)}
        except AccessDenied:
            return Reply(DENIED_OWNER)
        except ValueError:
            return Reply("Формат: /delivery_add ID_ТОВАРА ТАРИФ [ДНЕЙ]")
        if not item_id.strip() or not 1 <= mapping["days"] <= 3660:
            return Reply("Формат: /delivery_add ID_ТОВАРА ТАРИФ [ДНЕЙ]")
        items[item_id.strip()] = mapping
        scope.update_settings({"delivery_items": items})
        return Reply(f"✅ Товар {item_id.strip()} → {mapping['plan']} на {mapping['days']} дн.")
    def delivery_del(self, telegram_id: int, item_id: str) -> Reply:
        try:
            scope, items = self._delivery_settings(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        if items.pop(item_id.strip(), None) is None:
            return Reply("Такого товара нет в списке.")
        scope.update_settings({"delivery_items": items})
        return Reply("✅ Товар удалён из автовыдачи.")
    def delivery_list(self, telegram_id: int) -> Reply:
        try:
            scope, items = self._delivery_settings(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        on = scope.get_settings().get("delivery_enabled") is True
        lines = [f"📦 Автовыдача: {'ВКЛЮЧЕНА' if on else 'выключена'}"] + [
            f"• {i} → {m.get('plan')} {m.get('days')} дн." for i, m in items.items()]
        return Reply("\n".join(lines) if items else lines[0] + "\nТоваров нет: /delivery_add")
    def delivery_toggle(self, telegram_id: int, on: bool) -> Reply:
        try:
            scope, items = self._delivery_settings(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        if on and not items:
            return Reply("Сначала добавьте товар: /delivery_add ID_ТОВАРА ТАРИФ [ДНЕЙ]")
        scope.update_settings({"delivery_enabled": bool(on)})
        return Reply("✅ Автовыдача включена. Первую выдачу проверьте на отдельном тестовом товаре." if on
                     else "Автовыдача выключена.")
    async def delivery_manual(self, telegram_id: int, deal_id: str) -> Reply:
        try:
            self._owner(telegram_id)
            ctx = self.perms.authorize_basic(telegram_id)
            if self.delivery is None or not ctx.scope.list_connections():
                return Reply("Автовыдача недоступна: нет подключения Playerok.")
            parts = str(deal_id).strip().split()
            if not parts:
                return Reply("Формат: /deliver ID_СДЕЛКИ [CONFIRM]")
            confirm_unknown = len(parts) == 2 and parts[1].upper() == "CONFIRM"
            if len(parts) > 2 or (len(parts) == 2 and not confirm_unknown):
                return Reply("Для подтверждения повторной отправки используйте: /deliver ID_СДЕЛКИ CONFIRM")
            client = await self.connections.get_client(ctx)
            result = await self.delivery.manual(ctx, client, parts[0], confirm_unknown=confirm_unknown)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        except Exception as error:   # noqa: BLE001
            log.error("deliver: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        names = {"sent": "✅ Код отправлен.", "issued": "✅ Код выдан и отправлен.", "already_sent": "Код по этой сделке уже отправлен.",
                 "not_paid": "Сделка не оплачена или отменена — код не выдан.", "not_subscription_item": "Это не товар-подписка из списка.",
                 "check_failed": "Не удалось проверить сделку — код не выдан.", "no_chat": "Неизвестен чат сделки.",
                 QUANTITY_REVIEW: QUANTITY_NOTICE,
                 "needs_review": "⚠️ Результат прошлой отправки неизвестен. Сначала проверьте чат покупателя. Если код не получен, повторите: /deliver ID CONFIRM",
                 "chat_mismatch": "Чат сделки изменился. Повторная отправка заблокирована.",
                 "buyer_mismatch": "Покупатель сделки изменился. Повторная отправка заблокирована.",
                 "item_mismatch": "Товар сделки изменился. Повторная отправка заблокирована."}
        return Reply(names.get(result, f"Результат: {result}"))
    async def customer_delivery_add(self, telegram_id: int, item_id: str, payload: str) -> Reply:
        """item_id: один ID, несколько через пробел/запятую/перенос или «*» — общий шаблон для всех товаров."""
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.AUTO_DELIVERY)
            if self.customer_delivery is None:
                return Reply("Автовыдача недоступна.")
            ids = [i for i in re.split(r"[\s,;]+", str(item_id).strip()) if i]
            if len(ids) > 1:
                rep = await self.customer_delivery.add_many(ctx, client, " ".join(ids), payload)
                text = f"✅ Шаблон сохранён для товаров: {len(rep['ok'])}."
                if rep["failed"]:
                    text += f"\n⚠️ Не удалось ({len(rep['failed'])}):\n" + "\n".join(f"• {i}: {why}" for i, why in rep["failed"][:10])
                    if not rep["ok"]:
                        text = text.replace("✅", "🚫", 1)
                return Reply(text, delete_source=True)
            await self.customer_delivery.add_item(ctx, client, item_id, payload)
            kind = "общий шаблон для всех товаров" if str(item_id).strip() == "*" else "шаблон товара"
            return Reply(f"✅ Сохранено: {kind}. Текст в зашифрованном хранилище; сообщение с ним бот удаляет из чата.",
                         delete_source=True)
        except (AccessDenied, CustomerDeliveryError) as error:
            return Reply(f"🚫 {error}", delete_source=True)
        except Exception as error:
            log.error("customer_delivery_add: %s", type(error).__name__)
            return Reply(GENERIC_ERROR, delete_source=True)
    async def customer_delivery_add_by_name(self, telegram_id: int, name_part: str, payload: str) -> Reply:
        """Правило «название товара содержит X → выдать текст/ссылку»."""
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.AUTO_DELIVERY)
            if self.customer_delivery is None:
                return Reply("Автовыдача недоступна.")
            part = await self.customer_delivery.add_by_name(ctx, client, name_part, payload)
            return Reply(f"✅ Правило сохранено: название содержит «{part}». Текст в зашифрованном хранилище.",
                         delete_source=True)
        except (AccessDenied, CustomerDeliveryError) as error:
            return Reply(f"🚫 {error}", delete_source=True)
        except Exception as error:
            log.error("customer_delivery_add_by_name: %s", type(error).__name__)
            return Reply(GENERIC_ERROR, delete_source=True)
    async def customer_delivery_list(self, telegram_id: int, note: str = "") -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            if self.customer_delivery is None:
                return Reply("Автовыдача недоступна.")
            rows = await self.customer_delivery.list_items(ctx)
            how = ("📦 Автовыдача: после оплаты бот сам отправит покупателю ваш текст (логин/пароль/ключ).\n"
                   "🌐 «Общий шаблон» работает для всех товаров сразу. «Для товаров» — свой текст для одного или многих ID "
                   "(он важнее общего). Текст хранится зашифрованно.\n")
            add = (("🌐 Общий шаблон", "m:auto:dlg:cdall"),
                   ("➕ Для товаров (по ID)", "m:auto:dlg:cdadd"),
                   ("➕ По части названия", "m:auto:dlg:cdname"),
                   ("🔢 Настроить лимит выдач", "m:auto:dlg:cdlimit"))
            if not rows:
                return Reply((note + "\n\n" if note else "") + how + "\nШаблонов пока нет.", add)
            def stock(r) -> str:
                return "без лимита" if r.get("stock_left") is None else f"осталось выдач: {r['stock_left']}"
            menu = list(add)
            for index, r in enumerate(rows[:8], 1):
                item_id = str(r["item_id"])
                short = "общий" if item_id == "*" else (
                    "название: " + item_id[len(NAME_PREFIX):][:10] if item_id.startswith(NAME_PREFIX) else item_id[:14]
                )
                # Используем короткую ссылку на строку: правила по названию могут быть длиннее лимита callback_data Telegram.
                row_ref = f"_row_{index}"
                menu.append((f"{'⏸ Выключить' if r['enabled'] else '▶️ Включить'} {short}", f"m:auto:cd_tg:{row_ref}"))
                menu.append((f"🗑 Удалить {short}", f"m:auto:cd_del:{row_ref}"))
            intro = (note + "\n\n" if note else "") + how
            return Reply(intro + "\nШаблоны:\n" + "\n".join(
                f"• {'🌐 Общий (все товары)' if r['item_id'] == '*' else ('🔎 название: ' + str(r['item_id'])[len(NAME_PREFIX):] if str(r['item_id']).startswith(NAME_PREFIX) else r['item_id'])} — {'🟢 вкл' if r['enabled'] else '⚪ выкл'}, {stock(r)}" for r in rows), tuple(menu))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
    async def customer_delivery_limit(self, telegram_id: int, args: str) -> Reply:
        """/client_delivery_limit ID N|off [ПОРОГ]: сколько раз можно выдать шаблон; при остатке ≤ порога придёт предупреждение."""
        parts = args.split()
        if not 2 <= len(parts) <= 3:
            return Reply("Формат: /client_delivery_limit ID_ТОВАРА N|off [ПОРОГ_ПРЕДУПРЕЖДЕНИЯ]\nПример: /client_delivery_limit abc123 20 5")
        try:
            left = None if parts[1].lower() == "off" else int(parts[1])
            alert = int(parts[2]) if len(parts) == 3 else None
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            if self.customer_delivery is None:
                return Reply("Автовыдача недоступна.")
            changed = await self.customer_delivery.set_limit(ctx, parts[0], left, alert)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (CustomerDeliveryError, ValueError):
            return Reply("⚠️ Лимит и порог — целые числа (лимит до 100000), либо off.")
        if not changed:
            return Reply("Шаблон не найден. Сначала: /client_delivery_add ID_ТОВАРА ТЕКСТ")
        return Reply("✅ Лимит снят." if left is None else f"✅ Осталось выдач по {parts[0]}: {left}. При 0 выдача останавливается, придёт предупреждение.")
    async def customer_delivery_toggle(self, telegram_id: int, item_id: str, enabled: bool) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            changed = await self.customer_delivery.toggle_item(ctx, item_id, enabled)
            return Reply("✅ Настройка изменена." if changed else "Шаблон не найден.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
    async def customer_delivery_remove(self, telegram_id: int, item_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            target_id = item_id
            if item_id.startswith("_row_") and item_id[5:].isdigit():
                rows = await self.customer_delivery.list_items(ctx)
                index = int(item_id[5:]) - 1
                if not 0 <= index < len(rows):
                    return Reply("Шаблон не найден. Обновите список и попробуйте снова.")
                target_id = str(rows[index]["item_id"])
            removed = await self.customer_delivery.remove_item(ctx, target_id)
            return Reply("✅ Шаблон удалён." if removed else "Шаблон не найден.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
