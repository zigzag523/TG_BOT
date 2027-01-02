"""Buyer CRM и чаты: вынесенные методы BotService (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

from bot.dialog_state import DIALOG_TTL, DialogState as _Dialog
from bot.replies import Reply
from core.connections import ClientAuthError, ClientError, ClientForbidden, ClientRateLimited, ClientNotSent, ClientValidationError, ConnectionNotFound
from core.permissions import AccessDenied, Feature
from modules.auto_replies import MAX_REPLY
from modules.chat_resolver import is_direct_chat
from database.repository import iso
from modules.playerok_compliance import review_text as review_playerok_text

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


CRM_LOOKUP_SECONDS = 4


class BuyerOpsMixin:
    async def miniapp_buyer_cohorts(self, telegram_id: int, connection_id: int) -> dict:
        """Aggregate-only, owner-selected store. Never fetch Playerok history here."""
        def current():
            ctx = self.perms.authorize(telegram_id, Feature.NEW_SALES, audit=False)
            if (ctx.team_role is not None or ctx.telegram_id != telegram_id
                    or ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id != connection_id):
                raise PermissionError()
            shop = ctx.scope.get_connection(connection_id)
            if (not shop or shop.id != connection_id or shop.user_id != ctx.user_id
                    or shop.status != "active" or not shop.credentials_ref
                    or not shop.credentials_ref.strip() or not shop.playerok_account_id
                    or shop.playerok_account_id != shop.playerok_account_id.strip()):
                raise PermissionError()
            return ctx, shop

        def snapshot():
            ctx, shop = current()
            now = self.repo.clock()
            data = ctx.scope.buyer_cohort_snapshot(shop.playerok_account_id, now)
            latest, latest_shop = current()
            if (latest.user_id, latest.telegram_id, latest.scope.connection_id,
                    latest_shop.playerok_account_id, latest_shop.credentials_ref) != (
                    ctx.user_id, ctx.telegram_id, ctx.scope.connection_id,
                    shop.playerok_account_id, shop.credentials_ref):
                raise PermissionError()
            return {**data, "connection_id": connection_id, "observed_at": iso(now)}

        if type(connection_id) is not int or connection_id <= 0:
            raise ValueError("invalid_connection_id")
        return await asyncio.to_thread(snapshot)

    async def miniapp_buyers(self, telegram_id: int, *, limit: int = 50, offset: int = 0,
                             sort: str = "spent") -> dict:
        """Buyer CRM по сделкам аккаунта; публичные профили Playerok кэшируются ограниченно."""
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.NEW_SALES)
        if ctx.scope.connection_id is None:
            raise ConnectionNotFound("Выберите подключённый аккаунт Playerok.")
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        last_sync = str(settings.get("buyer_crm_sync_at") or "")
        now = self.repo.clock().astimezone(timezone.utc)
        should_backfill = True
        if last_sync:
            try:
                previous_sync = datetime.strptime(last_sync, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                should_backfill = (now - previous_sync).total_seconds() >= 3600
            except ValueError:
                should_backfill = True

        backfilled = 0
        profiles_checked = 0
        if should_backfill:
            try:
                async with asyncio.timeout(CRM_LOOKUP_SECONDS):
                    _, connection_id, client = await self._api(telegram_id, Feature.NEW_SALES)
                    if connection_id != ctx.scope.connection_id:
                        raise ConnectionNotFound("Сменился активный аккаунт.")
                    # Buyer ID мог не попасть в краткую модель старой сделки. Поднимаем
                    # ограниченный пакет за проход, иначе CRM годами остаётся неполной.
                    missing = await asyncio.to_thread(ctx.scope.deals_missing_buyer_ids, 3)
                    for row in missing:
                        deal_id = str(row.get("playerok_deal_id") or "")
                        if not deal_id:
                            continue
                        try:
                            fresh = await client.get_deal(deal_id)
                            buyer_id = str(fresh.get("buyer_id") or "").strip()
                            if fresh.get("direction") == "OUT" and str(fresh.get("id") or "") == deal_id and buyer_id:
                                backfilled += int(await asyncio.to_thread(ctx.scope.set_deal_buyer_id, deal_id, buyer_id))
                        except (ClientAuthError, ClientForbidden, ClientRateLimited):
                            raise
                        except Exception as error:  # noqa: BLE001 — CRM не должен падать из-за старой сделки
                            log.debug("buyer_crm_backfill: %s", type(error).__name__)

                    # get_user возвращает только публичный профиль. Не опрашиваем более пяти покупателей
                    # за час и повторяем отсутствующие профили не чаще раза в 30 дней.
                    profile_cutoff = iso(now - timedelta(days=30))
                    candidates = await asyncio.to_thread(ctx.scope.buyers_missing_public_profiles, profile_cutoff, 5)
                    for row in candidates:
                        buyer_id = str(row.get("buyer_id") or "").strip()
                        if not buyer_id:
                            continue
                        try:
                            profile = await client.get_user_profile(buyer_id)
                            if str(profile.get("id") or "") != buyer_id:
                                continue
                            profiles_checked += int(await asyncio.to_thread(
                                ctx.scope.save_buyer_public_profile, buyer_id,
                                username=profile.get("username"), display_name=profile.get("display_name"),
                            ))
                        except (ClientAuthError, ClientForbidden, ClientRateLimited):
                            raise
                        except Exception as error:  # noqa: BLE001 — временные API ошибки не кэшируем
                            log.debug("buyer_crm_profile: %s", type(error).__name__)

                    # В том числе фиксируем пустой проход, иначе CRM опрашивал бы Playerok на каждом открытии.
                    await asyncio.to_thread(ctx.scope.update_settings, {"buyer_crm_sync_at": iso(now)})
            except Exception as error:  # noqa: BLE001 — локальная история доступна без обогащения
                log.debug("buyer_crm_sync: %s", type(error).__name__)

        bounded_limit = max(1, min(int(limit), 50))
        bounded_offset = max(0, min(int(offset), 1_000_000))
        bounded_sort = str(sort or "spent").strip().lower()
        if bounded_sort not in {"spent", "sales", "recent", "average"}:
            raise ValueError("unsupported_buyer_sort")
        total = await asyncio.to_thread(ctx.scope.buyer_crm_count)
        rows = await asyncio.to_thread(ctx.scope.buyer_crm_list, bounded_limit, bounded_offset,
                                       sort=bounded_sort)
        enriched = []
        for row in rows:
            deals = max(0, int(row.get("deals_count") or 0))
            sales = max(0, int(row.get("sales_count") or 0))
            purchases = max(0, int(row.get("purchase_count") or sales))
            refunds = max(0, int(row.get("refunds_count") or 0))
            spent = max(0.0, float(row.get("spent_total") or 0))
            if refunds >= 2 and refunds / max(1, deals) >= 0.25:
                suggested, reason = "watch", "Есть повторные возвраты в истории. Проверьте сделки вручную."
            elif purchases >= 3 or spent >= 5000:
                suggested, reason = "vip", "Повторные покупки или высокий суммарный объём покупок."
            else:
                suggested, reason = "regular", "Пока недостаточно подтверждённых признаков для VIP-сегмента."
            enriched.append({**row, "purchase_count": purchases,
                             "suggested_segment": suggested, "segment_reason": reason,
                             "repeat_buyer": purchases >= 2,
                             "average_order_value": round(spent / purchases, 2) if purchases else None})
        coverage = await asyncio.to_thread(ctx.scope.buyer_crm_coverage)
        return {"connection_id": ctx.scope.connection_id, "items": enriched, "count": len(enriched), "total": total,
                "offset": bounded_offset, "limit": bounded_limit, "sort": bounded_sort,
                "has_more": bounded_offset + len(enriched) < total,
                "backfilled": backfilled, "profiles_checked": profiles_checked,
                "coverage": coverage,
                "note": "Покупки = только подтверждённые (CONFIRMED) сделки. Оплаченные, но не подтверждённые сделки показаны в active_count, возвраты — отдельно. Часть старых сделок может не иметь ID покупателя; они показаны отдельно в покрытии CRM."}
    async def miniapp_buyer_profile_update(self, telegram_id: int, buyer_id: str, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) - {"segment", "tags", "note"}:
            raise ValueError("invalid_buyer_profile")
        if not isinstance(payload.get("segment", "regular"), str) or not isinstance(payload.get("note", ""), str):
            raise ValueError("invalid_buyer_profile")
        tags = payload.get("tags", [])
        if not isinstance(tags, list) or len(tags) > 10 or any(not isinstance(tag, str) for tag in tags):
            raise ValueError("invalid_buyer_tags")
        note = payload.get("note", "")
        if len(note) > 500 or len(str(buyer_id or "")) > 128:
            raise ValueError("invalid_buyer_profile")
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.NEW_SALES)
        if ctx.scope.connection_id is None:
            raise ConnectionNotFound("Выберите подключённый аккаунт Playerok.")
        result = await asyncio.to_thread(
            ctx.scope.buyer_profile_save, buyer_id, payload.get("segment", "regular"), tags, note
        )
        if result is None:
            raise ValueError("Покупатель не найден в истории активного аккаунта.")
        await asyncio.to_thread(ctx.scope.log, "buyer_profile_update", "ok", f"buyer={str(buyer_id)[:64]}")
        return result
    @staticmethod
    def _miniapp_buyer_labels(scope) -> dict[str, str]:
        """Публичные подписи покупателей из локального CRM-кэша текущего аккаунта."""
        labels = {}
        for row in scope.buyer_crm_list(200):
            buyer_id = str(row.get("buyer_id") or "")
            display_name = str(row.get("buyer_display_name") or "").strip()
            username = str(row.get("buyer_username") or "").strip().lstrip("@")
            if display_name and username:
                label = f"{display_name} (@{username})"
            elif username:
                label = f"@{username}"
            else:
                label = display_name or "Покупатель Playerok"
            if buyer_id:
                labels[buyer_id] = label[:180]
        return labels
    @staticmethod
    def _miniapp_chat_participants(user_ids: list[str], buyer_labels: dict[str, str]) -> list[dict]:
        # Не подписываем собственного продавца как покупателя: возвращаем только известные CRM-профили.
        return [{"id": user_id[:128], "label": buyer_labels[user_id]}
                for user_id in user_ids[:8] if user_id in buyer_labels]
    async def miniapp_multi_store_inbox(self, telegram_id: int, connection_ids: list[int]) -> dict:
        """Explicit owner stores only, one bounded warm read each; no writes or recovery."""
        if (not isinstance(connection_ids,list) or not 2<=len(connection_ids)<=3
                or not all(type(cid) is int and 1<=cid<2**63 for cid in connection_ids)
                or len(set(connection_ids))!=len(connection_ids)):
            raise ValueError("invalid_inbox_stores")
        selected=tuple(connection_ids)

        def binding():
            ctx=self.perms.authorize(telegram_id,Feature.NEW_MESSAGES,audit=False)
            if ctx.team_role is not None or ctx.telegram_id!=telegram_id or ctx.scope.user_id!=ctx.user_id:
                raise AccessDenied("inbox_owner_only","Обзор нескольких магазинов доступен только владельцу.")
            shops={row.id:row for row in ctx.scope.list_connections() if row.user_id==ctx.user_id}
            rows=[]
            for cid in selected:
                row=shops.get(cid)
                if (row is None or row.status!="active"
                        or not isinstance(row.playerok_account_id,str) or not row.playerok_account_id.strip()
                        or row.playerok_account_id!=row.playerok_account_id.strip()
                        or not isinstance(row.credentials_ref,str) or not row.credentials_ref.strip()
                        or row.credentials_ref!=row.credentials_ref.strip()):
                    raise AccessDenied("inbox_store_unverified","Выберите собственные подтверждённые магазины.")
                rows.append(row)
            stamp=(ctx.user_id,ctx.telegram_id,ctx.plan,ctx.enabled_features,tuple(
                (row.id,row.playerok_account_id,row.credentials_ref,row.updated_at) for row in rows))
            return ctx,{row.id:row for row in rows},stamp

        ctx,shops,original=await asyncio.to_thread(binding)
        client_by_store={}
        for cid in selected:
            try:
                client_by_store[cid]=self.connections.verified_cached_client(ctx.for_connection(cid),shops[cid])
            except ConnectionNotFound:
                client_by_store[cid]=None
        def empty(cid, status):
            return {"connection_id":cid,"status":status,"items":[],"loaded_count":None,
                    "excluded_count":None,"has_next":None,"coverage":"unknown","observed_at":None}

        def projection(page,cid,received_at):
            if not isinstance(page,dict) or page.get("coverage")!="first_page_only":
                return empty(cid,"error")
            items=page.get("items");loaded=page.get("loaded_count");excluded=page.get("excluded_count")
            if (not isinstance(items,list) or type(loaded) is not int or not 0<=loaded<=20
                    or type(excluded) is not int or excluded<0 or excluded+len(items)!=loaded):
                return empty(cid,"error")
            seen=set();safe=[]
            for row in items:
                iid=row.get("id") if isinstance(row,dict) else None
                if (not isinstance(iid,str) or not re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",iid
                ) or iid in seen):
                    return empty(cid,"error")
                seen.add(iid)
                unread=row.get("unread")
                if type(unread) is not int or not 0<=unread<=100000:
                    unread=None
                last=row.get("last_message_at")
                try:
                    parsed=datetime.strptime(last,"%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    last=last if iso(parsed)==last and last<=received_at else None
                except (TypeError,ValueError,OverflowError):
                    last=None
                safe.append({"id":iid,"unread":unread,"last_message_at":last})
            more=page.get("has_next")
            return {"connection_id":cid,"status":"observed","items":safe,"loaded_count":loaded,
                    "excluded_count":excluded,"has_next":more if type(more) is bool else None,
                    "coverage":"first_page_only","observed_at":received_at}

        async def read_one(cid):
            client=client_by_store[cid]
            if client is None:
                return empty(cid,"unavailable")
            current,rows,stamp=await asyncio.to_thread(binding)
            if stamp!=original:
                raise AccessDenied("inbox_scope_changed","Магазины или права изменились. Повторите запрос.")
            try:
                if self.connections.verified_cached_client(current.for_connection(cid),rows[cid]) is not client:
                    raise AccessDenied("inbox_scope_changed","Подключение изменилось. Повторите запрос.")
                async with asyncio.timeout(8):
                    method=getattr(client,"list_chat_observation_page",None)
                    if not callable(method):
                        return empty(cid,"unavailable")
                    page=await method(first=20)
                return projection(page,cid,self.repo.now_iso())
            except AccessDenied:
                raise
            except TimeoutError:
                return empty(cid,"timeout")
            except ClientRateLimited:
                return empty(cid,"rate_limited")
            except (ClientAuthError,ClientForbidden):
                return empty(cid,"denied")
            except (ClientError,ConnectionNotFound):
                return empty(cid,"unavailable")
            except Exception as error:
                log.debug("multi_store_inbox: %s",type(error).__name__)
                return empty(cid,"error")

        # Each subrequest has its own response and fixed deadline; one store
        # failure does not suppress other stores. Scope change invalidates all.
        stores=await asyncio.gather(*(read_one(cid) for cid in selected),return_exceptions=True)
        for result in stores:
            if isinstance(result,BaseException):
                raise result
        final,rows,last_stamp=await asyncio.to_thread(binding)
        if last_stamp!=original:
            raise AccessDenied("inbox_scope_changed","Магазины или права изменились. Повторите запрос.")
        for cid,client in client_by_store.items():
            if client is not None:
                try:
                    same=self.connections.verified_cached_client(final.for_connection(cid),rows[cid]) is client
                except ConnectionNotFound:
                    same=False
                if not same:
                    raise AccessDenied("inbox_scope_changed","Подключение изменилось. Повторите запрос.")
        return {"version":1,"selected_connection_ids":list(selected),"stores":stores,
                "as_of":self.repo.now_iso(),"read_only":True,"coverage":"selected_first_pages_only"}

    async def miniapp_chats(self, telegram_id: int, cursor: str | None = None) -> dict:
        """Inbox: список чатов только текущего подключения; персональные подписи — из CRM-кэша."""
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        page = await client.list_chats(cursor, first=20)
        buyer_labels = await asyncio.to_thread(self._miniapp_buyer_labels, ctx.scope)
        items = []
        for row in page.get("items") or []:
            chat_id = str(row.get("id") or "").strip()
            if not chat_id:
                continue
            user_ids = [str(value)[:128] for value in row.get("user_ids") or [] if value]
            deal_ids = [str(value)[:128] for value in row.get("deal_ids") or [] if value]
            participants = self._miniapp_chat_participants(user_ids, buyer_labels)
            items.append({"id": chat_id[:128], "user_ids": user_ids[:8], "participants": participants,
                          **({"chat_type": row["chat_type"]} if row.get("chat_type") in
                             ("PM", "GROUP", "SUPPORT", "NOTIFICATIONS") else {}),
                          "deal_ids": deal_ids[:8],
                          "unread": None if row.get("unread") is None else max(0, min(int(row["unread"]), 100000))})
        unread = await client.count_unread_chats()
        return {"items": items, "unread_chats": unread if unread >= 0 else None,
                "has_next": bool(page.get("has_next")), "end_cursor": page.get("end_cursor")}
    async def miniapp_chat_detail(self, telegram_id: int, chat_id: str) -> dict:
        chat_id = str(chat_id or "").strip()
        if not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id):
            raise ValueError("invalid_chat_id")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        chat = await client.get_chat(chat_id)
        if str(chat.get("id") or "") != chat_id:
            raise ValueError("Чат не принадлежит активному аккаунту.")
        user_ids = [str(value)[:128] for value in chat.get("user_ids") or [] if value][:8]
        buyer_labels = await asyncio.to_thread(self._miniapp_buyer_labels, ctx.scope)
        participants = self._miniapp_chat_participants(user_ids, buyer_labels)
        messages = chat.get("messages") if isinstance(chat.get("messages"), list) else []
        safe_messages = []
        for row in messages[-50:]:
            if not isinstance(row, dict):
                continue
            text = str(row.get("text") or "")[:2000]
            if text:
                safe_messages.append({"id": str(row.get("id") or "")[:128], "text": text,
                                      "created_at": str(row.get("created_at") or "")[:40],
                                      "sender_id": str(row.get("sender_id") or "")[:128],
                                      **({"system_message": True} if row.get("system_message") is True else {})})
        return {"id": chat_id, "user_ids": user_ids, "participants": participants,
                **({"chat_type": chat["chat_type"]} if chat.get("chat_type") in
                   ("PM", "GROUP", "SUPPORT", "NOTIFICATIONS") else {}),
                "deal_ids": [str(value)[:128] for value in chat.get("deal_ids") or []][:8],
                "messages": safe_messages, "messages_available": chat.get("messages_available", bool(messages)),
                "texting_allowed": chat.get("texting_allowed")}
    async def miniapp_chat_mark_read(self, telegram_id: int, chat_id: str) -> dict:
        chat_id = str(chat_id or "").strip()
        if not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id):
            raise ValueError("invalid_chat_id")
        _ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        chat = await client.get_chat(chat_id)
        if str(chat.get("id") or "") != chat_id:
            raise ValueError("Чат не принадлежит активному аккаунту.")
        confirmed = await client.mark_chat_read(chat_id)
        return {"confirmed": bool(confirmed),
                "message": "Playerok подтвердил прочтение." if confirmed else "Запрос принят; проверьте счётчик непрочитанных позже."}
    async def miniapp_chat_mark_all_read(self, telegram_id: int, *, confirm: bool, limit: int = 100) -> dict:
        if confirm is not True:
            raise ValueError("Требуется подтверждение массовой отметки прочитанного.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("Некорректный лимит чатов.")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        result = await client.mark_all_chats_read(limit=limit)
        await asyncio.to_thread(ctx.scope.log, "miniapp_chats_mark_all_read", "ok",
                                f"marked={int(result.get('marked') or 0)};failed={int(result.get('failed') or 0)}")
        return {"marked": max(0, int(result.get("marked") or 0)),
                "failed": max(0, int(result.get("failed") or 0)),
                "unread_left": int(result.get("unread_left", -1))}
    async def miniapp_chat_send_image(
        self, telegram_id: int, chat_id: str, image_bytes: bytes, mime_type: str,
        text: str, request_id: str,
    ) -> dict:
        chat_id = str(chat_id or "").strip()
        text = str(text or "").strip()
        request_id = str(request_id or "").strip()
        allowed_mimes = {"image/jpeg", "image/png", "image/webp"}
        if (not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id)
                or not 16 <= len(request_id) <= 100 or not re.fullmatch(r"[A-Za-z0-9_-]+", request_id)
                or len(text) > 1000 or mime_type not in allowed_mimes
                or not isinstance(image_bytes, bytes) or not image_bytes or len(image_bytes) > 4 * 1024 * 1024):
            raise ValueError("invalid_chat_image")
        signatures = {
            "image/jpeg": image_bytes.startswith(b"\xff\xd8\xff"),
            "image/png": image_bytes.startswith(b"\x89PNG\r\n\x1a\n"),
            "image/webp": len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP",
        }
        if not signatures.get(mime_type, False):
            raise ValueError("invalid_image_signature")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        if text:
            policy = review_playerok_text(text, kind="message")
            if policy["blocking"]:
                codes = ",".join(item["code"] for item in policy["findings"] if item["blocking"])
                await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "denied", f"policy={codes[:120]}")
                raise ValueError("Исправьте текст сообщения перед отправкой изображения.")
        chat = await client.get_chat(chat_id)
        if str(chat.get("id") or "") != chat_id:
            raise ValueError("Чат не найден в активном аккаунте.")
        if chat.get("texting_allowed") is False:
            raise PermissionError("Playerok запретил отправку сообщений в этот чат.")
        claimed = await asyncio.to_thread(ctx.scope.claim_event, "miniapp_chat_image", request_id)
        if not claimed:
            return {"status": "duplicate", "message": "Этот запрос уже отправлялся. Проверьте чат перед повтором."}
        try:
            await client.send_message_with_image(chat_id, image_bytes, text or None)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "unknown", f"chat={chat_id};request={request_id[:32]}")
            raise
        except ClientForbidden as error:
            # 403 — явный отказ: отправки не было, повтор безопасен после исправления доступа.
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "refused", f"chat={chat_id};source={error.source}")
            try:
                await asyncio.to_thread(ctx.scope.release_event, "miniapp_chat_image", request_id)
            except Exception:  # noqa: BLE001 — маркер не критичен для отказа
                pass
            return {"status": "refused", "reason": error.source,
                    "message": "Playerok запретил отправку изображения. Проверьте доступ к чату и повторите."}
        except Exception as error:  # noqa: BLE001 — исход отправки неясен, повторять нельзя
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "unknown", f"chat={chat_id};{type(error).__name__}")
            return {"status": "unknown", "message": "Исход отправки неизвестен. Проверьте чат в Playerok; автоматического повтора нет."}
        await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "ok", f"chat={chat_id};request={request_id[:32]}")
        return {"status": "sent", "message": "Изображение отправлено."}
    async def _crm_recipient(self, telegram_id, buyer_id, connection_id):
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.NEW_SALES)
        if (type(connection_id) is not int or ctx.scope.connection_id != connection_id
                or not isinstance(buyer_id, str) or not 1 <= len(buyer_id) <= 128):
            raise PermissionError()
        connection = await asyncio.to_thread(ctx.scope.get_connection, connection_id)
        history = await asyncio.to_thread(ctx.scope.buyer_recent_sales, buyer_id)
        if (not history or not connection or connection.status != "active"
                or not connection.playerok_account_id or buyer_id == connection.playerok_account_id):
            raise PermissionError()
        return ctx, connection.playerok_account_id, history

    async def miniapp_buyer_paid_reply(self, telegram_id: int, buyer_id: str, connection_id: int,
                                      payload: dict | None = None) -> dict:
        ctx, seller, _ = await self._crm_recipient(telegram_id, buyer_id, connection_id)
        auto_ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.AUTOREPLY)
        if (auto_ctx.user_id, auto_ctx.scope.connection_id) != (ctx.user_id, connection_id):
            raise PermissionError()
        if payload is not None:
            text, enabled = payload.get("text"), payload.get("enabled")
            if (set(payload) != {"connection_id", "text", "enabled"} or not isinstance(text, str)
                    or len(text) > MAX_REPLY or "\x00" in text or type(enabled) is not bool):
                raise ValueError("invalid_buyer_paid_reply")
            text = text.strip()
            if enabled and not text:
                raise ValueError("buyer_paid_reply_text_required")
            if enabled and review_playerok_text(text, kind="message")["blocking"]:
                raise ValueError("buyer_paid_reply_policy")
            await asyncio.to_thread(ctx.scope.save_buyer_paid_reply, seller, buyer_id, text, enabled)
            await asyncio.to_thread(ctx.scope.log, "buyer_paid_reply_settings", "ok", f"enabled={enabled}")
        rule = await asyncio.to_thread(ctx.scope.buyer_paid_reply, buyer_id)
        return {"text": rule["text"], "enabled": bool(rule["enabled"])} if rule else {"text": "", "enabled": False}

    async def miniapp_buyer_conversation(self, telegram_id: int, buyer_id: str, connection_id: int) -> dict:
        owner_ctx, seller, history = await self._crm_recipient(telegram_id, buyer_id, connection_id)
        shop = await asyncio.to_thread(owner_ctx.scope.get_connection, connection_id)
        if not shop or shop.status != "active" or shop.playerok_account_id != seller:
            raise PermissionError()

        def identity(context):
            return (context.user_id, context.telegram_id, context.team_role,
                    context.scope.connection_id)

        expected = identity(owner_ctx)

        def check_current():
            # Re-authorize both features and compare the exact active store and
            # opaque credential reference, without reading secret material.
            for feature in (Feature.NEW_SALES, Feature.NEW_MESSAGES):
                current = self.perms.authorize(telegram_id, feature, audit=False)
                if identity(current) != expected or current.scope.user_id != owner_ctx.user_id:
                    raise PermissionError()
            active = current.scope.get_connection(connection_id)
            if (not active or active.status != "active" or active.playerok_account_id != seller
                    or active.credentials_ref != shop.credentials_ref):
                raise PermissionError()

        async def checked_result():
            await asyncio.to_thread(check_current)
            return result

        await asyncio.to_thread(check_current)
        ctx, cid, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        if identity(ctx) != expected or cid != connection_id:
            raise PermissionError()
        await asyncio.to_thread(check_current)
        deal_id = history[0]["playerok_deal_id"]
        result = {"history": [{k: row[k] for k in ("item_name", "status", "occurred_at")} for row in history]}
        try:
            deal = await client.get_deal(deal_id)
            if deal.get("id") != deal_id or deal.get("buyer_id") != buyer_id or deal.get("direction") != "OUT":
                return await checked_result()
            await asyncio.to_thread(check_current)
            chat_id = deal.get("chat_id")
            if not chat_id:
                page = await client.list_chats(first=20)
                matches = [row["id"] for row in page["items"] if row.get("id")
                           and is_direct_chat(row, buyer_id, seller)]
                if len(matches) != 1:
                    return await checked_result()
                await asyncio.to_thread(check_current)
                chat_id = matches[0]
            chat = await client.get_chat(chat_id)
        except (ClientError, TimeoutError):
            # Retain local history only while the original recipient scope still holds.
            return await checked_result()
        if chat.get("id") != chat_id or not is_direct_chat(chat, buyer_id, seller):
            return await checked_result()
        result.update(chat_id=chat_id, texting_allowed=chat.get("texting_allowed") is True,
                      messages=[{"buyer": row["sender_id"] == buyer_id, "text": str(row["text"])[:2000]}
                                for row in (chat.get("messages") or [])[-20:]
                                if row.get("text") and row.get("sender_id") in (seller, buyer_id)])
        return await checked_result()

    async def miniapp_chat_send(self, telegram_id: int, chat_id: str, text: str, request_id: str, *,
                                buyer_id: str | None = None, connection_id: int | None = None) -> dict:
        chat_id, text, request_id = str(chat_id or "").strip(), str(text or "").strip(), str(request_id or "").strip()
        if (not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id)
                or not text or len(text) > 2000 or not 16 <= len(request_id) <= 100
                or not re.fullmatch(r"[A-Za-z0-9_-]+", request_id)):
            raise ValueError("invalid_chat_message")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        if connection_id is not None and connection_id != _connection_id:
            raise PermissionError()
        policy = review_playerok_text(text, kind="message")
        if policy["blocking"]:
            codes = ",".join(item["code"] for item in policy["findings"] if item["blocking"])
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "denied", f"policy={codes[:120]}")
            raise ValueError("Сообщение содержит внешние контакты, стороннюю ссылку или предложение оплаты вне Playerok. Исправьте текст.")
        chat = await client.get_chat(chat_id)
        if str(chat.get("id") or "") != chat_id:
            raise ValueError("Чат не найден в активном аккаунте.")
        if chat.get("texting_allowed") is False:
            raise PermissionError("Playerok запретил отправку сообщений в этот чат.")
        if buyer_id is not None or connection_id is not None:
            owner_ctx, seller, _ = await self._crm_recipient(telegram_id, buyer_id, connection_id)
            if ((ctx.user_id, _connection_id) != (owner_ctx.user_id, connection_id)
                    or chat.get("texting_allowed") is not True or not is_direct_chat(chat, buyer_id, seller)):
                raise PermissionError()
        claimed = await asyncio.to_thread(ctx.scope.claim_event, "miniapp_chat_send", request_id)
        if not claimed:
            return {"status": "duplicate", "message": "Этот запрос уже отправлялся. Проверьте чат перед повтором."}
        try:
            await client.send_message(chat_id, text)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "unknown", f"chat={chat_id};request={request_id[:32]}")
            raise
        except ClientForbidden as error:
            # 403 — явный отказ: сообщение не ушло, повтор безопасен после исправления доступа.
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "refused", f"chat={chat_id};source={error.source}")
            try:
                await asyncio.to_thread(ctx.scope.release_event, "miniapp_chat_send", request_id)
            except Exception:  # noqa: BLE001 — маркер не критичен для отказа
                pass
            return {"status": "refused", "reason": error.source,
                    "message": "Playerok запретил отправку сообщения. Проверьте доступ к чату и повторите."}
        except Exception as error:  # noqa: BLE001 — отправка могла пройти, claim оставляем
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "unknown", f"chat={chat_id};{type(error).__name__}")
            return {"status": "unknown", "message": "Исход отправки неизвестен. Проверьте чат в Playerok; автоматического повтора нет."}
        await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "ok", f"chat={chat_id};request={request_id[:32]}")
        return {"status": "sent", "message": "Сообщение отправлено."}
    async def buyer_reply_start(self, telegram_id: int, chat_id: str) -> Reply:
        chat_id = str(chat_id or "").strip()
        if not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id):
            return Reply("⚠️ Некорректный ID чата. Откройте новое уведомление Playerok.")
        try:
            _ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
            chat = await client.get_chat(chat_id)
            if str(chat.get("id") or "") != chat_id:
                return Reply("⚠️ Чат не найден в подключённом аккаунте Playerok.")
            self._dialog[int(telegram_id)] = _Dialog(
                "buyer_reply", "text", self.repo.clock() + DIALOG_TTL, {"chat_id": chat_id},
            )
            return self._dialog_reply(
                "✉️ Ответ покупателю\nНапишите текст сообщения (до 2000 символов). "
                "Перед отправкой проверьте текст; сообщение уйдёт сразу после отправки."
            )
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
    async def buyer_send_message(self, telegram_id: int, chat_id: str, text: str) -> Reply:
        chat_id, text = str(chat_id or "").strip(), str(text or "").strip()
        if not text:
            return Reply("⚠️ Сообщение пустое. Напишите текст ответа.")
        if len(text) > 2000:
            return Reply("⚠️ Максимум 2000 символов. Сократите сообщение.")
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
            chat = await client.get_chat(chat_id)
            if str(chat.get("id") or "") != chat_id:
                return Reply("⚠️ Чат не найден в подключённом аккаунте. Сообщение не отправлено.")
            if chat.get("texting_allowed") is False:
                return Reply("⚠️ Playerok запретил отправку сообщений в этот чат.")
            await client.send_message(chat_id, text)
            await asyncio.to_thread(ctx.scope.log, "buyer_reply", "ok", f"chat={chat_id}")
            return Reply("✅ Сообщение покупателю отправлено.")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
    async def buyer_confirm(self, telegram_id: int, deal_id: str, progress=None) -> Reply:
        deal_id = str(deal_id or "").strip()
        if not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id):
            return Reply("⚠️ Некорректный ID сделки. Откройте актуальное уведомление.")
        event_id = deal_id
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_SALES)
            if progress:
                await progress("🔎 Проверяю актуальный статус сделки в Playerok…")
            deal = await client.get_deal(deal_id)
            if deal.get("direction") != "OUT":
                return Reply("⚠️ Это не исходящая сделка вашего аккаунта.")
            if deal.get("status") == "CONFIRMED":
                return Reply("✅ Сделка уже подтверждена.")
            if deal.get("status") != "SENT":
                return Reply(f"⏳ Сделка сейчас в статусе {deal.get('status') or 'неизвестно'}. Подтвердить можно после передачи товара (SENT).")
            claimed = await asyncio.to_thread(ctx.scope.claim_event, "buyer_confirm", event_id)
            if not claimed:
                return Reply("⏳ Подтверждение этой сделки уже выполнялось. Обновите список сделок и проверьте статус.")
            attempted = False
            try:
                if progress:
                    await progress("✅ Передаю подтверждение Playerok…")
                attempted = True
                if deal.get("quantity") is not None:
                    result = await client.confirm_deal(deal_id, manual=True)
                else:
                    result = await client.confirm_deal(deal_id)
                if result.get("status") != "CONFIRMED":
                    raise RuntimeError("Playerok не подтвердил статус сделки")
            except (ClientNotSent, ClientForbidden, ClientAuthError, ClientRateLimited, ClientValidationError):
                # A definitive rejection/failed pre-send allows a deliberate retry.
                await asyncio.to_thread(ctx.scope.release_event, "buyer_confirm", event_id)
                raise
            except asyncio.CancelledError:
                if not attempted:
                    await asyncio.to_thread(ctx.scope.release_event, "buyer_confirm", event_id)
                raise
            except Exception as error:
                if not attempted:
                    await asyncio.to_thread(ctx.scope.release_event, "buyer_confirm", event_id)
                    raise
                # A timeout or ambiguous response is not proof that the mutation failed.
                await asyncio.to_thread(ctx.scope.log, "buyer_confirm", "unknown",
                                        f"deal={deal_id};{type(error).__name__}")
                return Reply("⚠️ Исход подтверждения неизвестен. Проверьте статус сделки в Playerok. Повторная отправка запроса заблокирована.")
            await asyncio.to_thread(ctx.scope.log, "buyer_confirm", "ok", f"deal={deal_id}")
            return Reply("✅ Сделка подтверждена в Playerok.")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
    async def buyer_refund_prepare(self, telegram_id: int, deal_id: str) -> Reply:
        deal_id = str(deal_id or "").strip()
        if not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id):
            return Reply("⚠️ Некорректный ID сделки. Откройте актуальное уведомление.")
        try:
            _ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_SALES)
            deal = await client.get_deal(deal_id)
            if deal.get("direction") != "OUT":
                return Reply("⚠️ Это не исходящая сделка вашего аккаунта.")
            if deal.get("status") not in {"PAID", "PENDING", "SENT"}:
                return Reply(f"⚠️ Возврат недоступен для текущего статуса сделки: {deal.get('status') or 'неизвестно'}.")
            # Callback содержит только идентификатор; перед фактической записью статус будет проверен ещё раз.
            yes, no = f"b:refund_yes:{deal_id}", f"b:cancel:{deal_id}"
            if max(len(yes.encode("utf-8")), len(no.encode("utf-8"))) > 64:
                return Reply("⚠️ ID сделки слишком длинный для безопасной кнопки. Откройте сделку в Playerok и проверьте её вручную.")
            return Reply(
                f"↩️ Подтвердите возврат\nСделка: {deal_id}\nТекущий статус: {deal.get('status')}\n\n"
                "Playerok переведёт сделку в статус ROLLED_BACK. Это действие нельзя отменить кнопкой бота.",
                (("↩️ Да, оформить возврат", yes), ("❌ Нет, отменить", no)),
            )
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
    async def buyer_refund(self, telegram_id: int, deal_id: str, progress=None) -> Reply:
        deal_id = str(deal_id or "").strip()
        if not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id):
            return Reply("⚠️ Некорректный ID сделки. Откройте актуальное уведомление.")
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_SALES)
            if progress:
                await progress("🔎 Повторно проверяю возможность возврата в Playerok…")
            deal = await client.get_deal(deal_id)
            if deal.get("direction") != "OUT":
                return Reply("⚠️ Возврат отклонён: сделка не принадлежит исходящим продажам этого аккаунта.")
            if deal.get("status") == "ROLLED_BACK":
                return Reply("↩️ Эта сделка уже возвращена.")
            if deal.get("status") not in {"PAID", "PENDING", "SENT"}:
                return Reply(f"⚠️ Возврат недоступен: статус сделки изменился на {deal.get('status') or 'неизвестно'}.")
            claimed = await asyncio.to_thread(ctx.scope.claim_event, "buyer_refund", deal_id)
            if not claimed:
                return Reply("⏳ Возврат этой сделки уже выполнялся. Проверьте статус в Playerok.")
            attempted = False
            try:
                if progress:
                    await progress("↩️ Отправляю запрос возврата в Playerok…")
                attempted = True
                result = await client.rollback_deal(deal_id)
                if result.get("status") != "ROLLED_BACK":
                    raise RuntimeError("Playerok не подтвердил возврат")
            except (ClientNotSent, ClientForbidden, ClientAuthError, ClientRateLimited, ClientValidationError):
                # A definitive rejection/failed pre-send allows a deliberate retry.
                await asyncio.to_thread(ctx.scope.release_event, "buyer_refund", deal_id)
                raise
            except asyncio.CancelledError:
                if not attempted:
                    await asyncio.to_thread(ctx.scope.release_event, "buyer_refund", deal_id)
                raise
            except Exception as error:
                if not attempted:
                    await asyncio.to_thread(ctx.scope.release_event, "buyer_refund", deal_id)
                    raise
                # A timeout or ambiguous response is not proof that the mutation failed.
                await asyncio.to_thread(ctx.scope.log, "buyer_refund", "unknown",
                                        f"deal={deal_id};{type(error).__name__}")
                return Reply("⚠️ Исход возврата неизвестен. Проверьте статус сделки в Playerok. Повторная отправка запроса заблокирована.")
            await asyncio.to_thread(ctx.scope.log, "buyer_refund", "ok", f"deal={deal_id}")
            return Reply("✅ Playerok подтвердил возврат сделки (ROLLED_BACK).")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
