"""Пересоздание карточек (RECREATE_ITEMS), отдельно от перевыставления EXPIRED.

Порядок для каждой карточки; на любом сбое старая карточка остаётся нетронутой, пакет останавливается:
1. owner-check старой карточки и резервная копия (в БД, до записи на площадке);
2. create новой -> publish бесплатным тарифом -> ожидание статуса APPROVED;
3. сравнение новой карточки с ожидаемыми данными (название, цена, описание);
4. перечитывание резервной копии, и только затем remove старой + проверка результата.
Повтор после обрыва продолжает с сохранённого new_item_id, не создавая дубль.
НЕ ПРОВЕРЕНО на живом Playerok: publish/APPROVED нужно проверить на одной реальной карточке.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from core.listing_safety import QUANTITY_ITEM_NOTICE, QuantityItemError, is_quantity_item, require_standard_item
from core.connections import (ClientAuthError, ClientError, ClientItemNotFound, ClientNotSent,
                              ClientRateLimited, ClientTransientError)
from core.permissions import UserContext
from database.repository import iso, utcnow

# Короткое активное ожидание; при долгой модерации сохраняем этап и продолжаем позже.
VERIFY_POLLS, VERIFY_DELAY = 5, 1.5
WRITE_PAUSE = 0.5  # общий pacing уже обеспечивает PlayerokClient/ApiGate
OLD_ITEM_AGE_DAYS = 15                      # значение по умолчанию; срок настраивается пользователем в пределах ниже
MIN_AGE_DAYS, MAX_AGE_DAYS = 1, 29
APPROVAL_LIFETIME_DAYS = 30                 # расчётная модель проекта, не подтверждённый общий срок Playerok
OLD_ITEM_PAGE_SIZE, OLD_ITEM_MAX_PAGES = 20, 15
OLD_ITEM_SCAN_DELAY = 2.5  # пауза перед каждым дополнительным запросом даты approvalDate
OLD_ITEM_PAGE_DELAY = 2.0  # пауза между страницами списка
MAX_OLD_ITEMS_PER_RUN = 30
RETRY_AFTER, MAX_RETRIES = timedelta(minutes=1), 3
BAD_FINAL = frozenset({"DECLINED", "BLOCKED", "EXPIRED", "DELETED", "REMOVED"})


class RecreateInputError(ValueError):
    pass


def normalize_age_days(value: Any) -> int:
    """Проверяет окно до окончания карточки: целое число 1–29 дней."""
    text = str(value).strip()
    if not text.isdigit() or not MIN_AGE_DAYS <= int(text) <= MAX_AGE_DAYS:
        raise RecreateInputError(f"Укажите целое число дней от {MIN_AGE_DAYS} до {MAX_AGE_DAYS}.")
    return int(text)


def age_days_from_settings(settings: dict[str, Any]) -> int:
    """Возвращает порог возраста карточки; старые настройки переводятся из окна до окончания."""
    return APPROVAL_LIFETIME_DAYS - expiry_days_from_settings(settings)


def expiry_days_from_settings(settings: dict[str, Any]) -> int:
    """Сколько дней до EXPIRED должно оставаться для попадания карточки в пересоздание.

    Старый ключ recreate_age_days хранил возраст карточки. Пересчитываем его так,
    чтобы после обновления пользователь получил ровно прежнюю выборку товаров.
    """
    try:
        if "recreate_expiry_days" in settings:
            return normalize_age_days(settings["recreate_expiry_days"])
        if "recreate_age_days" in settings:
            old_age = normalize_age_days(settings["recreate_age_days"])
            return APPROVAL_LIFETIME_DAYS - old_age
        return OLD_ITEM_AGE_DAYS
    except RecreateInputError:
        return OLD_ITEM_AGE_DAYS


def remaining_days_from_approval(approval_date: Any, now: datetime) -> int | None:
    """Оценка дней до EXPIRED: проектная модель 30 дней от approvalDate."""
    approved = _parse_utc(approval_date)
    if approved is None:
        return None
    remaining = (approved + timedelta(days=APPROVAL_LIFETIME_DAYS) - now.astimezone(timezone.utc)).total_seconds()
    return max(0, math.ceil(remaining / 86400))


def _same_price(a: Any, b: Any) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except (InvalidOperation, ValueError):
        return False


def compare_item(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Список расхождений между ожидаемой карточкой и фактической; пусто — совпало."""
    diff = []
    if str(actual.get("name") or "").strip() != str(expected["name"]).strip():
        diff.append("name")
    if not _same_price(actual.get("price"), expected["price"]):
        diff.append("price")
    if str(actual.get("description") or "").strip() != str(expected["description"]).strip():
        diff.append("description")
    return diff


