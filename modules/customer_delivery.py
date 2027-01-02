"""Автовыдача цифрового содержимого товаров клиента; секреты находятся только в SecretStore.

Не смешивать с modules.auto_delivery: тот модуль выдаёт лицензии самого сервиса его клиентам.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta
from functools import partial
from typing import Any

from core.connections import ConnectionManager, ConnectionNotFound
from core.deal_safety import QUANTITY_REVIEW, requires_manual_delivery
from core.permissions import AccessDenied, Feature, PermissionService, UserContext
from core.secret_store import SecretStoreError
from core.stock_identity import StockBatch, StockImportError, StockLot
from playerok.ports import PlayerokReadPort, PlayerokWritePort
from database.models import Connection
from database.repository import DeliveryBindingChanged, DeliveryStockEmpty, DeliveryTemplateChanged, iso

DEFAULT_TEMPLATE = "*"          # общий шаблон: для товаров без собственного
NAME_PREFIX = "name:"           # правило по названию: ключ «name:часть названия» (нижний регистр)
MAX_BULK_IDS = 200
MAX_PAYLOAD = 8000
MAX_ATTEMPTS = 5
FINALIZE_TIMEOUT = 5.0  # seconds to drain a local write, never the transport
MAX_STOCK = 100000
DEFAULT_ALERT_AT, MAX_ALERT_AT = 3, 1000


class CustomerDeliveryError(ValueError):
    pass


def norm_name(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).casefold()).strip()


async def resolve_template(ctx: UserContext, item_id: str, item_name: str) -> dict | None:
    """1) шаблон по ID (даже выключенный = «не выдавать»), 2) по названию — самое длинное совпадение, 3) общий «*»."""
    own = await asyncio.to_thread(ctx.scope.get_customer_delivery_item, item_id) if item_id else None
    if own:
        return own
    name = norm_name(item_name)
    if name:
        rows = await asyncio.to_thread(ctx.scope.list_customer_delivery_items)
        hits = [r["item_id"] for r in rows if str(r["item_id"]).startswith(NAME_PREFIX) and r["enabled"]
                and str(r["item_id"])[len(NAME_PREFIX):] in name]
        if hits:
            return await asyncio.to_thread(ctx.scope.get_customer_delivery_item, max(hits, key=len))
    return await asyncio.to_thread(ctx.scope.get_customer_delivery_item, DEFAULT_TEMPLATE)


class CustomerDelivery:
    def __init__(self, secret_store, repo, notify=None, *, perms: PermissionService, manager: ConnectionManager):
        if perms.repo is not repo or manager.repo is not repo:
            raise ValueError("Delivery permissions must use the queue repository")
        self.perms, self.manager = perms, manager
        self.secrets, self.repo = secret_store, repo
        self.notify = notify          # async (telegram_id, text); предупреждения об остатке лимита

    async def _alert(self, ctx: UserContext, event_type: str, key: str, text: str) -> None:
        """Одно предупреждение на (тип, ключ); сбой Telegram не влияет на выдачу."""
        if self.notify is None or not await asyncio.to_thread(ctx.scope.claim_event, event_type, key):
            return
        try:
            await self.notify(ctx.telegram_id, text)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.release_event, event_type, key)
            raise
        except Exception:   # noqa: BLE001
            await asyncio.to_thread(ctx.scope.release_event, event_type, key)

    async def set_limit(self, ctx: UserContext, item_id: str, left: int | None, alert_at: int | None = None) -> bool:
        """Лимит выдач по шаблону (None — без лимита) и порог предупреждения (остаток ≤ порога)."""
        self._require(ctx)
        if left is not None and not 0 <= int(left) <= MAX_STOCK:
            raise CustomerDeliveryError(f"Лимит — от 0 до {MAX_STOCK}.")
        if alert_at is not None and not 0 <= int(alert_at) <= MAX_ALERT_AT:
            raise CustomerDeliveryError(f"Порог предупреждения — от 0 до {MAX_ALERT_AT}.")
        changed = await asyncio.to_thread(ctx.scope.set_customer_delivery_stock, str(item_id), None if left is None else int(left))
        if changed:
            if alert_at is not None:
                await asyncio.to_thread(ctx.scope.update_settings, {"stock_alert_at": int(alert_at)})
            await asyncio.to_thread(ctx.scope.log, "customer_delivery_limit", "ok", f"item={item_id};left={left}")
        return changed

    @staticmethod
    def _require(ctx: UserContext) -> None:
        if Feature.AUTO_DELIVERY not in ctx.enabled_features:
            raise PermissionError("Автовыдача не включена для подписки.")

    async def add_item(self, ctx: UserContext, client: PlayerokWritePort, item_id: str, payload: str) -> None:
        self._require(ctx)
        item_id, payload = str(item_id).strip(), str(payload).strip()
        if not item_id or len(item_id) > 128:
            raise CustomerDeliveryError("Некорректный ID товара.")
        if not payload or len(payload) > MAX_PAYLOAD:
            raise CustomerDeliveryError(f"Содержимое должно быть от 1 до {MAX_PAYLOAD} символов.")
        # Адаптер get_item проверяет принадлежность карточки подключённому аккаунту.
        # Одновременно сохраняем только публичные метаданные карточки в items_cache:
        # Mini App использует имя, а не служебный ID шаблона. Содержимое шаблона
        # по-прежнему живёт исключительно в SecretStore.
        if item_id != DEFAULT_TEMPLATE and not item_id.startswith(NAME_PREFIX):
            item = await client.get_item(item_id)
            if isinstance(item, dict):
                returned_id = str(item.get("id") or "").strip()
                if returned_id and returned_id != item_id:
                    raise CustomerDeliveryError("Playerok вернул другую карточку для этого ID.")
                name = str(item.get("name") or "").strip()
                if name:
                    await asyncio.to_thread(ctx.scope.items_cache_upsert, [{
                        "id": item_id, "name": name[:180], "price": item.get("price"),
                        "status": item.get("status"), "created_at": item.get("created_at"),
                        "approval_date": item.get("approval_date"),
                    }])
        def save_template():
            secret_ref = self.secrets.put(ctx.user_id, payload)
            try:
                saved = ctx.scope.set_customer_delivery_item(item_id, secret_ref)
            except BaseException:
                self.secrets.delete(secret_ref, ctx.user_id)
                raise
            old_ref = saved.get("previous_secret_ref")
            if old_ref and old_ref != secret_ref and not ctx.scope.customer_delivery_ref_in_use(old_ref):
                try:
                    self.secrets.delete(old_ref, ctx.user_id)
                except SecretStoreError:
                    pass
            ctx.scope.log("customer_delivery_template", "ok", f"item={item_id}")

        # Keep the secret and DB commit in the same synchronous worker: cancellation
        # of the coroutine cannot delete a ref which SQLite is still committing.
        await asyncio.to_thread(save_template)

    @staticmethod
    async def _active_account(ctx: UserContext) -> str | None:
        if ctx.scope.connection_id is None or ctx.scope.user_id != ctx.user_id:
            return None
        connection = await asyncio.to_thread(ctx.scope.get_connection, ctx.scope.connection_id)
        if not connection or connection.status != "active":
            return None
        account = connection.playerok_account_id
        return account if account and account.strip() == account else None

    async def add_stock(self, ctx: UserContext, item_id: str, entries: list[str], *,
                        require_selected: bool = False, lot: StockLot = StockLot()) -> dict:
        """Stores unique delivery payloads encrypted; each pool entry can be consumed once."""
        self._require(ctx)
        account = await self._active_account(ctx)
        if account is None:
            raise StockImportError("stock_scope_changed")
        if require_selected and ctx.team_role is not None:
            raise PermissionError()
        key = str(item_id).strip() if require_selected else await self._key(ctx, str(item_id).strip())
        template = await asyncio.to_thread(ctx.scope.get_customer_delivery_item, key)
        if template is None:
            raise CustomerDeliveryError("Сначала создайте шаблон автовыдачи для этого товара/правила.")
        values = [str(value).strip() for value in entries if str(value).strip()]
        if not values:
            raise CustomerDeliveryError("Добавьте хотя бы одну позицию склада.")
        if len(values) > 500:
            raise CustomerDeliveryError("За один импорт можно добавить не более 500 позиций.")
        if len(values) != len(set(values)):
            raise CustomerDeliveryError("В списке есть повторяющиеся позиции. Удалите дубли перед импортом.")
        if any(len(value) > MAX_PAYLOAD for value in values):
            raise CustomerDeliveryError(f"Каждая позиция должна быть не длиннее {MAX_PAYLOAD} символов.")

        def reauthorize():
            # BEGIN IMMEDIATE excludes changes during these read-only permission checks.
            current = self.perms.authorize(ctx.telegram_id, Feature.AUTO_DELIVERY, audit=False)
            if (current.team_role is not None or current.telegram_id != ctx.telegram_id
                    or current.user_id != ctx.user_id or current.scope.user_id != ctx.user_id
                    or current.scope.connection_id != ctx.scope.connection_id):
                raise StockImportError("stock_scope_changed")
            shop = current.scope.get_connection(current.scope.connection_id)
            if (not shop or shop.status != "active" or shop.playerok_account_id != account
                    or not shop.credentials_ref or not shop.credentials_ref.strip()):
                raise StockImportError("stock_scope_changed")

        def save_stock():
            batch = StockBatch(ctx.user_id, account, template["secret_ref"],
                               require_selected, self.secrets, values, lot=lot, reauthorize=reauthorize)
            try:
                batch.encrypt()
                return ctx.scope.customer_delivery_stock_add(key, batch)
            except BaseException:
                if not batch.committing:
                    batch.discard()
                raise

        added = await asyncio.to_thread(save_stock)
        await asyncio.to_thread(ctx.scope.log, "customer_delivery_stock_import", "ok",
                                f"count={added}")
        counts = await asyncio.to_thread(ctx.scope.customer_delivery_stock_summary)
        stock = next((row for row in counts if row["item_id"] == key), {})
        return {"item_id": key, "added": int(added), "available": int(stock.get("available", 0))}

    async def clear_stock(self, ctx: UserContext, item_id: str) -> int:
        """Deletes only available pool entries; reserved/sent/unknown inventory is retained."""
        self._require(ctx)
        key = await self._key(ctx, str(item_id).strip())
        template = await asyncio.to_thread(ctx.scope.get_customer_delivery_item, key)
        if template is None or template.get("stock_mode") != "pool":
            raise CustomerDeliveryError("Для этого шаблона одноразовый склад не настроен.")
        refs = await asyncio.to_thread(ctx.scope.customer_delivery_stock_clear_available, key)
        deleted = 0
        for ref in refs:
            try:
                await asyncio.to_thread(self.secrets.delete, ref, ctx.user_id)
                deleted += 1
            except SecretStoreError:
                # DB row is gone; an orphan remains encrypted and cannot be read without the user's key.
                continue
        await asyncio.to_thread(ctx.scope.log, "customer_delivery_stock_clear", "ok",
                                f"template={key};count={deleted}")
        return deleted

    async def remove_stock(self, ctx: UserContext, stock_id: int) -> bool:
        self._require(ctx)
        ref = await asyncio.to_thread(ctx.scope.customer_delivery_stock_remove, int(stock_id))
        if not ref:
            return False
        try:
            await asyncio.to_thread(self.secrets.delete, ref, ctx.user_id)
        except SecretStoreError:
            pass
        await asyncio.to_thread(ctx.scope.log, "customer_delivery_stock_remove", "ok", f"stock_id={int(stock_id)}")
        return True

    async def add_by_name(self, ctx: UserContext, client: PlayerokWritePort, name_part: str, payload: str) -> str:
        part = norm_name(name_part)
        if not 3 <= len(part) <= 100:
            raise CustomerDeliveryError("Часть названия — от 3 до 100 символов.")
        await self.add_item(ctx, client, NAME_PREFIX + part, payload)
        return part

    async def add_many(self, ctx: UserContext, client: PlayerokWritePort, ids_text: str, payload: str) -> dict:
        """Один текст — много товаров. Секрет у каждого свой, чтобы удаление одного не ломало остальных."""
        self._require(ctx)
        ids = list(dict.fromkeys(i for i in re.split(r"[\s,;]+", str(ids_text).strip()) if i))
        if len(ids) > MAX_BULK_IDS:
            raise CustomerDeliveryError(f"За раз не больше {MAX_BULK_IDS} товаров.")
        ok: list[str] = []
        failed: list[tuple[str, str]] = []
        for item_id in ids:
            try:
                await self.add_item(ctx, client, item_id, payload)
                ok.append(item_id)
            except (CustomerDeliveryError, SecretStoreError) as error:
                failed.append((item_id, str(error)[:80]))
            except PermissionError:
                raise
            except Exception as error:   # noqa: BLE001 — один плохой ID не должен рвать остальные
                if type(error).__name__ in ("ClientAuthError", "ClientRateLimited"):
                    raise
                failed.append((item_id, "не удалось проверить товар"))
        return {"ok": ok, "failed": failed}

    async def list_items(self, ctx: UserContext) -> list[dict]:
        self._require(ctx)
        return await asyncio.to_thread(ctx.scope.list_customer_delivery_items)

    async def _key(self, ctx: UserContext, item_id: str) -> str:
        """Принимает ID, «*», «name:часть» или просто часть названия (+888)."""
        item_id = str(item_id).strip()
        if item_id == DEFAULT_TEMPLATE or item_id.startswith(NAME_PREFIX):
            return item_id
        if await asyncio.to_thread(ctx.scope.get_customer_delivery_item, item_id):
            return item_id
        alt = NAME_PREFIX + norm_name(item_id)
        return alt if await asyncio.to_thread(ctx.scope.get_customer_delivery_item, alt) else item_id

    async def remove_item(self, ctx: UserContext, item_id: str) -> bool:
        self._require(ctx)
        key = await self._key(ctx, item_id)
        unused_refs = await asyncio.to_thread(ctx.scope.customer_delivery_stock_clear_available, key)
        ref = await asyncio.to_thread(ctx.scope.delete_customer_delivery_item, key)
        if not ref:
            return False
        for secret_ref in [ref, *unused_refs]:
            # Queued delivery snapshots are immutable and may still need the old payload.
            if await asyncio.to_thread(ctx.scope.customer_delivery_ref_in_use, secret_ref):
                continue
            try:
                await asyncio.to_thread(self.secrets.delete, secret_ref, ctx.user_id)
            except SecretStoreError:
                # Ссылка удалена из БД; сиротский зашифрованный файл не раскрывает содержимое.
                pass
        await asyncio.to_thread(ctx.scope.log, "customer_delivery_template_remove", "ok", f"item={item_id}")
        return True

    async def toggle_item(self, ctx: UserContext, item_id: str, enabled: bool) -> bool:
        self._require(ctx)
        item_id = await self._key(ctx, item_id)
        changed = await asyncio.to_thread(ctx.scope.toggle_customer_delivery_item, item_id, enabled)
        if changed:
            await asyncio.to_thread(ctx.scope.log, "customer_delivery_template_toggle", "ok",
                                    f"item={item_id};enabled={bool(enabled)}")
        return changed

    def _before_deadline(self, record: dict) -> bool:
        # The event loop may resume later than the final database check.
        deadline = record.get("activation_deadline")
        return deadline is None or self.repo.now_iso() < deadline

    async def _finish_send(self, ctx: UserContext, record: dict, status: str, error: str = "", *,
                           attempt_id: int | None = None, cancelled: asyncio.CancelledError | None = None) -> bool:
        """Submit one local write. Propagate cancellation after a bounded drain, including repeated cancel()."""
        loop = asyncio.get_running_loop()
        write = loop.run_in_executor(None, partial(
            self.repo.finish_customer_delivery, record["id"], ctx.user_id, status, error,
            connection_id=ctx.scope.connection_id, expected_attempt=record["attempts"], retry_attempt_id=attempt_id,
        ))
        deadline = loop.time() + FINALIZE_TIMEOUT
        # asyncio.wait does not forward cancellation to the executor future. A worker still
        # queued at the deadline can only commit while its exact claim is still sending.
        while not write.done() and (remaining := deadline - loop.time()) > 0:
            try:
                await asyncio.wait((write,), timeout=remaining)
            except asyncio.CancelledError as exc:
                cancelled = exc
        if not write.done() or cancelled is not None:
            def observe_result(done):
                if not done.cancelled() and done.exception() is not None:
                    logging.getLogger(__name__).error("Customer delivery finalization failed: %s",
                                                      type(done.exception()).__name__)

            write.add_done_callback(observe_result)
            if cancelled is not None:
                raise cancelled
            raise TimeoutError("Customer delivery finalization still pending")
        committed = write.result()
        # The limit already blocks new reservations at zero. Keep the enabled
        # template as proof until the current delivery has a durable outcome.
        # A lost grant/binding permits only holding the attempt, not new stock actions or alerts.
        if committed and record.get("limited_template") and error != "delivery_proof_lost":
            await self._after_consume(ctx, record["limited_template"], expected_ref=record["secret_ref"])
        if committed and record.get("expiry_pool_ref") and error != "delivery_proof_lost":
            await self._after_consume(ctx, record["item_id"], expected_ref=record["expiry_pool_ref"], pool=True)
        return committed

    def _cached(self, ctx: UserContext, store: Connection, client: PlayerokReadPort) -> bool:
        try:
            return self.manager.verified_cached_client(ctx, store) is client
        except ConnectionNotFound:
            return False

    def _delivery_binding(self, ctx: UserContext, client: PlayerokReadPort,
                          feature: Feature = Feature.AUTO_DELIVERY) -> Connection | None:
        """Read-only even under the queue write lock. Never log the opaque reference."""
        try:
            live = self.perms.authorize(ctx.telegram_id, feature, audit=False)
        except AccessDenied:
            return None
        if ctx.scope.connection_id is None or ctx.scope.user_id != ctx.user_id:
            return None
        if (live.user_id, live.telegram_id, live.team_role) != (ctx.user_id, ctx.telegram_id, ctx.team_role):
            return None
        # A background store need not be the one currently selected in the UI.
        cid = ctx.scope.connection_id
        bound = live.for_connection(cid)
        store = bound.scope.get_connection(cid)
        if not store or store.status != "active" or store.user_id != ctx.user_id or store.id != cid:
            return None
        account, ref = store.playerok_account_id, store.credentials_ref
        if not account or account.strip() != account or not ref or ref.strip() != ref:
            return None
        return store if self._cached(bound, store, client) else None

    def _binding_current(self, ctx: UserContext, client: PlayerokReadPort, binding: Connection) -> bool:
        live = self._delivery_binding(ctx, client)
        return (live is not None and live.id == binding.id and live.playerok_account_id == binding.playerok_account_id
                and live.credentials_ref == binding.credentials_ref)

    def review_snapshot(self, ctx: UserContext, client: PlayerokReadPort) -> tuple[int, str, str] | None:
        """Current review grant and exact cached connection, not a delivery receipt."""
        binding = self._delivery_binding(ctx, client, Feature.AUTO_CONFIRM)
        if (binding is None or ctx.scope.get_settings().get("auto_confirm_enabled") is not True
                or not self._cached(ctx, binding, client)):
            return None
        return binding.id, binding.playerok_account_id, binding.credentials_ref

    async def sent_for_review(self, ctx: UserContext, client: PlayerokReadPort, deal_id: str,
                              item_id: str, chat_id: str | None) -> bool:
        """Local evidence for a status read only. Never reconnect or read the payload."""
        cid = ctx.scope.connection_id
        if cid is None or ctx.scope.user_id != ctx.user_id or not deal_id or not item_id:
            return False
        ctx = ctx.for_connection(cid)
        binding = await asyncio.to_thread(self._delivery_binding, ctx, client)
        if not binding:
            return False
        if chat_id is None:  # A persisted Deal candidate has no chat field.
            row = await asyncio.to_thread(self.repo.get_customer_delivery, ctx.user_id, deal_id, cid)
            chat_id = row.get("chat_id") if row else None
        if not chat_id:
            return False

        def guard() -> bool:
            try:
                live = self.perms.authorize(ctx.telegram_id, Feature.AUTO_CONFIRM, audit=False)
            except AccessDenied:
                return False
            return ((live.user_id, live.telegram_id, live.team_role) == (ctx.user_id, ctx.telegram_id, ctx.team_role)
                    and live.for_connection(cid).scope.get_settings().get("auto_confirm_enabled") is True
                    and self._binding_current(ctx, client, binding))

        current = await asyncio.to_thread(self.repo.customer_delivery_sent_current, ctx.user_id, cid,
                                          deal_id, item_id, chat_id, guard=guard)
        return current and self._cached(ctx, binding, client)

    async def handle(self, ctx: UserContext, client: PlayerokWritePort, deal: dict[str, Any]) -> str:
        self._require(ctx)
        if deal.get("direction") != "OUT" or deal.get("status") not in ("PAID", "SENT"):
            return "skipped"
        deal_id, item_id, chat_id = (str(deal.get(k) or "") for k in ("id", "item_id", "chat_id"))
        if not deal_id or not item_id or not chat_id:
            return "incomplete"
        if requires_manual_delivery(deal):
            return "needs_review"
        if ctx.scope.connection_id is None or ctx.scope.user_id != ctx.user_id:
            return "needs_review"
        ctx = ctx.for_connection(ctx.scope.connection_id)
        binding = await asyncio.to_thread(self._delivery_binding, ctx, client)
        if binding is None:
            return "needs_review"

        current_binding = partial(self._binding_current, ctx, client, binding)

        async def verified_result() -> str:
            proven = await asyncio.to_thread(
                self.repo.customer_delivery_sent_current, ctx.user_id, binding.id, deal_id,
                item_id, chat_id, guard=current_binding)
            return "sent" if proven and self._cached(ctx, binding, client) else "needs_review"

        async def duplicate_status(row: dict | None) -> str:
            if row and row.get("status") == "sent":
                return await verified_result()
            if row and row.get("status") in ("sending", "unknown", "abandoned"):
                return str(row["status"])
            return "needs_review"

        prior = await asyncio.to_thread(self.repo.get_customer_delivery, ctx.user_id, deal_id, binding.id)
        if prior is not None:
            return await duplicate_status(prior)

        details = deal
        if not deal.get("item_name"):
            if not await asyncio.to_thread(current_binding) or not self._cached(ctx, binding, client):
                return "needs_review"
            details = await client.get_deal(deal_id)
            if not await asyncio.to_thread(current_binding):
                return "needs_review"
        if requires_manual_delivery(details):
            return "needs_review"
        name = details.get("item_name", "")
        template = await resolve_template(ctx, item_id, name)
        if not template or not template.get("enabled"):
            return "not_configured"
        stock_key = str(template["item_id"])
        if not await asyncio.to_thread(current_binding) or not self._cached(ctx, binding, client):
            return "needs_review"
        fresh = await client.get_deal(deal_id)
        if not await asyncio.to_thread(current_binding):
            return "needs_review"
        if requires_manual_delivery(fresh):
            return "needs_review"
        if (str(fresh.get("id") or "") != deal_id
                or fresh.get("direction") != "OUT" or fresh.get("status") not in ("PAID", "SENT")
                or str(fresh.get("item_id") or "") != item_id
                or str(fresh.get("chat_id") or "") != chat_id):
            return "stale"
        try:
            delivery_id, created = await asyncio.to_thread(
                self.repo.begin_customer_delivery, ctx.user_id, deal_id, item_id, chat_id, template["secret_ref"],
                stock_key, connection_id=ctx.scope.connection_id, require_current_template=True,
                guard=current_binding, actor_telegram_id=ctx.telegram_id)
        except DeliveryBindingChanged:
            return "needs_review"
        except DeliveryTemplateChanged:
            return "not_configured"
        except DeliveryStockEmpty:
            await asyncio.to_thread(ctx.scope.log, "customer_delivery", "fail", f"deal={deal_id};no_stock")
            await self._alert(ctx, "stock_out_deal", deal_id,
                              f"⛔ Лимит выдач ({'общий шаблон' if stock_key == DEFAULT_TEMPLATE else 'товар ' + item_id}) исчерпан. Сделка {deal_id} оплачена, но выдача НЕ выполнена. "
                              "Выдайте вручную или увеличьте лимит: /client_delivery_limit ID_ТОВАРА N")
            return "no_stock"
        if not created:  # A concurrent worker reserved it after the initial lookup.
            current = await asyncio.to_thread(self.repo.get_customer_delivery, ctx.user_id, deal_id, binding.id)
            return await duplicate_status(current if current and current["id"] == delivery_id else None)
        if template.get("stock_mode") == "pool":
            await self._after_consume(ctx, stock_key)
        record = await asyncio.to_thread(self.repo.claim_customer_delivery, delivery_id, ctx.user_id,
                                         MAX_ATTEMPTS, ctx.scope.connection_id, guard=current_binding, new_only=True,
                                         actor_telegram_id=ctx.telegram_id)
        if record is None:
            current = await asyncio.to_thread(self.repo.get_customer_delivery, ctx.user_id, deal_id, binding.id)
            return await duplicate_status(current if current and current["id"] == delivery_id else None)
        if (record["item_id"] != item_id or record["chat_id"] != chat_id
                or record["playerok_deal_id"] != deal_id or record["claim_account"] != binding.playerok_account_id
                or not await asyncio.to_thread(self.repo.customer_delivery_claim_current, record, guard=current_binding)):
            await self._finish_send(ctx, record, "unknown", "delivery_proof_lost")
            return "needs_review"
        try:
            payload = await asyncio.to_thread(self.secrets.get, record["secret_ref"], ctx.user_id)
            # Also check the cache on the event loop: a replacement can occur
            # between completion of the SQLite worker and resumption here.
            if (not await asyncio.to_thread(self.repo.customer_delivery_claim_current, record, guard=current_binding)
                    or not self._cached(ctx, binding, client) or not self._before_deadline(record)):
                await self._finish_send(ctx, record, "unknown", "delivery_proof_lost")
                return "needs_review"
            await client.send_message(chat_id, payload)
        except asyncio.CancelledError as exc:
            await self._finish_send(ctx, record, "unknown", "cancelled_during_send", cancelled=exc)
            raise
        except Exception as error:
            # Не повторяем автоматически: сетевой сбой может произойти уже после отправки.
            await self._finish_send(ctx, record, "unknown", type(error).__name__)
            await asyncio.to_thread(ctx.scope.log, "customer_delivery", "unknown", f"deal={deal_id}")
            return "unknown"
        if not await self._finish_send(ctx, record, "sent"):
            return "unknown"
        await asyncio.to_thread(ctx.scope.log, "customer_delivery", "ok", f"deal={deal_id};item={item_id}")
        return await verified_result()

    async def _after_consume(self, ctx: UserContext, item_id: str, *, expected_ref: str | None = None,
                             pool: bool = False) -> None:
        template = await asyncio.to_thread(ctx.scope.get_customer_delivery_item, item_id)
        if not template or (expected_ref is not None and (
                template["secret_ref"] != expected_ref or template["stock_mode"] != ("pool" if pool else "static"))):
            return
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        alert_at = settings.get("stock_alert_at", DEFAULT_ALERT_AT)
        if not isinstance(alert_at, int) or isinstance(alert_at, bool):
            alert_at = DEFAULT_ALERT_AT
        if template.get("stock_mode") == "pool":
            rows = await asyncio.to_thread(ctx.scope.customer_delivery_stock_summary)
            pool = next((row for row in rows if row["item_id"] == item_id), {})
            left = int(pool.get("available", 0))
            noun = "одноразовых позиций"
            command = "Пополните склад в Mini App → Автовыдача."
        else:
            left = template.get("stock_left")
            noun = "выдач"
            command = "Пополнить: /client_delivery_limit ID_ТОВАРА N"
        if left is None:
            return
        if left == 0 and settings.get("stock_auto_pause") is True and bool(template.get("enabled")):
            if template.get("stock_mode") == "pool":
                paused = await asyncio.to_thread(ctx.scope.pause_exhausted_pool, item_id, template["secret_ref"])
            else:
                paused = await asyncio.to_thread(ctx.scope.pause_exhausted_static_template, item_id,
                                                 template["secret_ref"])
            if paused:
                await asyncio.to_thread(
                    ctx.scope.log, "customer_delivery_auto_pause", "ok", f"item_id={item_id}"
                )
                await self._alert(
                    ctx, "stock_auto_paused", item_id,
                    f"⏸ Автовыдача для правила {item_id} автоматически приостановлена: остаток равен нулю. "
                    "Карточка Playerok остаётся опубликованной — при необходимости остановите продажи отдельно в Playerok. "
                    "Пополните склад и включите шаблон снова в Mini App → Автовыдача."
                )
        if left <= alert_at:
            text = (f"⚠️ Автовыдача: по правилу {item_id} осталось {noun}: {left}."
                    + (" Следующие покупатели автоматически ничего не получат." if left == 0 else "")
                    + f"\n{command}")
            await self._alert(ctx, "stock_low", f"{item_id}:{left}", text)

    async def recover(self, ctx: UserContext, client: PlayerokWritePort, *, force_stale: bool = False) -> dict:
        """После рестарта переводит прерванные отправки в unknown и повторяет только failed."""
        self._require(ctx)
        cutoff = iso(self.repo.clock() if force_stale else self.repo.clock() - timedelta(minutes=10))
        if ctx.scope.connection_id is None or ctx.scope.user_id != ctx.user_id:
            return {"interrupted": 0, "sent": 0}
        ctx = ctx.for_connection(ctx.scope.connection_id)
        binding = await asyncio.to_thread(self._delivery_binding, ctx, client)
        # Interrupted sends remain unknown even when the cache was lost.
        interrupted = await asyncio.to_thread(
            ctx.scope.recover_stale_customer_sending, cutoff,
            guard=lambda: binding is not None and self._binding_current(ctx, client, binding),
            actor_telegram_id=ctx.telegram_id)
        sent = await self.retry_failed(ctx, client) if binding is not None else 0
        return {"interrupted": interrupted, "sent": sent}

    async def retry_failed(self, ctx: UserContext, client: PlayerokWritePort) -> int:
        """Повторяет лишь failed после новой проверки сделки; unknown никогда не отправляет."""
        self._require(ctx)
        if ctx.scope.connection_id is None or ctx.scope.user_id != ctx.user_id:
            return 0
        ctx = ctx.for_connection(ctx.scope.connection_id)
        binding = await asyncio.to_thread(self._delivery_binding, ctx, client)
        if binding is None:
            return 0
        guard = partial(self._binding_current, ctx, client, binding)
        ids = await asyncio.to_thread(self.repo.due_customer_deliveries, ctx.user_id, MAX_ATTEMPTS,
                                      ctx.scope.connection_id, actor_telegram_id=ctx.telegram_id)
        count = 0
        for delivery_id in ids:
            attempt_id = await asyncio.to_thread(ctx.scope.operation_attempt_begin,
                                                 "customer_delivery", str(delivery_id))
            record = await asyncio.to_thread(self.repo.claim_customer_delivery, delivery_id, ctx.user_id,
                                             MAX_ATTEMPTS, ctx.scope.connection_id, guard=guard,
                                             actor_telegram_id=ctx.telegram_id)
            if record is None:
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "skipped", "already_claimed")
                continue

            async def still_current() -> bool:
                if (await asyncio.to_thread(self.repo.customer_delivery_claim_current, record, guard=guard)
                        and self._cached(ctx, binding, client) and self._before_deadline(record)):
                    return True
                await self._finish_send(ctx, record, "unknown", "delivery_proof_lost", attempt_id=attempt_id)
                return False

            if not await still_current():
                continue
            try:
                fresh = await client.get_deal(str(record["playerok_deal_id"]))
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — сообщение ещё не отправлялось
                delay = self.repo.clock() + timedelta(minutes=5)
                await asyncio.to_thread(self.repo.finish_customer_delivery, delivery_id, ctx.user_id, "failed",
                                        "get_deal_failed", iso(delay), ctx.scope.connection_id,
                                        expected_attempt=record["attempts"])
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "failed", type(error).__name__)
                if type(error).__name__ in {"ClientAuthError", "ClientRateLimited"}:
                    break
                continue
            if not await still_current():
                continue
            if requires_manual_delivery(fresh):
                await asyncio.to_thread(self.repo.finish_customer_delivery, delivery_id, ctx.user_id,
                                        "unknown", QUANTITY_REVIEW, None, ctx.scope.connection_id,
                                        expected_attempt=record["attempts"])
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "skipped", QUANTITY_REVIEW)
                continue
            valid = (
                str(fresh.get("id") or "") == record["playerok_deal_id"]
                and fresh.get("direction") == "OUT"
                and fresh.get("status") in ("PAID", "SENT")
                and str(fresh.get("item_id") or "") == str(record.get("item_id") or "")
                and str(fresh.get("chat_id") or "") == record["chat_id"]
            )
            if not valid:
                await asyncio.to_thread(self.repo.finish_customer_delivery, delivery_id, ctx.user_id,
                                        "abandoned", "deal_changed_before_retry", None, ctx.scope.connection_id,
                                        expected_attempt=record["attempts"])
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "skipped", "deal_changed")
                continue
            try:
                payload = await asyncio.to_thread(self.secrets.get, record["secret_ref"], ctx.user_id)
            except SecretStoreError as error:
                await asyncio.to_thread(self.repo.finish_customer_delivery, delivery_id, ctx.user_id,
                                        "abandoned", "secret_unavailable", None, ctx.scope.connection_id,
                                        expected_attempt=record["attempts"])
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "failed", type(error).__name__)
                continue
            if not await still_current():
                continue
            try:
                await client.send_message(record["chat_id"], payload)
            except asyncio.CancelledError as exc:
                await self._finish_send(ctx, record, "unknown", "cancelled_during_send",
                                        attempt_id=attempt_id, cancelled=exc)
                raise
            except Exception as error:  # noqa: BLE001 — API мог принять сообщение до сетевой ошибки
                await self._finish_send(ctx, record, "unknown", type(error).__name__, attempt_id=attempt_id)
                await asyncio.to_thread(ctx.scope.log, "customer_delivery", "unknown",
                                        f"deal={record['playerok_deal_id']}")
            else:
                if not await self._finish_send(ctx, record, "sent", attempt_id=attempt_id):
                    continue
                await asyncio.to_thread(ctx.scope.log, "customer_delivery", "ok",
                                        f"deal={record['playerok_deal_id']};item={record['item_id']}")
                count += 1
        return count

