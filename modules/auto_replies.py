"""Автоответы на входящие сообщения. Все правила хранятся в настройках конкретного UserScope."""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta
from typing import Any

from core.connections import ClientAuthError, ClientNotSent
from core.deal_safety import explicit_payment_time, requires_manual_delivery
from core.identifiers import normalize_buyer_id
from core.permissions import Feature, UserContext
from playerok.ports import PlayerokWritePort
from modules.playerok_compliance import review_text as review_playerok_text
from modules.chat_resolver import is_direct_chat, resolve_chat_id

MAX_RULES = 30
MAX_MATCH = 120
MAX_REPLY = 1500
BUYER_PAID_EVENT_MAX_AGE = timedelta(minutes=5)
DEAL_EVENT_REPLIES = {
    "sent": {"SENT"},
    "confirmed": {"CONFIRMED"},
    "refund": {"ROLLED_BACK", "REFUNDED", "REFUND"},
    "failed": {"FAILED", "CANCELLED", "CANCELED"},
}
REVIEW_REPLY_KEYS = {f"review_{rating}" for rating in range(1, 6)}


class AutoReplyInputError(ValueError):
    pass


def validate_rule(contains: str, reply: str, match_type: str = "contains") -> dict[str, str]:
    contains, reply = str(contains).strip(), str(reply).strip()
    match_type = str(match_type or "contains").strip().lower()
    if match_type not in {"contains", "equals", "starts_with"}:
        raise AutoReplyInputError("Тип условия: contains, equals или starts_with.")
    if not contains or len(contains) > MAX_MATCH:
        raise AutoReplyInputError(f"Условие должно содержать от 1 до {MAX_MATCH} символов.")
    if not reply or len(reply) > MAX_REPLY:
        raise AutoReplyInputError(f"Ответ должен содержать от 1 до {MAX_REPLY} символов.")
    result = {"contains": contains, "reply": reply}
    if match_type != "contains":
        result["match_type"] = match_type
    return result