def _parse_utc(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def compare_recreate_snapshots(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Сверяет всю копируемую структуру, не выводя значения приватных dataFields."""
    diff = compare_item(old, new)
    if old.get("category_id") != new.get("category_id"):
        diff.append("category")
    if old.get("obtaining_id") != new.get("obtaining_id"):
        diff.append("obtaining_type")
    old_attrs = json.dumps(old.get("attributes"), ensure_ascii=False, sort_keys=True, default=str)
    new_attrs = json.dumps(new.get("attributes"), ensure_ascii=False, sort_keys=True, default=str)
    if old_attrs != new_attrs:
        diff.append("attributes")
    old_fields = {str(x.get("fieldId")): str(x.get("value")) for x in old.get("fields", [])}
    new_fields = {str(x.get("fieldId")): str(x.get("value")) for x in new.get("fields", [])}
    if old_fields != new_fields:
        diff.append("data_fields")
    if len(new.get("photo_urls", [])) < len(old.get("photo_urls", [])):
        diff.append("photos")
    if new.get("masked"):
        diff.append("masked_fields")
    return diff


class RecreateService:
    def __init__(self, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable = utcnow):
        self._sleep, self._clock = sleep, clock

    @staticmethod
    def _log_stage(stage: str, started: float, outcome: str = "ok") -> None:
        logging.getLogger(__name__).info(
            "recreate_step stage=%s elapsed=%.1fs outcome=%s",
            stage, time.monotonic() - started, outcome,
        )

    async def run(
        self, ctx: UserContext, client, items: list[dict],
        should_stop: Callable[[], bool] = lambda: False, progress=None,
    ) -> dict:
        rep: dict[str, Any] = {"done": [], "failed": [], "stopped": ""}
        total = len(items)
        for index, item in enumerate(items, start=1):
            if should_stop():
                rep["stopped"] = "Остановлено по вашей команде."
                break
            old_id = str(item["old_item_id"])
            if progress:
                await progress(f"🔁 Пересоздаю карточку {index} из {total} · ID {old_id[:18]}…")
            try:
                outcome = await self.recreate_one(ctx, client, item)
            except ClientAuthError:
                raise
            except ClientRateLimited:
                outcome = "лимит запросов Playerok"
            except Exception as error:   # noqa: BLE001 — исход неизвестен: старую не трогаем
                ctx.scope.recreate_update(old_id, "unknown", error=type(error).__name__)
                outcome = f"исход неизвестен ({type(error).__name__})"
            if outcome == "done":
                rep["done"].append(old_id)
                if progress:
                    await progress(f"✅ Готово {index} из {total} карточек")
                await self._sleep(WRITE_PAUSE)
                continue
            rep["failed"].append((old_id, outcome))
            rep["stopped"] = "Остановлено: старая карточка не удалена, остальные не тронуты."
            if progress:
                await progress(f"⚠️ Операция остановлена на карточке {index} из {total}")
            break
        return rep

    async def recreate_one(self, ctx: UserContext, client, item: dict) -> str:
        scope, old_id = ctx.scope, str(item["old_item_id"])
        expected = {k: item[k] for k in ("name", "price", "description")}
        payload = {k: v for k, v in item.items() if k != "old_item_id"}
        old = await client.get_item(old_id)                        # owner-check и снимок до записи
        if is_quantity_item(old) or is_quantity_item(item):
            return QUANTITY_ITEM_NOTICE
        backup = json.dumps({"old": {k: old.get(k) for k in ("id", "name", "price", "status", "description")},
                             "expected": expected}, ensure_ascii=False)
        mode, op = await asyncio.to_thread(scope.recreate_begin, old_id, backup)
        if mode == "busy":
            return "прошлая операция не завершена (проверьте карточки на Playerok)"
        new_id = op["new_item_id"]
        if mode == "new":
            try:
                created = await client.create_item(payload)
            except ClientRateLimited:
                scope.recreate_update(old_id, "failed", error="rate_limited_on_create")
                return "лимит запросов Playerok (карточка не создана)"
            except ClientAuthError:
                scope.recreate_update(old_id, "unknown", error="auth")
                raise
            except ClientNotSent as error:   # запись на Playerok не отправлялась: можно безопасно повторить
                scope.recreate_update(old_id, "failed", error="not_sent")
                return f"карточка не создана, старая осталась: {error}"
            except Exception as error:   # noqa: BLE001 — создание могло пройти: повтор только вручную
                scope.recreate_update(old_id, "unknown", error=type(error).__name__)
                return f"исход создания неизвестен ({str(error)[:120] or type(error).__name__}); проверьте черновики"
            new_id = str(created.get("id") or "")
            if not new_id:
                scope.recreate_update(old_id, "unknown", error="no_new_id")
                return "Playerok не вернул ID новой карточки; проверьте черновики"
            scope.recreate_update(old_id, "created", new_item_id=new_id)
            if is_quantity_item(created):
                scope.recreate_update(old_id, "failed", error=QUANTITY_ITEM_NOTICE)
                return QUANTITY_ITEM_NOTICE
        return await self._continue(ctx, client, old_id, new_id, op["status"], expected)

    async def _continue(self, ctx: UserContext, client, old_id: str, new_id: str, op_status: str, expected: dict) -> str:
        """Публикация, ожидание APPROVED, сравнение и удаление старой; используется и для повтора после сбоя."""
        scope = ctx.scope
        if new_id == old_id:
            await asyncio.to_thread(scope.recreate_update, old_id, "failed", error="same_item_id")
            return "Playerok вернул ID оригинала. Копия не подтверждена, оригинал сохранён."
        if op_status not in ("published", "approved"):
            draft = await client.get_item(new_id)
            if is_quantity_item(draft):
                return QUANTITY_ITEM_NOTICE
            if draft.get("status") != "DRAFT":        # уже опубликована (исход прошлой попытки был неясен)
                op_status = "published"
                scope.recreate_update(old_id, "published")
        if op_status not in ("published", "approved"):
            free_id = await client.free_priority_status(new_id, expected["price"])
            if free_id is None:
                scope.recreate_update(old_id, "created", error="no_free_tariff")
                return f"бесплатный тариф не найден — платный не выбираю; черновик {new_id} создан, старая осталась"
            try:
                await client.publish_item(new_id, free_id)
            except ClientRateLimited:
                scope.recreate_update(old_id, "created", error="rate_limited_on_publish")
                return f"лимит запросов при публикации {new_id}; старая осталась"
            except ClientAuthError:
                scope.recreate_update(old_id, "unknown", error="auth")
                raise
            except Exception as error:   # noqa: BLE001
                scope.recreate_update(old_id, "unknown", error=type(error).__name__)
                return f"исход публикации {new_id} неизвестен; старая осталась"
            scope.recreate_update(old_id, "published")
        fresh = await self._wait_approved(client, new_id)
        if fresh is None:
            scope.recreate_update(old_id, "published", error="not_approved_yet")
            return f"{new_id} не получила APPROVED вовремя; старая осталась (повторите загрузку файла позже)"
        if fresh.get("status") in BAD_FINAL:
            scope.recreate_update(old_id, "failed", error=f"final_{fresh.get('status')}")
            return f"{new_id} получила статус {fresh.get('status')}; старая осталась"
        if is_quantity_item(fresh):
            return QUANTITY_ITEM_NOTICE
        diff = compare_item(expected, fresh)
        if diff:
            scope.recreate_update(old_id, "failed", error="mismatch:" + ",".join(diff))
            return f"{new_id} отличается от ожидаемой ({', '.join(diff)}); старая осталась"
        scope.recreate_update(old_id, "approved")
        saved = await asyncio.to_thread(scope.recreate_get, old_id)            # копия должна быть на месте перед удалением
        try:
            ok_backup = bool(saved and json.loads(saved["backup_json"]).get("old", {}).get("id") == old_id)
        except (ValueError, AttributeError):
            ok_backup = False
        if not ok_backup:
            scope.recreate_update(old_id, "approved", error="backup_missing")
            return "резервная копия не найдена — старую не удаляю"
        if is_quantity_item(await client.get_item(old_id)):
            return QUANTITY_ITEM_NOTICE
        if not await client.remove_item(old_id, expected_status="APPROVED"):
            scope.recreate_update(old_id, "approved", error="remove_refused")
            return f"{new_id} опубликована, но старую удалить не удалось"
        scope.recreate_update(old_id, "done")
        scope.log("recreate", "ok", f"old={old_id};new={new_id}")
        return "done"

    async def find_older_than_15_days(
        self, client, limit: int = 1, excluded_ids: set[str] | None = None
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Совместимая обёртка: срок по умолчанию (15 дней)."""
        return await self.find_older_than(client, limit, excluded_ids, OLD_ITEM_AGE_DAYS)

    async def find_older_than(
        self, client, limit: int = 1, excluded_ids: set[str] | None = None, age_days: int = OLD_ITEM_AGE_DAYS,
        ctx: UserContext | None = None, progress=None,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Ищет собственные APPROVED-карточки старше age_days по approvalDate, от самых старых к новым.

        С ctx работает через кэш товаров (обновляется одним проходом, даты запрашиваются только у новых);
        без ctx — прежний прямой обход Playerok."""
        age_days = normalize_age_days(age_days)
        if ctx is not None:
            return await self._find_older_cached(ctx, client, limit, excluded_ids, age_days, progress)
        limit = max(1, min(int(limit), MAX_OLD_ITEMS_PER_RUN))
        excluded_ids = {str(value) for value in (excluded_ids or set())}
        now = self._clock().astimezone(timezone.utc)
        cutoff = now - timedelta(days=age_days)
        candidates: list[dict[str, Any]] = []
        cursor = None
        checked = 0
        truncated = False
        for page_no in range(OLD_ITEM_MAX_PAGES):
            page = await client.list_my_items("APPROVED", cursor, OLD_ITEM_PAGE_SIZE)
            rows = page.get("items", [])
            if not isinstance(rows, list):
                raise ClientError("Playerok вернул некорректный список товаров.")
            for row in rows:
                item_id = str(row.get("id") or "")
                if not item_id or item_id in excluded_ids or is_quantity_item(row):
                    continue
                approved_text = row.get("approval_date")
                if not approved_text:
                    if checked:
                        await self._sleep(OLD_ITEM_SCAN_DELAY)
                    approved_text = await client.get_item_approval_date(item_id)
                checked += 1
                approved = _parse_utc(approved_text)
                if approved is None or approved > cutoff:
                    continue
                candidates.append({
                    "id": item_id, "name": str(row.get("name") or "Без названия")[:70],
                    "approval_date": approved.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "age_days": (now - approved).days,
                    "remaining_days": remaining_days_from_approval(approved, now),
                })
            has_next = bool(page.get("has_next"))
            next_cursor = page.get("end_cursor")
            if not has_next or not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
            if page_no + 1 >= OLD_ITEM_MAX_PAGES:
                truncated = True
            else:
                await self._sleep(OLD_ITEM_PAGE_DELAY)
        candidates.sort(key=lambda entry: entry["approval_date"])
        return candidates[:limit], checked, truncated

    async def _find_older_cached(self, ctx, client, limit, excluded_ids, age_days, progress):
        from modules.item_sync import ItemSync
        limit = max(1, min(int(limit), MAX_OLD_ITEMS_PER_RUN))
        excluded = {str(v) for v in (excluded_ids or set())}
        await ItemSync(self._sleep).run(ctx, client, ("APPROVED",), progress)
        now = self._clock().astimezone(timezone.utc)
        cutoff = (now - timedelta(days=age_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = await asyncio.to_thread(ctx.scope.items_cache_old, "APPROVED", cutoff, limit + len(excluded))
        checked = await asyncio.to_thread(ctx.scope.items_cache_count, "APPROVED")
        out = []
        for row in rows:
            if row["id"] in excluded:
                continue
            approved = _parse_utc(row["approval_date"])
            if approved is None:
                continue
            out.append({"id": row["id"], "name": str(row["name"])[:70],
                        "approval_date": approved.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "age_days": (now - approved).days,
                        "remaining_days": remaining_days_from_approval(approved, now)})
        return out[:limit], checked, False

    async def run_older_items(
        self, ctx: UserContext, client, item_ids: list[str],
        should_stop: Callable[[], bool] = lambda: False, age_days: int = OLD_ITEM_AGE_DAYS,
    ) -> dict:
        """Пересоздаёт выбранные старые APPROVED-карточки без сохранения секретных полей в БД."""
        rep: dict[str, Any] = {"done": [], "failed": [], "skipped": [], "stopped": ""}
        for old_id in item_ids[:MAX_OLD_ITEMS_PER_RUN]:
            if should_stop():
                rep["stopped"] = "Остановлено по вашей команде."
                break
            item_started = time.monotonic()
            try:
                outcome, detail = await self._recreate_old_one(ctx, client, str(old_id), normalize_age_days(age_days))
            except ClientAuthError:
                logging.getLogger(__name__).info("recreate_old_item outcome=auth_error elapsed=%.1fs",
                                                 time.monotonic() - item_started)
                raise
            except ClientRateLimited:
                logging.getLogger(__name__).info("recreate_old_item outcome=rate_limited elapsed=%.1fs",
                                                 time.monotonic() - item_started)
                rep["stopped"] = "Playerok ограничил частоту запросов; серия остановлена."
                break
            except QuantityItemError:
                outcome, detail = "skipped", QUANTITY_ITEM_NOTICE
            except Exception as error:  # noqa: BLE001 — до удаления старой карточки не доходим
                ctx.scope.recreate_update(str(old_id), "unknown", error=type(error).__name__)
                outcome, detail = "failed", f"ошибка {type(error).__name__}; старая карточка сохранена"
            logging.getLogger(__name__).info("recreate_old_item outcome=%s elapsed=%.1fs",
                                             outcome, time.monotonic() - item_started)
            if outcome == "done":
                rep["done"].append(str(old_id))
                await self._sleep(WRITE_PAUSE)
            elif outcome == "skipped":
                rep["skipped"].append((str(old_id), detail))
            else:
                rep["failed"].append((str(old_id), detail))
                rep["stopped"] = "Серия остановлена: старые карточки не удалены при ошибке."
                break
        return rep

    async def _recreate_old_one(self, ctx: UserContext, client, old_id: str,
                                age_days: int = OLD_ITEM_AGE_DAYS) -> tuple[str, str]:
        stage_started = time.monotonic()
        try:
            snapshot = await client.get_recreate_snapshot(old_id)
        except Exception:
            self._log_stage("old_snapshot", stage_started, "error")
            raise
        self._log_stage("old_snapshot", stage_started)
        if is_quantity_item(snapshot):
            return "skipped", QUANTITY_ITEM_NOTICE
        if snapshot.get("status") != "APPROVED":
            return "skipped", f"статус изменился на {snapshot.get('status') or 'неизвестен'}"
        approved = _parse_utc(snapshot.get("approval_date"))
        if approved is None or approved > self._clock().astimezone(timezone.utc) - timedelta(days=age_days):
            days_before_expiry = APPROVAL_LIFETIME_DAYS - age_days
            return "skipped", f"до окончания срока осталось больше {days_before_expiry} дн. по approvalDate"
        if snapshot.get("blockers"):
            reason = "копирование невозможно: " + ", ".join(snapshot["blockers"])
            if snapshot.get("masked"):
                reason += (
                    ". Если у вас есть исходные значения, откройте «Мои товары», выберите "
                    "«Пересоздать товары из Excel» и заполните ID старой карточки и данные вручную. "
                    "Проверьте предпросмотр и "
                    "подтвердите замену, если она разрешена правилами Playerok о дубликатах."
                )
            return "skipped", reason

        # В БД только безопасные метаданные. Логин/пароль и dataFields остаются в памяти.
        backup = json.dumps({
            "mode": "auto", "old": {k: snapshot.get(k) for k in ("id", "name", "price", "status", "description", "approval_date")},
            "expected": {k: snapshot.get(k) for k in ("name", "price", "description")},
        }, ensure_ascii=False)
        existing = await asyncio.to_thread(ctx.scope.recreate_get, old_id)
        if existing and existing.get("status") == "failed" and existing.get("new_item_id"):
            return "failed", "предыдущая копия осталась на Playerok; сначала проверьте её вручную"
        mode, operation = await asyncio.to_thread(ctx.scope.recreate_begin, old_id, backup)
        if mode == "busy":
            if operation.get("status") == "unknown" and not operation.get("new_item_id"):
                try:
                    expected = (json.loads(operation.get("backup_json") or "{}") or {}).get("expected") or {}
                except ValueError:
                    expected = {}
                found, adopted_id = await self.reconcile_unknown(ctx, client, old_id, expected)
                if found == "adopted" and adopted_id:
                    return await self._continue_old(ctx, client, old_id, adopted_id, "created", snapshot)
                if found == "ambiguous":
                    return "failed", "найдено несколько подходящих черновиков; проверьте вручную и нажмите /recreate_ack"
            return "failed", "предыдущая операция не завершена; повторное создание заблокировано"
        new_id = operation.get("new_item_id")
        if mode == "new":
            stage_started = time.monotonic()
            try:
                created = await client.create_recreated_item(snapshot)
            except ClientAuthError:
                self._log_stage("create_copy", stage_started, "auth_error")
                await asyncio.to_thread(ctx.scope.recreate_update, old_id, "unknown", None, "auth")
                raise
            except ClientRateLimited:
                self._log_stage("create_copy", stage_started, "rate_limited")
                await asyncio.to_thread(ctx.scope.recreate_update, old_id, "failed", None, "rate_limited_on_create")
                return "failed", "лимит запросов при создании; оригинал оставлен"
            except QuantityItemError:
                await asyncio.to_thread(ctx.scope.recreate_update, old_id, "failed", error=QUANTITY_ITEM_NOTICE)
                return "skipped", QUANTITY_ITEM_NOTICE
            except ClientNotSent as error:   # до items.create не дошли: побочных эффектов нет → пропуск, серия продолжается
                self._log_stage("create_copy", stage_started, "not_sent")
                await asyncio.to_thread(ctx.scope.recreate_update, old_id, "failed", None, "not_sent")
                return "skipped", f"копия не создана, оригинал цел: {error}"
            except Exception as error:  # noqa: BLE001 — создание могло успеть пройти
                self._log_stage("create_copy", stage_started, "unknown")
                await asyncio.to_thread(ctx.scope.recreate_update, old_id, "unknown", None, type(error).__name__)
                return "failed", f"исход создания неизвестен ({str(error)[:120] or type(error).__name__}); проверьте черновики"
            self._log_stage("create_copy", stage_started)
            new_id = str(created.get("id") or "")
            if not new_id:
                await asyncio.to_thread(ctx.scope.recreate_update, old_id, "unknown", None, "no_new_id")
                return "failed", "Playerok не вернул ID копии; проверьте черновики"
            await asyncio.to_thread(ctx.scope.recreate_update, old_id, "created", new_id, "")
            initial_profile = created
        else:
            initial_profile = None
        return await self._continue_old(ctx, client, old_id, str(new_id), operation["status"], snapshot,
                                        initial_profile=initial_profile)

    async def _continue_old(self, ctx: UserContext, client, old_id: str, new_id: str, op_status: str,
                            old_snapshot: dict, initial_profile: dict | None = None) -> tuple[str, str]:
        scope = ctx.scope
        if new_id == old_id:
            await asyncio.to_thread(scope.recreate_update, old_id, "failed", error="same_item_id")
            return "failed", "Playerok вернул ID оригинала. Копия не подтверждена, оригинал сохранён."
        require_standard_item(old_snapshot)
        require_standard_item(initial_profile or {})
        if op_status not in ("published", "approved"):
            # Ответ create уже содержит статус. Не делаем лишний GET после успешного создания.
            new_profile = (initial_profile if initial_profile and initial_profile.get("status") is not None
                           else await client.get_item(new_id))
            require_standard_item(new_profile)
            if str(new_profile.get("status") or "").upper() != "DRAFT":
                op_status = "published"
                await asyncio.to_thread(scope.recreate_update, old_id, "published")
        if op_status not in ("published", "approved"):
            stage_started = time.monotonic()
            try:
                free_id = await client.free_priority_status(new_id, old_snapshot["price"])
            except Exception:
                self._log_stage("free_priority_status", stage_started, "error")
                raise
            self._log_stage("free_priority_status", stage_started)
            if not free_id:
                await asyncio.to_thread(scope.recreate_update, old_id, "created", None, "no_free_tariff")
                return "failed", f"бесплатный тариф не найден; черновик {new_id}, оригинал оставлен"
            await self._sleep(WRITE_PAUSE)
            stage_started = time.monotonic()
            try:
                await client.publish_item(new_id, free_id)
            except ClientAuthError:
                self._log_stage("publish_copy", stage_started, "auth_error")
                await asyncio.to_thread(scope.recreate_update, old_id, "unknown", None, "auth")
                raise
            except ClientRateLimited:
                # HTTP 429 означает, что публикация отклонена лимитом. Черновик уже создан,
                # поэтому сохраняем его ID и возобновляем именно публикацию, не создавая копию.
                self._log_stage("publish_copy", stage_started, "rate_limited")
                await asyncio.to_thread(scope.recreate_update, old_id, "created", new_id, "rate_limited_on_publish")
                return "failed", f"Playerok ограничил публикацию копии {new_id}; черновик сохранён, оригинал оставлен"
            except Exception as error:  # noqa: BLE001
                self._log_stage("publish_copy", stage_started, "unknown")
                await asyncio.to_thread(scope.recreate_update, old_id, "unknown", None, type(error).__name__)
                return "failed", f"исход публикации {new_id} неизвестен; оригинал оставлен"
            self._log_stage("publish_copy", stage_started)
            await asyncio.to_thread(scope.recreate_update, old_id, "published")

        stage_started = time.monotonic()
        fresh = await self._wait_approved(client, new_id)
        if is_quantity_item(fresh):
            return "failed", QUANTITY_ITEM_NOTICE
        self._log_stage("approval_wait", stage_started, "approved" if fresh else "pending")
        if fresh is None:
            await asyncio.to_thread(scope.recreate_update, old_id, "published", None, "not_approved_yet")
            return "failed", f"копия {new_id} ещё не получила APPROVED; оригинал оставлен, повтор через /recreate_retry"
        if fresh.get("status") in BAD_FINAL:
            await asyncio.to_thread(scope.recreate_update, old_id, "failed", None, f"final_{fresh.get('status')}")
            return "failed", f"копия {new_id} получила статус {fresh.get('status')}; оригинал оставлен"

        stage_started = time.monotonic()
        try:
            new_snapshot = await client.get_recreate_snapshot(new_id)
        except Exception:
            self._log_stage("verify_copy_snapshot", stage_started, "error")
            raise
        self._log_stage("verify_copy_snapshot", stage_started)
        require_standard_item(new_snapshot)
        differences = compare_recreate_snapshots(old_snapshot, new_snapshot)
        if new_snapshot.get("id") != new_id:
            differences.append("ID")
        if new_snapshot.get("blockers") or differences:
            detail = ", ".join(differences or new_snapshot.get("blockers", []))
            await asyncio.to_thread(scope.recreate_update, old_id, "failed", None, "mismatch:" + detail[:150])
            return "failed", f"копия {new_id} не совпала ({detail}); оригинал оставлен"
        await asyncio.to_thread(scope.recreate_update, old_id, "approved")
        saved = await asyncio.to_thread(scope.recreate_get, old_id)
        try:
            backup_ok = bool(saved and json.loads(saved["backup_json"]).get("old", {}).get("id") == old_id)
        except (ValueError, KeyError, TypeError):
            backup_ok = False
        if not backup_ok:
            await asyncio.to_thread(scope.recreate_update, old_id, "approved", None, "backup_missing")
            return "failed", "резервная копия не найдена; оригинал оставлен"

        # remove_item сам делает owner/status-check непосредственно перед DELETE.
        # Не выполняем перед ним ещё один GET: в штатном пути это был лишний сетевой запрос.
        await self._sleep(WRITE_PAUSE)
        stage_started = time.monotonic()
        try:
            removed = await client.remove_item(old_id, expected_status="APPROVED")
        except Exception:
            self._log_stage("remove_old", stage_started, "error")
            raise
        self._log_stage("remove_old", stage_started, "confirmed" if removed else "not_confirmed")
        if not removed:
            # Статус читаем только при отказе условного удаления — обычно это означает SOLD/изменение статуса.
            try:
                old_now = await client.get_item(old_id)
                require_standard_item(old_now)
                old_status = str(old_now.get("status") or "").upper()
            except ClientItemNotFound:
                old_status = "DELETED"
            if old_status == "SOLD":
                if not await client.remove_item(new_id, expected_status="APPROVED"):
                    await asyncio.to_thread(scope.recreate_update, old_id, "approved", None, "sold_copy_remove_failed")
                    return "failed", f"оригинал уже продан; копия {new_id} осталась, требуется ручная проверка"
                await asyncio.to_thread(scope.recreate_update, old_id, "failed", None, "old_sold")
                return "skipped", "оригинал успели продать во время пересоздания; копия удалена"
            await asyncio.to_thread(scope.recreate_update, old_id, "approved", None,
                                    f"remove_not_verified:{old_status or 'unknown'}")
            return "failed", f"копия {new_id} проверена, но удаление оригинала не подтверждено (статус {old_status or 'неизвестен'})"
        await asyncio.to_thread(scope.recreate_update, old_id, "done")
        await asyncio.to_thread(scope.log, "recreate_old_15d", "ok", f"old={old_id};new={new_id}")
        return "done", new_id

    async def reconcile_unknown(self, ctx: UserContext, client, old_id: str, expected: dict[str, Any]) -> tuple[str, str | None]:
        """Исход create был неизвестен: ищем среди DRAFT единственную неучтённую карточку с тем же названием и ценой.

        ('adopted', id) — найдена ровно одна, ID сохранён и операция продолжится как обычно (сравнение с оригиналом
        перед удалением старой карточки остаётся); ('ambiguous', None) — кандидатов несколько; ('none', None) — не найдено
        (отсутствие среди DRAFT не доказывает, что копии нет, поэтому снятие блокировки остаётся ручным: /recreate_ack).
        """
        require_standard_item(expected)
        name, price = str(expected.get("name") or ""), expected.get("price")
        if not name:
            return "none", None
        known = await asyncio.to_thread(ctx.scope.recreate_known_item_ids)
        matches: list[str] = []
        cursor = None
        for page_no in range(3):
            page = await client.list_my_items("DRAFT", cursor, 24)
            for item in page.get("items", []):
                if (not is_quantity_item(item) and str(item.get("id")) not in known and str(item.get("name") or "") == name
                        and _same_price(item.get("price"), price)):
                    matches.append(str(item["id"]))
            if not page.get("has_next") or not page.get("end_cursor"):
                break
            cursor = page["end_cursor"]
            await self._sleep(OLD_ITEM_PAGE_DELAY)
        if len(matches) == 1:
            await asyncio.to_thread(ctx.scope.recreate_update, old_id, "created", matches[0], "adopted_draft")
            await asyncio.to_thread(ctx.scope.log, "recreate", "ok", f"adopted_draft old={old_id}")
            return "adopted", matches[0]
        return ("ambiguous" if matches else "none"), None

    async def recover_pending(self, ctx: UserContext, client, limit: int = 3, *, force: bool = False) -> dict:
        """Восстанавливает только уже созданные копии или сверяет неизвестное создание; не создаёт дубли."""
        cutoff = iso(self._clock() if force else self._clock() - RETRY_AFTER)
        rows = await asyncio.to_thread(ctx.scope.recovery_attempt_candidates, "recreate", cutoff, limit)
        if not rows:
            return {"done": [], "failed": [], "stopped": "", "adopted": [], "checked": 0}
        attempts: dict[str, int] = {}
        for row in rows:
            old_id = str(row["old_item_id"])
            attempts[old_id] = await asyncio.to_thread(ctx.scope.operation_attempt_begin, "recreate", old_id)
        try:
            report = await self.retry_pending(ctx, client, limit, force=force)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            for attempt_id in attempts.values():
                await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, "unknown", type(error).__name__)
            raise
        for old_id, attempt_id in attempts.items():
            current = await asyncio.to_thread(ctx.scope.recreate_get, old_id)
            status = str((current or {}).get("status") or "unknown")
            if status == "done":
                result, code = "succeeded", ""
            elif status == "failed":
                result, code = "failed", str((current or {}).get("error") or "operation_failed")
            else:
                result, code = "unknown", "still_pending"
            await asyncio.to_thread(ctx.scope.operation_attempt_finish, attempt_id, result, code)
        report["checked"] = len(rows)
        return report

    async def retry_pending(self, ctx: UserContext, client, limit: int = 3, *, force: bool = False) -> dict:
        """Повтор неудачных публикаций пересоздания: не создаёт карточки заново, а продолжает с сохранённого new_item_id.

        Не чаще раза в RETRY_AFTER на операцию и не более MAX_RETRIES попыток; auth/лимит запросов останавливают проход.
        """
        rep: dict[str, Any] = {"done": [], "failed": [], "stopped": "", "adopted": []}
        before = iso(self._clock() if force else self._clock() - RETRY_AFTER)
        for row in await asyncio.to_thread(ctx.scope.recreate_unresolved, before, limit):
            try:
                backup = json.loads(row["backup_json"])
                if backup.get("mode") != "auto":
                    continue
                found, adopted_id = await self.reconcile_unknown(ctx, client, row["old_item_id"], backup.get("expected") or {})
            except ClientAuthError:
                raise
            except ClientRateLimited:
                rep["stopped"] = "лимит запросов Playerok"
                return rep
            except Exception:   # noqa: BLE001 — сверка необязательна; ручной путь остаётся
                continue
            if found == "adopted":
                rep["adopted"].append(row["old_item_id"])      # продолжит обычный проход ниже/следующий запуск повтора
        for row in await asyncio.to_thread(ctx.scope.recreate_pending, MAX_RETRIES, before, limit):
            old_id = row["old_item_id"]
            try:
                backup = json.loads(row["backup_json"])
                require_standard_item(backup.get("old") or {})
                require_standard_item(backup.get("expected") or {})
                await asyncio.to_thread(ctx.scope.recreate_bump, old_id)
                if backup.get("mode") == "auto":
                    old_snapshot = await client.get_recreate_snapshot(old_id)
                    require_standard_item(old_snapshot)
                    old_status = str(old_snapshot.get("status") or "").upper()
                    if old_status == "SOLD":
                        # Если оригинал успели купить, копию убираем только пока она сама ещё не продана.
                        copy = await client.get_item(row["new_item_id"])
                        require_standard_item(copy)
                        copy_status = str(copy.get("status") or "").upper()
                        if copy_status in {"APPROVED", "DRAFT", "PENDING"} and await client.remove_item(
                            row["new_item_id"], expected_status=copy_status
                        ):
                            await asyncio.to_thread(ctx.scope.recreate_update, old_id, "failed", None, "old_sold_copy_removed")
                            outcome = ("failed", "оригинал уже продан; новая копия удалена, пересоздание отменено")
                        else:
                            await asyncio.to_thread(ctx.scope.recreate_update, old_id, "approved", None, "old_sold_copy_cleanup_pending")
                            outcome = ("failed", "оригинал уже продан; не удалось безопасно удалить копию — нужна проверка")
                    elif old_status != "APPROVED":
                        await asyncio.to_thread(ctx.scope.recreate_update, old_id, "failed", None, f"old_status_{old_status or 'unknown'}")
                        outcome = ("failed", "оригинал больше не APPROVED; удаление отменено")
                    else:
                        outcome = await self._continue_old(ctx, client, old_id, row["new_item_id"], row["status"], old_snapshot)
                else:
                    require_standard_item(await client.get_item(old_id))
                    outcome = await self._continue(ctx, client, old_id, row["new_item_id"], row["status"], backup["expected"])
            except ClientAuthError:
                raise
            except ClientRateLimited:
                rep["stopped"] = "лимит запросов Playerok"
                break
            except QuantityItemError:
                await asyncio.to_thread(ctx.scope.recreate_update, old_id, "failed", error=QUANTITY_ITEM_NOTICE)
                outcome = QUANTITY_ITEM_NOTICE
            except Exception as error:   # noqa: BLE001
                ctx.scope.recreate_update(old_id, row["status"], error=type(error).__name__)
                outcome = f"сбой повтора ({type(error).__name__})"
            if isinstance(outcome, tuple):
                result, detail = outcome
            else:
                result, detail = outcome, outcome
            if result == "done":
                rep["done"].append(old_id)
            else:
                rep["failed"].append((old_id, detail))
            await self._sleep(WRITE_PAUSE)
        return rep

    async def _wait_approved(self, client, new_id: str) -> dict | None:
        """Короткое активное ожидание; при долгой модерации этап published остаётся для /recreate_retry."""
        for attempt in range(VERIFY_POLLS):
            if attempt:
                await self._sleep(VERIFY_DELAY)
            try:
                got = await client.get_item(new_id)
            except (ClientRateLimited, ClientAuthError):
                raise
            except ClientTransientError:
                # SDK уже выполнил внутренние повторы чтения. Не запускаем ещё один цикл
                # поверх cooldown/5xx: published сохранён, повтор продолжит эту же копию.
                logging.getLogger(__name__).warning("recreate_approval_check outcome=transient_error")
                return None
            except ClientError:
                raise
            if got.get("status") == "APPROVED" or got.get("status") in BAD_FINAL:
                return got
        return None
