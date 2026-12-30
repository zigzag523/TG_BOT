"""Автоподтверждение продаж только после подтверждённой отправки товара."""
from __future__ import annotations

import asyncio
from typing import Any

from core.deal_safety import requires_manual_delivery
from core.connections import ClientNotSent, ClientAuthError, ClientForbidden, ClientRateLimited, ClientValidationError
from core.permissions import Feature, UserContext
from modules.customer_delivery import resolve_template
from playerok.ports import PlayerokWritePort


class AutoConfirm:
    async def set_enabled(self, ctx: UserContext, enabled: bool) -> None:
        if Feature.AUTO_CONFIRM not in ctx.enabled_features:
            raise PermissionError("Автоподтверждение не включено для подписки.")
        await asyncio.to_thread(ctx.scope.update_settings, {"auto_confirm_enabled": bool(enabled)})
        await asyncio.to_thread(ctx.scope.log, "auto_confirm_toggle", "ok", f"enabled={bool(enabled)}")

    async def handle(self, ctx: UserContext, client: PlayerokWritePort, deal: dict[str, Any]) -> str:
        """Подтверждает сделку, которую продавец уже перевёл в SENT на Playerok."""
        return await self._run(ctx, client, deal, delivery_verified=False)

    async def handle_delivered(self, ctx: UserContext, client: PlayerokWritePort,
                               deal: dict[str, Any]) -> str:
        """PAID -> SENT -> CONFIRMED после выдачи либо сразу для обычного товара."""
        return await self._run(ctx, client, deal, delivery_verified=True)

    async def requires_external_verification(self, ctx: UserContext, deal: dict[str, Any]) -> bool:
        """Определяет товары, где нельзя закрывать PAID без подтверждения внешней выдачи.

        Обычные объявления Playerok (например, аккаунт с логином/паролем в карточке)
        подтверждаются сразу. Статический текстовый шаблон/приветствие не является
        отдельным провайдером выдачи. Требуют проверки KOSell, лицензии сервиса и
        одноразовые позиции customer-delivery stock pool.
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

    async def _run(self, ctx: UserContext, client: PlayerokWritePort, deal: dict[str, Any],
                   *, delivery_verified: bool) -> str:
        if Feature.AUTO_CONFIRM not in ctx.enabled_features:
            return "skipped"
        if deal.get("direction") != "OUT":
            return "skipped"
        if requires_manual_delivery(deal):
            return "needs_review"
        incoming_status = str(deal.get("status") or "").upper()
        if incoming_status not in {"PAID", "SENT"}:
            return "skipped"

        settings = await asyncio.to_thread(ctx.scope.get_settings)
        if settings.get("auto_confirm_enabled") is not True:
            return "off"
        deal_id = str(deal.get("id") or "")
        if not deal_id:
            return "incomplete"
        if await asyncio.to_thread(ctx.scope.has_event, "auto_confirm_unknown", deal_id):
            return "unknown"

        item_id = str(deal.get("item_id") or "")
        external_required = await self.requires_external_verification(ctx, deal)
        external_verified = await asyncio.to_thread(
            ctx.scope.has_event, "auto_confirm_delivery_verified", deal_id
        )
        customer_delivery_status = await asyncio.to_thread(ctx.scope.customer_delivery_status, deal_id)
        delivery_verified = delivery_verified or external_verified or customer_delivery_status == "sent"
        verified_evidence = delivery_verified
        if external_required and not delivery_verified:
            await asyncio.to_thread(ctx.scope.log, "auto_confirm", "denied",
                                    f"deal={deal_id};external_delivery_not_verified")
            return "delivery_pending"
        # Если внешняя выдача не подключена, товар уже размещён в Playerok:
        # логин/пароль находятся в карточке, а чат-шаблон может быть только приветствием.
        if not external_required:
            delivery_verified = True

        # Lease позволяет восстановиться после аварийного завершения процесса.
        # Автоматический повтор допускается только для явно неотправленного действия
        # или перехода к другой операции после проверенного статуса.
        if not await asyncio.to_thread(ctx.scope.claim_event_with_ttl, "auto_confirm", deal_id, 300):
            return "duplicate"

        phase = None
        async def still_enabled():
            return (await asyncio.to_thread(ctx.scope.get_settings)).get("auto_confirm_enabled") is True

        async def hold_unknown(reason):
            await asyncio.to_thread(ctx.scope.claim_event, "auto_confirm_unknown", deal_id)
            await asyncio.to_thread(ctx.scope.log, "auto_confirm", "unknown", f"deal={deal_id};{reason}")

        try:
            fresh = await client.get_deal(deal_id)
            if requires_manual_delivery(fresh):
                return "needs_review"
            if fresh.get("direction") != "OUT":
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                return "stale"
            if item_id and str(fresh.get("item_id") or "") != item_id:
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                return "stale"

            fresh_status = str(fresh.get("status") or "").upper()
            if fresh_status == "CONFIRMED":
                await asyncio.to_thread(ctx.scope.log, "auto_confirm", "ok", f"deal={deal_id};already_confirmed")
                return "confirmed"
            if fresh_status == "PAID":
                if not await still_enabled():
                    await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                    return "off"
                if (not delivery_verified or
                        (await self.requires_external_verification(ctx, fresh) and not verified_evidence)):
                    await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                    return "delivery_pending"
                phase = "mark_sent"
                sent = await client.mark_deal_sent(deal_id)
                if requires_manual_delivery(sent):
                    return "needs_review"
                if sent.get("status") != "SENT":
                    raise RuntimeError("sent_status_not_verified")
                try:
                    fresh = await client.get_deal(deal_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise RuntimeError("sent_readback_unknown") from None
                if requires_manual_delivery(fresh):
                    return "needs_review"
                if fresh.get("direction") != "OUT" or (item_id and str(fresh.get("item_id") or "") != item_id):
                    await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                    return "stale"
                fresh_status = str(fresh.get("status") or "").upper()
                if fresh_status == "PAID":
                    raise RuntimeError("sent_readback_stale")
                phase = None
            if fresh_status == "CONFIRMED":
                await asyncio.to_thread(ctx.scope.log, "auto_confirm", "ok", f"deal={deal_id};confirmed_after_sent")
                return "confirmed"
            if fresh_status == "PAID":
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                return "retry"
            if fresh_status != "SENT":
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                return "stale"

            if not await still_enabled():
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                return "off"
            if await self.requires_external_verification(ctx, fresh) and not verified_evidence:
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                return "delivery_pending"
            phase = "confirm"
            result = await client.confirm_deal(deal_id)
            if result.get("status") != "CONFIRMED":
                raise RuntimeError("confirmation_not_verified")
            try:
                verified = await client.get_deal(deal_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                raise RuntimeError("confirmation_readback_unknown") from None
            if verified.get("status") != "CONFIRMED":
                raise RuntimeError("confirmation_not_verified")
        except asyncio.CancelledError:
            if phase is not None:
                await hold_unknown("cancelled_during_mutation")
            else:
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
            raise
        except (ClientNotSent, ClientForbidden, ClientAuthError, ClientRateLimited, ClientValidationError) as error:
            # The adapter distinguishes an explicit rejection from lost read-back.
            await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
            await asyncio.to_thread(ctx.scope.log, "auto_confirm", "retry", f"deal={deal_id};{type(error).__name__}")
            return "retry"
        except Exception as error:
            if phase is None:
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                return "retry"
            try:
                latest = await client.get_deal(deal_id)
            except Exception:
                latest = None
            latest_status = str((latest or {}).get("status") or "").upper()
            if latest_status == "CONFIRMED":
                await asyncio.to_thread(ctx.scope.log, "auto_confirm", "ok", f"deal={deal_id};verified_after_error")
                return "confirmed"
            if phase == "mark_sent" and latest_status == "SENT":
                # A verified SENT may advance to a different operation after recovery.
                await asyncio.to_thread(ctx.scope.release_event, "auto_confirm", deal_id)
                return "retry"
            # An old status may be stale. A TTL alone cannot authorize replaying a
            # potentially accepted status change. A human can inspect the deal.
            await hold_unknown(type(error).__name__)
            return "unknown"

        await asyncio.to_thread(ctx.scope.log, "auto_confirm", "ok", f"deal={deal_id}")
        return "confirmed"

    async def recover_pending(self, ctx: UserContext, client: PlayerokWritePort, *, limit: int = 20,
                              should_check=None, on_checked=None) -> list[str]:
        """Восстанавливает автоподтверждение после пропущенного события/рестарта процесса.

        Обычные товары Playerok подтверждаются сразу после PAID. Для KOSell, лицензий
        сервиса и одноразовых позиций склада требуется сохранённое доказательство выдачи.
        """
        if Feature.AUTO_CONFIRM not in ctx.enabled_features:
            return []
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        if settings.get("auto_confirm_enabled") is not True:
            return []
        rows = await asyncio.to_thread(ctx.scope.list_auto_confirm_candidates, limit)
        confirmed: list[str] = []
        for row in rows:
            deal_id = str(row.playerok_deal_id or "")
            if not deal_id:
                continue
            if should_check is not None and not should_check(deal_id):
                continue
            outcome = "skipped"
            try:
                fresh = await client.get_deal(deal_id)
                if fresh.get("direction") != "OUT":
                    outcome = "stale"
                    continue
                status = str(fresh.get("status") or "").upper()
                if status in {"SENT", "PAID"}:
                    result = await self.handle(ctx, client, fresh)
                    outcome = result
                else:
                    outcome = "stale"
                    continue
                if result == "confirmed":
                    confirmed.append(deal_id)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — одна сделка не блокирует восстановление остальных
                outcome = "error"
                await asyncio.to_thread(ctx.scope.log, "auto_confirm_recovery", "retry",
                                        f"deal={deal_id};{type(error).__name__}")
            finally:
                if on_checked is not None:
                    on_checked(deal_id, outcome)
        return confirmed