class AutoReplies:
    @staticmethod
    def _render(template: str, values: dict[str, Any]) -> str:
        rendered = str(template)
        for key in ("buyer_name", "buyer_username", "buyer_id", "chat_id"):
            value = "" if key == "chat_id" else str(values.get(key) or "")
            rendered = rendered.replace("{" + key + "}", value)
        # chat_id — только внутренний адрес для API; старые шаблоны очищаем от него.
        return rendered[:MAX_REPLY]

    @staticmethod
    def _require(ctx: UserContext) -> None:
        if Feature.AUTOREPLY not in ctx.enabled_features:
            raise PermissionError("Автоответы не включены для этой подписки.")

    async def add_rule(self, ctx: UserContext, contains: str, reply: str, match_type: str = "contains") -> int:
        self._require(ctx)
        rule = validate_rule(contains, reply, match_type)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        rules = settings.get("auto_reply_rules", [])
        if not isinstance(rules, list):
            rules = []
        if len(rules) >= MAX_RULES:
            raise AutoReplyInputError(f"Можно добавить не более {MAX_RULES} правил.")
        rules.append(rule)
        await asyncio.to_thread(ctx.scope.update_settings, {"auto_reply_rules": rules})
        await asyncio.to_thread(ctx.scope.log, "auto_reply_rule_add", "ok", f"rules={len(rules)}")
        return len(rules)

    async def list_rules(self, ctx: UserContext) -> list[dict[str, str]]:
        self._require(ctx)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        rules = settings.get("auto_reply_rules", [])
        return [r for r in rules if isinstance(r, dict) and isinstance(r.get("contains"), str)
                and isinstance(r.get("reply"), str)] if isinstance(rules, list) else []

    async def remove_rule(self, ctx: UserContext, index: int) -> bool:
        self._require(ctx)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        rules = settings.get("auto_reply_rules", [])
        if not isinstance(rules, list) or not 1 <= index <= len(rules):
            return False
        rules.pop(index - 1)
        await asyncio.to_thread(ctx.scope.update_settings, {"auto_reply_rules": rules})
        await asyncio.to_thread(ctx.scope.log, "auto_reply_rule_remove", "ok", f"index={index}")
        return True

    async def set_rule_enabled(self, ctx: UserContext, index: int, enabled: bool) -> bool:
        self._require(ctx)
        if not isinstance(enabled, bool):
            raise AutoReplyInputError("Некорректное состояние правила.")
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        rules = settings.get("auto_reply_rules", [])
        if not isinstance(rules, list) or not 1 <= index <= len(rules) or not isinstance(rules[index - 1], dict):
            return False
        rules[index - 1] = {**rules[index - 1], "enabled": enabled}
        await asyncio.to_thread(ctx.scope.update_settings, {"auto_reply_rules": rules})
        await asyncio.to_thread(ctx.scope.log, "auto_reply_rule_toggle", "ok", f"index={index};enabled={enabled}")
        return True

    async def set_enabled(self, ctx: UserContext, enabled: bool) -> None:
        self._require(ctx)
        await asyncio.to_thread(ctx.scope.update_settings, {"auto_reply_enabled": bool(enabled)})
        await asyncio.to_thread(ctx.scope.log, "auto_reply_toggle", "ok", f"enabled={bool(enabled)}")

    async def set_paid_reply(self, ctx: UserContext, text: str) -> None:
        self._require(ctx)
        text = str(text).strip()
        if not text or len(text) > MAX_REPLY:
            raise AutoReplyInputError(f"Текст должен содержать от 1 до {MAX_REPLY} символов.")
        await asyncio.to_thread(ctx.scope.update_settings, {"paid_reply_text": text})
        await asyncio.to_thread(ctx.scope.log, "paid_reply_set", "ok", f"len={len(text)}")

    async def set_paid_reply_enabled(self, ctx: UserContext, enabled: bool) -> None:
        self._require(ctx)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        if enabled and not str(settings.get("paid_reply_text") or "").strip():
            raise AutoReplyInputError("Сначала задайте текст: /paid_reply_set ТЕКСТ")
        await asyncio.to_thread(ctx.scope.update_settings, {"paid_reply_enabled": bool(enabled)})
        await asyncio.to_thread(ctx.scope.log, "paid_reply_toggle", "ok", f"enabled={bool(enabled)}")

    async def set_event_reply(self, ctx: UserContext, event: str, text: str, enabled: bool) -> None:
        self._require(ctx)
        if (event not in DEAL_EVENT_REPLIES and event not in REVIEW_REPLY_KEYS) or not isinstance(enabled, bool):
            raise AutoReplyInputError("Неизвестное событие автоответа.")
        clean = str(text or "").strip()
        if enabled and not clean:
            raise AutoReplyInputError("Сначала заполните текст ответа для выбранного события.")
        if len(clean) > MAX_REPLY:
            raise AutoReplyInputError(f"Текст должен содержать не более {MAX_REPLY} символов.")
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        current = settings.get("deal_event_replies")
        current = dict(current) if isinstance(current, dict) else {}
        current[event] = {"text": clean, "enabled": enabled}
        await asyncio.to_thread(ctx.scope.update_settings, {"deal_event_replies": current})
        await asyncio.to_thread(ctx.scope.log, "deal_event_reply_set", "ok", f"event={event};enabled={enabled}")

    async def send_buyer_reminder(self, ctx: UserContext, client: PlayerokWritePort,
                                  deal: dict[str, Any]) -> str:
        """Одно напоминание по SENT-сделке; не отправляет, если последнее сообщение от покупателя."""
        if Feature.AUTOREPLY not in ctx.enabled_features:
            return "skipped"
        deal_id = str(deal.get("playerok_deal_id") or deal.get("id") or "").strip()
        buyer_id = str(deal.get("buyer_id") or "").strip()
        if not deal_id or not buyer_id:
            return "skipped"
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        if settings.get("buyer_reminder_enabled") is not True:
            return "disabled"
        event_key = deal_id[:128]
        if not await asyncio.to_thread(ctx.scope.claim_event, "buyer_silence_reminder", event_key):
            return "duplicate"
        try:
            fresh = await client.get_deal(deal_id)
            if str(fresh.get("status") or "").upper() != "SENT":
                return "status_changed"
            fresh_buyer = str(fresh.get("buyer_id") or buyer_id)
            if fresh_buyer != buyer_id:
                return "buyer_changed"
            chat_id = await resolve_chat_id(client, {**fresh, "id": deal_id, "buyer_id": buyer_id})
            if not chat_id:
                await asyncio.to_thread(ctx.scope.release_event, "buyer_silence_reminder", event_key)
                return "chat_unresolved"
            chat = await client.get_chat(chat_id)
            messages = chat.get("messages") if isinstance(chat, dict) else []
            if not isinstance(messages, list) or not messages:
                return "message_history_unavailable"
            _index, latest = max(enumerate(messages),
                                 key=lambda pair: (str(pair[1].get("created_at") or ""), pair[0]))
            latest_sender = str(latest.get("sender_id") or "")
            if not latest_sender:
                return "message_author_unknown"
            if latest_sender == buyer_id:
                return "buyer_replied"
            template = str(settings.get("buyer_reminder_text") or
                           "Здравствуйте! Подскажите, пожалуйста, всё ли получилось с получением товара? Если всё в порядке, подтвердите заказ в Playerok. Если нужна помощь — напишите мне здесь.").strip()
            item_name = str(fresh.get("item_name") or deal.get("item_name") or "товар")[:160]
            text = template.replace("{item_name}", item_name)[:MAX_REPLY]
            decision = review_playerok_text(text, kind="message")
            if decision.get("blocking"):
                await asyncio.to_thread(ctx.scope.log, "buyer_silence_reminder", "denied",
                                        f"policy={','.join(row.get('code', '') for row in decision.get('findings', []))[:120]}")
                return "policy_blocked"
        except asyncio.CancelledError:
            # No write started: releasing the claim cannot duplicate a reminder.
            await asyncio.to_thread(ctx.scope.release_event, "buyer_silence_reminder", event_key)
            raise
        except Exception as error:
            await asyncio.to_thread(ctx.scope.release_event, "buyer_silence_reminder", event_key)
            await asyncio.to_thread(ctx.scope.log, "buyer_silence_reminder", "fail", type(error).__name__)
            raise

        # As for deal_event_reply, the persisted claim survives a lost ACK,
        # cancellation or process restart. Only a typed proof of no write frees it.
        try:
            await client.send_message(chat_id, text)
        except ClientNotSent as error:
            await asyncio.to_thread(ctx.scope.release_event, "buyer_silence_reminder", event_key)
            await asyncio.to_thread(ctx.scope.log, "buyer_silence_reminder", "fail", type(error).__name__)
            raise
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.log, "buyer_silence_reminder", "unknown", "cancelled")
            raise
        except Exception as error:
            await asyncio.to_thread(ctx.scope.log, "buyer_silence_reminder", "unknown", type(error).__name__)
            if isinstance(error, ClientAuthError):
                raise  # Existing scheduler must still handle authentication failure.
            return "unknown"
        await asyncio.to_thread(ctx.scope.log, "buyer_silence_reminder", "ok", f"deal={event_key}")
        return "sent"

    async def handle_deal_event(self, ctx: UserContext, client: PlayerokWritePort, deal: dict[str, Any]) -> str:
        """Однократный автоответ на SENT/CONFIRMED/REFUND/FAILED с проверкой свежего статуса."""
        if Feature.AUTOREPLY not in ctx.enabled_features or deal.get("direction") != "OUT":
            return "skipped"
        status = str(deal.get("status") or "").upper()
        event = next((key for key, statuses in DEAL_EVENT_REPLIES.items() if status in statuses), None)
        if event is None:
            return "skipped"
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        configured = settings.get("deal_event_replies")
        configured = configured.get(event) if isinstance(configured, dict) else None
        if not isinstance(configured, dict) or configured.get("enabled") is not True:
            return "off"
        template = str(configured.get("text") or "").strip()
        deal_id, chat_id = str(deal.get("id") or ""), str(deal.get("chat_id") or "")
        if not template or not deal_id or not chat_id:
            return "incomplete"
        buyer_name = deal.get("buyer_name") or deal.get("buyer_username")
        if not buyer_name and deal.get("buyer_id"):
            try:
                profile = await client.get_user_profile(str(deal["buyer_id"]))
                buyer_name = profile.get("display_name") or profile.get("username")
            except Exception:  # noqa: BLE001
                buyer_name = ""
        text = self._render(template, {"buyer_name": buyer_name,
                                       "buyer_username": deal.get("buyer_username"),
                                       "buyer_id": deal.get("buyer_id"), "chat_id": ""})
        policy = review_playerok_text(text, kind="message")
        if policy["blocking"]:
            codes = ",".join(item["code"] for item in policy["findings"] if item["blocking"])
            await asyncio.to_thread(ctx.scope.log, "deal_event_reply", "denied", f"event={event};policy={codes[:100]}")
            return "blocked_policy"
        event_key = f"{event}:{deal_id}"
        if not await asyncio.to_thread(ctx.scope.claim_event, "deal_event_reply", event_key):
            return "duplicate"
        try:
            fresh = await client.get_deal(deal_id)
            fresh_status = str(fresh.get("status") or "").upper()
            if (fresh.get("direction") != "OUT" or fresh_status not in DEAL_EVENT_REPLIES[event]
                    or (fresh.get("chat_id") and str(fresh["chat_id"]) != chat_id)):
                await asyncio.to_thread(ctx.scope.release_event, "deal_event_reply", event_key)
                return "stale"
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.release_event, "deal_event_reply", event_key)
            raise
        except Exception as error:  # noqa: BLE001
            await asyncio.to_thread(ctx.scope.release_event, "deal_event_reply", event_key)
            await asyncio.to_thread(ctx.scope.log, "deal_event_reply", "fail", f"event={event};{type(error).__name__}")
            return "error"
        try:
            await client.send_message(chat_id, text)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.log, "deal_event_reply", "unknown", f"event={event};deal={deal_id}")
            raise
        except Exception as error:  # noqa: BLE001 — результат отправки может быть неизвестен
            await asyncio.to_thread(ctx.scope.log, "deal_event_reply", "unknown", f"event={event};{type(error).__name__}")
            return "unknown"
        await asyncio.to_thread(ctx.scope.log, "deal_event_reply", "ok", f"event={event};deal={deal_id}")
        return "sent"

    async def handle_review(self, ctx: UserContext, client: PlayerokWritePort, deal: dict[str, Any]) -> str:
        """Ответ на отзыв 1–5 звёзд, если отзыв пришёл в обновлении сделки Playerok."""
        if Feature.AUTOREPLY not in ctx.enabled_features or deal.get("direction") != "OUT":
            return "skipped"
        review = deal.get("review")
        if not isinstance(review, dict):
            return "skipped"
        try:
            rating = int(review.get("rating"))
        except (TypeError, ValueError, OverflowError):
            return "invalid_rating"
        if not 1 <= rating <= 5:
            return "invalid_rating"
        event = f"review_{rating}"
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        configured = settings.get("deal_event_replies")
        configured = configured.get(event) if isinstance(configured, dict) else None
        if not isinstance(configured, dict) or configured.get("enabled") is not True:
            return "off"
        template = str(configured.get("text") or "").strip()
        deal_id = str(deal.get("id") or "")
        review_id = str(review.get("id") or "") or f"{deal_id}:{rating}"
        chat_id = str(deal.get("chat_id") or "")
        if not template or not deal_id or not chat_id:
            return "incomplete"
        buyer_name = deal.get("buyer_name") or deal.get("buyer_username")
        if not buyer_name and deal.get("buyer_id"):
            try:
                profile = await client.get_user_profile(str(deal["buyer_id"]))
                buyer_name = profile.get("display_name") or profile.get("username")
            except Exception:  # noqa: BLE001
                buyer_name = ""
        text = self._render(template, {"buyer_name": buyer_name,
                                       "buyer_username": deal.get("buyer_username"),
                                       "buyer_id": deal.get("buyer_id"), "chat_id": ""})
        policy = review_playerok_text(text, kind="message")
        if policy["blocking"]:
            await asyncio.to_thread(ctx.scope.log, "review_auto_reply", "denied", f"rating={rating};policy=blocked")
            return "blocked_policy"
        event_key = f"{rating}:{review_id}"
        if not await asyncio.to_thread(ctx.scope.claim_event, "review_auto_reply", event_key):
            return "duplicate"
        try:
            fresh = await client.get_deal(deal_id)
            if (fresh.get("direction") != "OUT"
                    or (fresh.get("chat_id") and str(fresh["chat_id"]) != chat_id)
                    or str(fresh.get("status") or "").upper() in {"ROLLED_BACK", "REFUNDED", "FAILED", "CANCELLED"}):
                await asyncio.to_thread(ctx.scope.release_event, "review_auto_reply", event_key)
                return "stale"
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.release_event, "review_auto_reply", event_key)
            raise
        except Exception as error:  # noqa: BLE001
            await asyncio.to_thread(ctx.scope.release_event, "review_auto_reply", event_key)
            await asyncio.to_thread(ctx.scope.log, "review_auto_reply", "fail", f"rating={rating};{type(error).__name__}")
            return "error"
        try:
            await client.send_message(chat_id, text)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.log, "review_auto_reply", "unknown", f"rating={rating};review={review_id}")
            raise
        except Exception as error:  # noqa: BLE001
            await asyncio.to_thread(ctx.scope.log, "review_auto_reply", "unknown", f"rating={rating};{type(error).__name__}")
            return "unknown"
        await asyncio.to_thread(ctx.scope.log, "review_auto_reply", "ok", f"rating={rating};review={review_id}")
        return "sent"

    async def handle_paid(self, ctx: UserContext, client: PlayerokWritePort, deal: dict[str, Any],
                          *, new_order: bool = False) -> str:
        """Одно сообщение покупателю сразу после оплаты: только живое событие PAID, fresh-check, дедупликация по сделке."""
        if Feature.AUTOREPLY not in ctx.enabled_features:
            return "skipped"
        if deal.get("direction") != "OUT" or deal.get("status") != "PAID":
            return "skipped"
        deal_id = str(deal.get("id") or "")
        if not deal_id:
            return "incomplete"
        buyer_id = normalize_buyer_id(deal.get("buyer_id"))
        fresh = None
        if not buyer_id and ctx.scope.connection_id is not None:
            try:
                fresh = await client.get_deal(deal_id)
            except Exception as error:  # noqa: BLE001
                await asyncio.to_thread(ctx.scope.log, "paid_reply", "fail", type(error).__name__)
                return "error"
            buyer_id = normalize_buyer_id(fresh.get("buyer_id"))
        if buyer_id and ctx.scope.connection_id is not None:
            rule = await asyncio.to_thread(ctx.scope.buyer_paid_reply, buyer_id)
            if rule and rule["enabled"]:
                if not new_order:
                    return "stale"
                return await self._send_buyer_paid_reply(ctx, client, deal_id, buyer_id, rule, fresh)

        settings = await asyncio.to_thread(ctx.scope.get_settings)
        text = str(settings.get("paid_reply_text") or "").strip()
        if settings.get("paid_reply_enabled") is not True or not text:
            return "off"
        chat_id = str(deal.get("chat_id") or "")
        if not chat_id:
            return "incomplete"
        buyer_name = deal.get("buyer_name") or deal.get("buyer_username")
        if not buyer_name and deal.get("buyer_id"):
            try:
                profile = await client.get_user_profile(str(deal["buyer_id"]))
                buyer_name = profile.get("display_name") or profile.get("username")
            except Exception:  # noqa: BLE001 — ответ не должен зависеть от публичного профиля
                buyer_name = ""
        text = self._render(text, {"buyer_name": buyer_name,
                                   "buyer_username": deal.get("buyer_username"),
                                   "buyer_id": deal.get("buyer_id"), "chat_id": chat_id})
        policy = review_playerok_text(text, kind="message")
        if policy["blocking"]:
            codes = ",".join(item["code"] for item in policy["findings"] if item["blocking"])
            await asyncio.to_thread(ctx.scope.log, "paid_reply", "denied", f"policy={codes[:120]}")
            return "blocked_policy"
        if not await asyncio.to_thread(ctx.scope.claim_event, "paid_reply", deal_id):
            return "duplicate"
        try:
            fresh = fresh if fresh is not None else await client.get_deal(deal_id)
            if (fresh.get("direction") != "OUT" or fresh.get("status") not in ("PAID", "SENT")
                    or (fresh.get("buyer_id") and normalize_buyer_id(fresh["buyer_id"]) != buyer_id)
                    or (fresh.get("chat_id") and str(fresh["chat_id"]) != chat_id)):
                await asyncio.to_thread(ctx.scope.release_event, "paid_reply", deal_id)
                return "stale"
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.release_event, "paid_reply", deal_id)    # до отправки — безопасно повторить
            raise
        except Exception as error:
            await asyncio.to_thread(ctx.scope.release_event, "paid_reply", deal_id)
            await asyncio.to_thread(ctx.scope.log, "paid_reply", "fail", f"deal={deal_id};{type(error).__name__}")
            return "error"
        return await self._send_paid_text(ctx, client, deal_id, chat_id, text)

    async def _send_buyer_paid_reply(self, ctx: UserContext, client: PlayerokWritePort, deal_id: str,
                                     buyer_id: str, rule: dict, fresh: dict | None) -> str:
        # Shared with the default reply, including if the seller later disables the custom rule.
        # Проверки идут ДО claim: отказ/устаревшая оплата не должна оставлять маркер
        # duplicate и блокировать повтор после исправления.
        fresh = fresh if fresh is not None else await client.get_deal(deal_id)
        chat_id = str(fresh.get("chat_id") or "")
        recipient = str(fresh.get("buyer_id") or "")
        if (fresh.get("id") != deal_id or fresh.get("direction") != "OUT"
                or fresh.get("status") != "PAID" or normalize_buyer_id(recipient) != buyer_id
                or buyer_id == normalize_buyer_id(rule["seller_id"]) or not chat_id
                or requires_manual_delivery(fresh)):
            return "stale"
        paid_at = explicit_payment_time(fresh)
        if paid_at is None:
            return "stale"
        enabled_at = datetime.fromisoformat(rule["updated_at"])
        now = datetime.fromisoformat(ctx.scope.now_iso())
        if not (paid_at >= enabled_at and now - BUYER_PAID_EVENT_MAX_AGE <= paid_at <= now + timedelta(seconds=1)):
            return "stale"
        chat = await client.get_chat(chat_id)
        if (chat.get("id") != chat_id or chat.get("texting_allowed") is not True
                or not is_direct_chat(chat, recipient, rule["seller_id"])):
            await asyncio.to_thread(ctx.scope.log, "paid_reply", "denied", "buyer_chat_unverified")
            return "chat_unverified"
        text = rule["text"]
        if review_playerok_text(text, kind="message")["blocking"]:
            await asyncio.to_thread(ctx.scope.log, "paid_reply", "denied", "buyer_text_policy")
            return "blocked_policy"
        if await asyncio.to_thread(ctx.scope.buyer_paid_reply, buyer_id) != rule:
            return "rule_changed"
        if not await asyncio.to_thread(ctx.scope.claim_event, "paid_reply", deal_id):
            return "duplicate"
        # Правило могло измениться между проверкой и отправкой — тогда повторим позже.
        if await asyncio.to_thread(ctx.scope.buyer_paid_reply, buyer_id) != rule:
            await asyncio.to_thread(ctx.scope.release_event, "paid_reply", deal_id)
            return "rule_changed"
        return await self._send_paid_text(ctx, client, deal_id, chat_id, text)

    @staticmethod
    async def _send_paid_text(ctx: UserContext, client: PlayerokWritePort, deal_id: str,
                              chat_id: str, text: str) -> str:
        try:
            await client.send_message(chat_id, text)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.log, "paid_reply", "unknown", f"deal={deal_id};cancelled")
            raise                      # маркер остаётся: сообщение могло уйти
        except Exception as error:
            await asyncio.to_thread(ctx.scope.log, "paid_reply", "unknown", f"deal={deal_id};{type(error).__name__}")
            return "unknown"
        await asyncio.to_thread(ctx.scope.log, "paid_reply", "ok", f"deal={deal_id}")
        return "sent"

    async def handle_incoming(self, ctx: UserContext, client: PlayerokWritePort, message: dict[str, Any]) -> bool:
        if Feature.AUTOREPLY not in ctx.enabled_features:
            return False
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        if settings.get("auto_reply_enabled") is not True:
            return False
        text = str(message.get("text") or "").strip()
        chat_id = str(message.get("chat_id") or "")
        if not text or not chat_id:
            return False
        rules = settings.get("auto_reply_rules", [])
        if not isinstance(rules, list):
            return False
        folded = text.casefold()
        match = next((r for r in rules if isinstance(r, dict) and r.get("enabled") is not False
                      and isinstance(r.get("contains"), str) and isinstance(r.get("reply"), str)
                      and ((r.get("match_type", "contains") == "contains" and r["contains"].casefold() in folded)
                           or (r.get("match_type") == "equals" and r["contains"].casefold() == folded)
                           or (r.get("match_type") == "starts_with" and folded.startswith(r["contains"].casefold())))), None)
        if match is None:
            return False
        message_id = str(message.get("id") or "")
        key = message_id or hashlib.sha256(f"{chat_id}|{text}".encode()).hexdigest()
        if not await asyncio.to_thread(ctx.scope.claim_event, "auto_reply", key):
            return False
        buyer_name = message.get("buyer_name") or message.get("buyer_username")
        buyer_username = message.get("buyer_username")
        if not buyer_name and message.get("author_id"):
            try:
                profile = await client.get_user_profile(str(message["author_id"]))
                buyer_name = profile.get("display_name") or profile.get("username")
                buyer_username = buyer_username or profile.get("username")
            except Exception:  # noqa: BLE001 — автоответ не должен ломаться из-за публичного профиля
                pass
        reply_text = self._render(str(match["reply"]), {
            "buyer_id": message.get("author_id"),
            "buyer_name": buyer_name,
            "buyer_username": buyer_username,
            "chat_id": "",
        })
        policy = review_playerok_text(reply_text, kind="message")
        if policy["blocking"]:
            codes = ",".join(item["code"] for item in policy["findings"] if item["blocking"])
            await asyncio.to_thread(ctx.scope.log, "auto_reply_send", "denied", f"policy={codes[:120]}")
            return False
        try:
            await client.send_message(chat_id, reply_text)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.release_event, "auto_reply", key)
            raise
        except Exception:
            # Отправка могла пройти, а ответ API потеряться. Не снимаем дедупликацию,
            # чтобы не послать покупателю одно и то же сообщение повторно.
            await asyncio.to_thread(ctx.scope.log, "auto_reply_send", "unknown", f"message={key[:64]}")
            return False
        await asyncio.to_thread(ctx.scope.log, "auto_reply_send", "ok", f"message={key[:64]}")
        return True
