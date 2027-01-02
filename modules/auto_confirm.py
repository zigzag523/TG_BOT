"""Read-only deal-status review while automated transition authority is unverified.

Seller completion and buyer receipt are distinct events. A local delivery
marker (or a message sent to the buyer) is not authority to mark either event
on Playerok. Preserve existing preferences and reconciliation markers.
"""
from __future__ import annotations

import asyncio
from typing import Any

from core.deal_safety import requires_manual_delivery
from core.permissions import Feature, UserContext
from modules.customer_delivery import CustomerDelivery, resolve_template
from playerok.ports import PlayerokReadPort


class AutoConfirm:
    def __init__(self, customer_delivery: CustomerDelivery | None = None):
        self.customer_delivery = customer_delivery

    def review_snapshot_now(self, ctx: UserContext, client: PlayerokReadPort) -> tuple[int, str, str] | None:
        if self.customer_delivery is None:
            return None
        return self.customer_delivery.review_snapshot(ctx, client)

    async def review_snapshot(self, ctx: UserContext, client: PlayerokReadPort) -> tuple[int, str, str] | None:
        return await asyncio.to_thread(self.review_snapshot_now, ctx, client)

    async def current_delivery(self, ctx: UserContext, client: PlayerokReadPort, deal: dict) -> bool:
        if (self.customer_delivery is None or requires_manual_delivery(deal)
                or deal.get("direction") != "OUT"):
            return False
        return await self.customer_delivery.sent_for_review(
            ctx, client, str(deal.get("id") or ""), str(deal.get("item_id") or ""),
            str(deal.get("chat_id") or "")) is True

    async def current_candidate(self, ctx: UserContext, client: PlayerokReadPort, deal_id: str, item_id: str) -> bool:
        """Only persisted candidates may recover the chat from the scoped delivery."""
        return self.customer_delivery is not None and await self.customer_delivery.sent_for_review(
            ctx, client, deal_id, item_id, None) is True

    async def set_enabled(self, ctx: UserContext, enabled: bool) -> None:
        if Feature.AUTO_CONFIRM not in ctx.enabled_features:
            raise PermissionError("Автоподтверждение не включено для подписки.")
        await asyncio.to_thread(ctx.scope.update_settings, {"auto_confirm_enabled": bool(enabled)})
        await asyncio.to_thread(ctx.scope.log, "auto_confirm_toggle", "ok", f"enabled={bool(enabled)}")

    async def handle(self, ctx: UserContext, client: PlayerokReadPort, deal: dict[str, Any]) -> str:
        """Проверяет наблюдаемый статус, не изменяя его на Playerok."""
        return await self._run(ctx, client, deal)

    async def handle_delivered(self, ctx: UserContext, client: PlayerokReadPort,
                               deal: dict[str, Any]) -> str:
        """Сигнал вызывающего о выдаче не является независимым доказательством исполнения."""
        return await self._run(ctx, client, deal, check_current=True)

    async def requires_external_verification(self, ctx: UserContext, deal: dict[str, Any]) -> bool:
        """Определяет товары, где нельзя закрывать PAID без подтверждения внешней выдачи.

        Отсутствие внешнего провайдера не доказывает фактическое выполнение.
        Это лишь классификация для существующего обработчика событий, а не
        разрешение на переход статуса. Требуют проверки KOSell, лицензии сервиса
        и одноразовые позиции customer-delivery stock pool.
        """
        deal_id = str(deal.get("id") or "")
        item_id = str(deal.get("item_id") or "")
        if deal_id and await asyncio.to_thread(
            ctx.scope.has_event, "auto_confirm_external_required", deal_id
        ):
            return True

        settings = await asyncio.to_thread(ctx.scope.get_settings)
        license_items = settings.get("delivery_items")
        if (settings.get("delivery_enabled") is True and isinstance(license_items, dict)
                and item_id and item_id in license_items):
            if deal_id:
                await asyncio.to_thread(ctx.scope.claim_event, "auto_confirm_external_required", deal_id)
            return True

        if item_id:
            name = str(deal.get("item_name") or "")
            template = await resolve_template(ctx, item_id, name)
            if template and template.get("enabled") and template.get("stock_mode") == "pool":
                if deal_id:
                    await asyncio.to_thread(ctx.scope.claim_event, "auto_confirm_external_required", deal_id)
                return True
        return False

    @staticmethod
    def _exact_deal(fresh: dict, deal_id: str, item_id: str) -> bool:
        return (isinstance(fresh, dict) and fresh.get("direction") == "OUT"
                and str(fresh.get("id") or "") == deal_id
                and (not item_id or str(fresh.get("item_id") or "") == item_id))

    async def _run(self, ctx: UserContext, client: PlayerokReadPort, deal: dict[str, Any],
                   *, check_current: bool = False) -> str:
        if Feature.AUTO_CONFIRM not in ctx.enabled_features or deal.get("direction") != "OUT":
            return "skipped"
        if requires_manual_delivery(deal):
            return "needs_review"
        incoming_status = str(deal.get("status") or "").upper()
        if incoming_status not in {"PAID", "SENT"}:
            # CONFIRMED events already arrive through the normal history listener.
            return "skipped"
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        if settings.get("auto_confirm_enabled") is not True:
            return "off"
        deal_id = str(deal.get("id") or "")
        if not deal_id:
            return "incomplete"
        if await asyncio.to_thread(ctx.scope.has_event, "auto_confirm_unknown", deal_id):
            return "unknown"

        bound = getattr(ctx.scope, "connection_id", None) is not None
        if incoming_status == "PAID":
            if not await self.current_delivery(ctx, client, deal):
                # A prior quantity or uncertain-send hold can only require manual review.
                if bound and await asyncio.to_thread(ctx.scope.customer_delivery_status, deal_id) == "unknown":
                    return "needs_review"
                return "delivery_pending"
            if not check_current:
                return "needs_review"

        # SENT is a seller-side status, not buyer consent. A delivery callback
        # may prompt a readback but is not evidence permitting a write.
        if not bound:
            return "needs_review"
        # The production composition injects the canonical scoped cache. A
        # detached reviewer has no authority to persist anything; listener
        # readback below always requires the canonical snapshot.
        binding = await self.review_snapshot(ctx, client) if self.customer_delivery is not None else None
        if self.customer_delivery is not None and binding is None:
            return "needs_review"
        try:
            fresh = await client.get_deal(deal_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            return "retry"
        if self.customer_delivery is not None and await self.review_snapshot(ctx, client) != binding:
            return "needs_review"
        if not self._exact_deal(fresh, deal_id, str(deal.get("item_id") or "")):
            return "stale"
        if requires_manual_delivery(fresh):
            return "needs_review"
        if incoming_status == "PAID" and not await self.current_delivery(ctx, client, fresh):
            return "delivery_pending"
        status = str(fresh.get("status") or "").upper()
        if status == "CONFIRMED":
            return "confirmed"
        if (await asyncio.to_thread(ctx.scope.get_settings)).get("auto_confirm_enabled") is not True:
            return "off"
        if status == "SENT":
            return "needs_review"
        if status == "PAID":
            return "needs_review" if incoming_status == "PAID" else "delivery_pending"
        return "stale"

    async def recover_pending(self, ctx: UserContext, client: PlayerokReadPort, *, limit: int = 20,
                              should_check=None, on_checked=None) -> list[str]:
        """Recover only actual confirmations observed through the read port.

        No pending mutation is reclaimed; existing evidence and unknown markers
        remain untouched. The listener can ingest genuinely confirmed deals.
        """
        if Feature.AUTO_CONFIRM not in ctx.enabled_features or getattr(ctx.scope, "connection_id", None) is None:
            return []
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        if settings.get("auto_confirm_enabled") is not True:
            return []
        rows = await asyncio.to_thread(ctx.scope.list_auto_confirm_candidates, limit)
        confirmed: list[str] = []
        for row in rows:
            deal_id = str(row.playerok_deal_id or "")
            if not deal_id or (should_check is not None and not should_check(deal_id)):
                continue
            outcome = "skipped"
            try:
                paid = row.status == "PAID"
                if paid and not await self.current_candidate(ctx, client, deal_id, str(row.item_id or "")):
                    continue
                binding = await self.review_snapshot(ctx, client) if self.customer_delivery is not None else None
                if self.customer_delivery is not None and binding is None:
                    outcome = "needs_review"
                    continue
                fresh = await client.get_deal(deal_id)
                if self.customer_delivery is not None and await self.review_snapshot(ctx, client) != binding:
                    outcome = "needs_review"
                    continue
                if not self._exact_deal(fresh, deal_id, str(row.item_id or "")):
                    outcome = "stale"
                    continue
                if requires_manual_delivery(fresh) or (paid and not await self.current_delivery(ctx, client, fresh)):
                    outcome = "needs_review"
                    continue
                status = str(fresh.get("status") or "").upper()
                if status == "CONFIRMED":
                    # Not a new confirmation: Playerok actually returned it.
                    confirmed.append(deal_id)
                    outcome = "confirmed"
                elif status in {"SENT", "PAID"}:
                    outcome = "needs_review"
                else:
                    outcome = "stale"
            except asyncio.CancelledError:
                raise
            except Exception as error:
                outcome = "error"
                await asyncio.to_thread(ctx.scope.log, "auto_confirm_recovery", "retry",
                                        f"deal={deal_id};{type(error).__name__}")
            finally:
                if on_checked is not None:
                    on_checked(deal_id, outcome)
        return confirmed
