"""Автовыдача кодов подписки покупателям вашего товара на Playerok (только для владельца сервиса).

Порядок: событие -> проверка настроек -> СВЕЖАЯ сделка (acc.deals.get): продажа, статус PAID/SENT, товар из списка,
чат известен -> запись выдачи (UNIQUE deal_id) вместе с лицензией -> отправка в чат -> «sent».
Код хранится в зашифрованном хранилище, пока не доставлен, поэтому при сбое НЕ теряется и повторно уходит ТОТ ЖЕ код.
Новый код по сделке не создаётся никогда; если исход отправки неизвестен — статус «unknown» и обязательная сверка перед ручным повтором.
Выдача по умолчанию ВЫКЛЮЧЕНА: включается владельцем (/delivery_on) после настройки товаров.
Коды генерируются в момент выдачи (в БД только хеши, заранее подготовленного пула открытых кодов нет),
поэтому ситуации «нет свободных кодов» не бывает; её роль играет сбой хранилища/БД — выдачи нет, владелец уведомлён.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Awaitable, Callable

from config import Config
from core.deal_safety import QUANTITY_REVIEW, requires_manual_delivery
from core.connections import (ClientAuthError, ClientError, ClientForbidden, ClientNotSent,
                               ClientRateLimited, ClientTransientError)
from core.permissions import UserContext
from core.secret_store import SecretStoreError
from core.subscriptions import generate_code, hash_code
from database.models import Plan
from database.repository import Repository, iso, parse_iso

log = logging.getLogger(__name__)
PAID = ("PAID", "SENT")
MAX_ATTEMPTS = 5
BACKOFF_SECONDS = (60, 300, 900, 3600, 21600)
SEND_TIMEOUT = 30.0
STALE_SENDING = timedelta(minutes=5)
TEMPLATE = ("✅ Спасибо за покупку!\nТариф: {plan} на {days} дн.\nВаш код активации: {code}\n"
            "Активируйте его в боте командой: /activate {code}")


from modules.chat_resolver import resolve_chat_id


class AutoDelivery:
    def __init__(self, repo: Repository, secrets, config: Config,
                 notify: Callable[[int, str], Awaitable[None]] | None = None):
        self.repo, self.secrets, self.config, self.notify = repo, secrets, config, notify

    def _log(self, ctx: UserContext, result: str, deal_id: str, detail: str = "") -> None:
        # В журнал не попадают код лицензии, текст сообщения или ответ Playerok.
        try:
            self.repo.log(ctx.user_id, "license_delivery", result, f"deal={str(deal_id)[:80]};{detail[:120]}")
        except Exception as error:   # noqa: BLE001 — журнал не должен ломать уже выполненную отправку
            log.warning("delivery audit: %s", type(error).__name__)

    async def _tell(self, text: str) -> None:
        if self.notify:
            try:
                await self.notify(self.config.owner_telegram_id, text)     # коды в уведомления не попадают
            except Exception as error:   # noqa: BLE001
                log.warning("notify: %s", type(error).__name__)

    @staticmethod
    def _cfg(ctx: UserContext) -> tuple[bool, dict]:
        s = ctx.scope.get_settings()
        items = s.get("delivery_items")
        return s.get("delivery_enabled") is True, items if isinstance(items, dict) else {}

    async def handle(self, ctx: UserContext, client, deal: dict) -> str:
        """Событие по сделке. Только подключение владельца; всё остальное — отказ без побочных эффектов."""
        if not ctx.is_owner:
            return "not_owner"
        enabled, items = self._cfg(ctx)
        if not enabled:
            return "disabled"
        if deal.get("direction") != "OUT" or deal.get("status") not in PAID:
            return "skipped"
        item_id, deal_id = str(deal.get("item_id") or ""), str(deal.get("id") or "")
        if not deal_id or item_id not in items:
            return "not_subscription_item"
        if requires_manual_delivery(deal):
            return "needs_review"
        existing = self.repo.get_delivery(deal_id)
        if existing:                                                       # повтор события: нового кода нет
            if existing["status"] in ("pending", "failed"):
                if await self.send(ctx, client, existing["id"]) == "needs_review":
                    return "needs_review"
                return "retry"
            if existing["status"] == "unknown":
                self._log(ctx, "unknown", deal_id, "duplicate_event_blocked")
                await self._tell(
                    f"⚠️ По сделке {deal_id} результат отправки кода неизвестен. "
                    "Проверьте чат покупателя; автоматический повтор заблокирован. "
                    f"После проверки используйте /deliver {deal_id} CONFIRM."
                )
                return "needs_review"
            return "duplicate"
        return await self._issue(ctx, client, deal_id, item_id)

    async def manual(self, ctx: UserContext, client, deal_id: str, *, confirm_unknown: bool = False) -> str:
        """Ручная выдача. Неопределённую отправку можно повторить только после явного подтверждения владельца."""
        if not ctx.is_owner:
            return "not_owner"
        existing = self.repo.get_delivery(deal_id)
        if existing:
            status = str(existing.get("status") or "")
            if status == "sent":
                return "already_sent"
            if existing.get("error") == QUANTITY_REVIEW:
                return QUANTITY_REVIEW
            if status not in ("failed", "abandoned", "pending", "unknown"):
                return "not_retryable"
            # Любой ручной повтор проверяет актуальную сделку и неизменность получателя.
            try:
                fresh = await asyncio.wait_for(client.get_deal(deal_id), SEND_TIMEOUT)
            except (ClientError, asyncio.TimeoutError):
                return "check_failed"
            if requires_manual_delivery(fresh):
                return QUANTITY_REVIEW
            if status == "unknown" and not confirm_unknown:
                return "needs_review"
            if fresh.get("direction") != "OUT" or fresh.get("status") not in PAID:
                return "not_paid"
            if str(fresh.get("item_id") or "") != str(existing.get("item_id") or ""):
                return "item_mismatch"
            fresh_chat = str(fresh.get("chat_id") or "")
            if fresh_chat and fresh_chat != str(existing.get("chat_id") or ""):
                return "chat_mismatch"
            fresh_buyer = str(fresh.get("buyer_id") or "")
            stored_buyer = str(existing.get("buyer_id") or "")
            if fresh_buyer and stored_buyer and fresh_buyer != stored_buyer:
                return "buyer_mismatch"
            if status in ("failed", "abandoned", "unknown"):
                if not self.repo.reset_delivery(existing["id"], allow_unknown=confirm_unknown):
                    return "not_retryable"
            return await self._send(ctx, client, existing["id"], verified=True)
        return await self._issue(ctx, client, deal_id, None)

    async def _issue(self, ctx: UserContext, client, deal_id: str, event_item_id: str | None) -> str:
        _, items = self._cfg(ctx)
        try:
            fresh = await asyncio.wait_for(client.get_deal(deal_id), SEND_TIMEOUT)
        except (ClientError, asyncio.TimeoutError):
            await self._tell(f"⚠️ Не удалось проверить сделку {deal_id}. Код НЕ выдан. Повторить: /deliver {deal_id}")
            return "check_failed"
        if requires_manual_delivery(fresh):
            return QUANTITY_REVIEW if event_item_id is None else "needs_review"
        item_id = str(fresh.get("item_id") or "")
        if fresh.get("direction") != "OUT" or fresh.get("status") not in PAID:
            return "not_paid"                                              # неоплачена / отменена / возврат
        if event_item_id is not None and item_id != event_item_id:
            return "item_mismatch"
        mapping = items.get(item_id)
        chat_id = str(fresh.get("chat_id") or "")
        if mapping is None:
            return "not_subscription_item"
        if not chat_id and mapping is not None:
            try:
                chat_id = await resolve_chat_id(client, fresh) or ""        # восстановление по списку чатов
            except ClientAuthError:
                raise
            except ClientError:
                chat_id = ""
        if not chat_id:
            await self._tell(f"⚠️ По сделке {deal_id} неизвестен чат. Код НЕ выдан. Выдайте вручную.")
            return "no_chat"
        try:
            plan, days = Plan(mapping["plan"]), int(mapping["days"])
            code = generate_code()
            ref = await asyncio.to_thread(self.secrets.put, ctx.user_id, code)
        except Exception as error:   # noqa: BLE001 — ошибка настройки или хранилища
            await self._tell(f"⚠️ Не удалось подготовить код по сделке {deal_id} ({type(error).__name__}). Код НЕ выдан.")
            return "store_failed"
        try:
            delivery_id, created = self.repo.begin_delivery(deal_id, item_id, fresh.get("buyer_id") or None, chat_id,
                                                            hash_code(self.config.license_pepper, code), code[-4:],
                                                            plan, days, ref)
        except Exception as error:   # noqa: BLE001
            await self._drop_secret(ctx, ref)
            await self._tell(f"⚠️ Не удалось записать выдачу по сделке {deal_id} ({type(error).__name__}). Код НЕ выдан.")
            return "db_failed"
        if not created:                                                    # гонка: параллельное событие успело раньше
            await self._drop_secret(ctx, ref)
            return "duplicate"
        await self._send(ctx, client, delivery_id, verified=True)
        return "issued"

    async def _drop_secret(self, ctx: UserContext, ref: str | None) -> None:
        if ref:
            try:
                await asyncio.to_thread(self.secrets.delete, ref, ctx.user_id)
            except SecretStoreError:
                pass

    async def send(self, ctx: UserContext, client, delivery_id: int) -> str:
        return await self._send(ctx, client, delivery_id, verified=False)

    async def _send(self, ctx: UserContext, client, delivery_id: int, *, verified: bool) -> str:
        row = self.repo.claim_delivery_for_send(delivery_id, MAX_ATTEMPTS)
        if row is None:
            return "busy"
        if not verified:
            try:
                fresh = await asyncio.wait_for(client.get_deal(row["deal_id"]), SEND_TIMEOUT)
            except (ClientError, asyncio.TimeoutError):
                self.repo.finish_delivery(row["id"], "failed", "check_failed",
                                          iso(self.repo.clock() + timedelta(minutes=5)))
                return "check_failed"
            if requires_manual_delivery(fresh):
                self.repo.finish_delivery(row["id"], "unknown", QUANTITY_REVIEW)
                return "needs_review"
        attempts, outcome, error = row["attempts"], "failed", ""
        try:
            code = await asyncio.to_thread(self.secrets.get, row["code_ref"], ctx.user_id)
        except (SecretStoreError, TypeError) as exc:
            self.repo.finish_delivery(row["id"], "abandoned", "code_lost")
            await self._tell(f"❌ Код по сделке {row['deal_id']} утерян ({type(exc).__name__}). Лицензию лучше отозвать и выдать вручную.")
            return "abandoned"
        text = TEMPLATE.format(plan=row["plan"], days=row["duration_days"], code=code)
        try:
            await asyncio.wait_for(client.send_message(row["chat_id"], text), SEND_TIMEOUT)
            outcome = "sent"
        except asyncio.CancelledError:
            raise                                                          # останется 'sending' -> recover_stale -> 'unknown'
        except (ClientAuthError, ClientRateLimited, ClientNotSent, ClientForbidden) as exc:
            outcome, error = "failed", type(exc).__name__                  # отказ/сбой до отправки: повтор безопасен
        except (asyncio.TimeoutError, ClientTransientError) as exc:
            outcome, error = "unknown", type(exc).__name__                 # дошло ли — неизвестно
        except Exception as exc:   # noqa: BLE001 — неожиданный сбой после вызова API тоже неоднозначен
            outcome, error = "unknown", type(exc).__name__
        if outcome == "sent":
            self.repo.finish_delivery(row["id"], "sent")
            self._log(ctx, "ok", row["deal_id"], f"attempt={attempts}")
            await self._drop_secret(ctx, row["code_ref"])
            await self._tell(f"✅ Код {row['plan']} ({row['duration_days']} дн.) отправлен по сделке {row['deal_id']}.")
            return "sent"
        if attempts >= MAX_ATTEMPTS:
            self.repo.finish_delivery(row["id"], "abandoned", error)
            self._log(ctx, "fail", row["deal_id"], f"attempt={attempts};error={error}")
            await self._tell(f"❌ Код по сделке {row['deal_id']} не доставлен после {attempts} попыток ({error}). "
                             f"Код сохранён: повторить /deliver {row['deal_id']}")
            return "abandoned"
        delay = BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]
        self.repo.finish_delivery(row["id"], outcome, error, iso(self.repo.clock() + timedelta(seconds=delay)))
        self._log(ctx, "unknown" if outcome == "unknown" else "fail", row["deal_id"],
                  f"attempt={attempts};error={error}")
        await self._tell(f"⚠️ Код по сделке {row['deal_id']} пока не отправлен (попытка {attempts}/{MAX_ATTEMPTS}, {error}). "
                         f"Повтор через {delay // 60} мин. Код сохранён, новый не выдаётся.")
        return outcome

    async def retry_due(self, ctx: UserContext, client) -> int:
        # Зависшая отправка переводится в unknown и никогда не попадает в автоповтор.
        await asyncio.to_thread(self.repo.recover_stale_sending, iso(self.repo.clock() - STALE_SENDING))
        done = 0
        for delivery_id in await asyncio.to_thread(self.repo.due_deliveries, MAX_ATTEMPTS):
            attempt_id = await asyncio.to_thread(
                ctx.scope.operation_attempt_begin, "service_delivery", str(delivery_id)
            )
            try:
                outcome = await self.send(ctx, client, delivery_id)
            except asyncio.CancelledError:
                # Оставляем started: после рестарта он будет виден в Seller Radar.
                raise
            except Exception as error:  # noqa: BLE001 — не сохраняем тексты исключений/ответов API
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "failed", type(error).__name__)
                raise
            if outcome == "sent":
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "succeeded")
                done += 1
            elif outcome == "unknown":
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "unknown", "send_unknown")
            elif outcome in {"failed", "abandoned"}:
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "failed", outcome)
            else:
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "skipped", outcome)
        return done
