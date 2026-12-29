"""Выставление товаров по правилам Excel: одноразово (N штук) и по расписанию («каждые 30 минут»).

Принципы (создание карточек необратимо засоряет аккаунт, поэтому любая неясность — стоп):
- каждое правило = одна задача automation_tasks (task_type «listing_rule»); тело правила (включая данные
  товара/логины) лежит только в SecretStore, в БД — безопасные настройки расписания и история;
- идемпотентность: ключ товара = метка правила + номер запуска + позиция + содержимое; он резервируется
  через claim_excel_import_row — рестарт/повтор запуска не создаёт дубль;
- момент запуска фиксируется (current_run_at): повтор того же запуска даёт те же названия ({time}, {date});
- неясный исход запроса к Playerok → задача ставится на паузу, повторной отправки нет;
- «Playerok отклонил поля» → пауза (повтор не поможет); сбой «не отправлено» → повтор в следующий тик,
  3 подряд → пауза; лимит запросов → тихий повтор позже; суточный лимит товаров по тарифу.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from core.listing_safety import QUANTITY_ITEM_NOTICE, QuantityItemError, is_quantity_item
from core.connections import (ClientAuthError, ClientForbidden, ClientNotSent, ClientRateLimited,
                              ClientTransientError, ClientValidationError)
from core.permissions import Feature, UserContext
from database.models import Plan
from database.repository import iso
from modules.excel import ExcelInputError
from modules.listing_rules import (MAX_ITEMS_PER_RUN, advance, expand_rule, initial_schedule, schedule_state)

log = logging.getLogger(__name__)
TASK_TYPE = "listing_rule"
HISTORY_LIMIT = 20
MAX_FAILURES = 3
RETRY_MINUTES = 15
RECONCILE_DELAYS = (3.0, 10.0)   # паузы между повторными сверками после неподтверждённой записи (в тестах можно ())
DRAFT_SCAN_PAGES = 3
DAY_LIMITS = {Plan.START: 0, Plan.PRO: 100, Plan.ULTRA: 300}      # товаров за 24 ч на пользователя
OWNER_DAY_LIMIT = 500
STATE_LABELS = {"active": "🟢 работает", "waiting": "⏳ ждёт старта", "stopped": "⏹ остановлено вами",
                "finished": "✅ завершено", "paused_unknown": "⛔ пауза: неясный исход",
                "paused_error": "⛔ пауза: ошибка", "paused_limit": "⏸ суточный лимит"}


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def day_limit(ctx: UserContext) -> int:
    return OWNER_DAY_LIMIT if ctx.is_owner else DAY_LIMITS.get(ctx.plan, 0)


class ListingScheduleService:
    def __init__(self, repo, secrets, notify: Callable[[int, str], Awaitable[None]] | None = None,
                 pause: float = 0.6):
        self.repo, self.secrets, self.notify, self.pause = repo, secrets, notify, pause

    # ───────────── доступ и создание ─────────────

    @staticmethod
    def check_access(ctx: UserContext, rules: list[dict]) -> None:
        if Feature.EXCEL_IMPORT_LISTING not in ctx.enabled_features:
            raise PermissionError("Выставление товаров из Excel не включено в вашем тарифе.")
        repeating = [r["key"] for r in rules if r.get("enabled") and r.get("interval_minutes")]
        if repeating and Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
            raise PermissionError("Расписание («Интервал») требует возможности «Повторная автоматизация». "
                                  "Строки без интервала выставятся один раз: уберите интервал или смените тариф. "
                                  "Правила с интервалом: " + ", ".join(repeating))
        if any(r.get("enabled") and r.get("publish") for r in rules) and day_limit(ctx) <= 0:
            raise PermissionError("Ваш тариф не позволяет массовое выставление.")

    def preview_lines(self, rules: list[dict], tz: tzinfo) -> list[str]:
        lines = []
        for r in rules:
            if not r["enabled"]:
                lines.append(f"• {r['key']}: ⚪ выключено (Вкл = нет) — пропускается")
                continue
            when = "один раз сразу" if not r["interval_minutes"] else f"каждые {_human_minutes(r['interval_minutes'])}"
            if r.get("start_at"):
                when += f", старт {datetime.fromisoformat(r['start_at']).astimezone(tz):%Y-%m-%d %H:%M}"
            if r.get("stop_at"):
                when += f", до {datetime.fromisoformat(r['stop_at']).astimezone(tz):%Y-%m-%d %H:%M}"
            if r.get("max_runs"):
                when += f", не более {r['max_runs']} запусков"
            lines.append(f"• {r['key']}: {r['per_run']} шт. × «{r['name'][:30]}» по {r['price']} ₽ — {when}; "
                         + ("публикация" if r["publish"] else "черновики"))
            if r["per_run"] > 1 and not r.get("variants") and "{" not in r["name"]:
                lines.append("   ↳ все названия одинаковые — так и задумано? Для нумерации добавьте {n} в название.")
        return lines

    async def apply(self, ctx: UserContext, connection_id: int, rules: list[dict]) -> list[str]:
        """Создаёт/обновляет задачи по меткам. Возвращает строки результата. Само выставление — в run_due."""
        self.check_access(ctx, rules)
        now = self.repo.clock()
        existing = {
            (int(t.settings.get("connection_id") or 0), str(t.settings.get("rule_key") or "")): t
            for t in await asyncio.to_thread(ctx.scope.list_tasks) if t.task_type == TASK_TYPE
        }
        out = []
        for rule in rules:
            if not rule["enabled"]:
                continue
            ref = await asyncio.to_thread(self.secrets.put, ctx.user_id, json.dumps(rule, ensure_ascii=False,
                                                                                    separators=(",", ":")))
            sched = initial_schedule(rule, now)
            waiting = datetime.fromisoformat(sched["next_run_at"]) > now
            settings = {"rule_key": rule["key"], "rule_ref": ref, "connection_id": int(connection_id),
                        "name": rule["name"][:80], "per_run": rule["per_run"], "price": rule["price"],
                        "publish": bool(rule["publish"]), "keep_in_sale": bool(rule.get("keep_in_sale", False)), **sched, "history": [], "last_error": "",
                        "state": "waiting" if waiting else "active"}
            settings["state_label"] = STATE_LABELS[settings["state"]]
            old = existing.get((int(connection_id), str(rule["key"])))
            if old is not None:
                old_ref = old.settings.get("rule_ref")
                # обновление: расписание начинается заново, но claims товаров прежних запусков НЕ сбрасываются
                settings["history"] = list(old.settings.get("history", []))[-HISTORY_LIMIT:]
                settings["runs_offset"] = int(old.settings.get("runs_offset", 0)) + int(old.settings.get("runs_completed", 0))
                await asyncio.to_thread(ctx.scope.update_task_settings, old.id, settings)
                await asyncio.to_thread(ctx.scope.set_task_enabled, old.id, True)
                if old_ref:
                    await self._drop_secret(ctx, old_ref)
                out.append(f"♻️ {rule['key']}: правило обновлено (задача #{old.id})")
            else:
                task = await asyncio.to_thread(ctx.scope.create_task, TASK_TYPE, settings, True)
                out.append(f"✅ {rule['key']}: правило принято (задача #{task.id})")
            await asyncio.to_thread(ctx.scope.log, "listing_rule_apply", "ok", f"key={rule['key']};per_run={rule['per_run']}")
        return out

    # ───────────── управление ─────────────

    async def _tasks(self, ctx: UserContext) -> list:
        tasks = [t for t in await asyncio.to_thread(ctx.scope.list_tasks) if t.task_type == TASK_TYPE]
        normalized = []
        for task in tasks:
            connection_id = task.settings.get("connection_id")
            if connection_id is None:
                if ctx.scope.connection_id is None or not await asyncio.to_thread(
                        ctx.scope.bind_legacy_task_to_active_connection, task.id):
                    continue
                connection_id = ctx.scope.connection_id
                task = dataclasses.replace(task, settings={**task.settings, "connection_id": int(connection_id)})
            normalized.append(task)
        return normalized

    async def _find(self, ctx: UserContext, key: str):
        """Поиск по ID задачи (без коллизий между аккаунтами) либо по метке, если она уникальна."""
        key = (key or "").strip()
        tasks = await self._tasks(ctx)
        if key.startswith("id_") and key[3:].isdigit():
            task_id = int(key[3:])
            return next((task for task in tasks if task.id == task_id), None)
        matches = [task for task in tasks if str(task.settings.get("rule_key") or "") == key]
        return matches[0] if len(matches) == 1 else None

    async def status(self, ctx: UserContext) -> list:
        return await self._tasks(ctx)

    async def has_active(self, ctx: UserContext, connection_id: int) -> bool:
        """Есть включённое правило на этом подключении (дёшево, без обращения к Playerok)."""
        return any(t.enabled and int(t.settings.get("connection_id", -1)) == int(connection_id)
                   for t in await self._tasks(ctx))

    async def stop(self, ctx: UserContext, key: str) -> bool:
        task = await self._find(ctx, key)
        if task is None:
            return False
        st = dict(task.settings, state="stopped", state_label=STATE_LABELS["stopped"])
        await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
        await asyncio.to_thread(ctx.scope.set_task_enabled, task.id, False)
        await asyncio.to_thread(ctx.scope.log, "listing_rule_stop", "ok", f"key={st.get('rule_key')}")
        return True

    async def resume(self, ctx: UserContext, key: str) -> str:
        task = await self._find(ctx, key)
        if task is None:
            return "Правило не найдено. Список: /rules_status"
        st = dict(task.settings)
        if st.get("state") == "finished":
            return "Правило завершено. Чтобы запустить снова, загрузите файл заново (/rules_template)."
        now = self.repo.clock()
        was_unknown = st.get("state") == "paused_unknown"
        st.update(state="active", state_label=STATE_LABELS["active"], consecutive_failures=0, last_error="")
        if was_unknown:
            # Пользователь проверил карточки на Playerok: прерванный запуск закрывается (его товары НЕ достраиваются
            # и повторно не отправляются), следующий запуск получает новый номер и новые ключи идемпотентности.
            st.update(current_run=None, current_run_at=None, runs_offset=int(st.get("runs_offset", 0)) + 1,
                      next_run_at=iso(now))
        elif _parse(st["next_run_at"]) < now:
            st["next_run_at"] = iso(now)
        await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
        await asyncio.to_thread(ctx.scope.set_task_enabled, task.id, True)
        await asyncio.to_thread(ctx.scope.log, "listing_rule_resume", "ok", f"key={st.get('rule_key')}")
        if was_unknown:
            return ("▶️ Правило возобновлено. Прерванный запуск считается закрытым: недостающие товары из него "
                    "не досоздаются. Следующий запуск — по расписанию.")
        return "▶️ Правило возобновлено."

    async def delete(self, ctx: UserContext, key: str) -> bool:
        task = await self._find(ctx, key)
        if task is None:
            return False
        ref = task.settings.get("rule_ref")
        deleted = await asyncio.to_thread(ctx.scope.delete_task, task.id)
        if not deleted:
            return False
        if ref:
            await self._drop_secret(ctx, ref)
        await asyncio.to_thread(ctx.scope.log, "listing_rule_delete", "ok", f"key={task.settings.get('rule_key')}")
        return True

    async def _drop_secret(self, ctx: UserContext, ref: str) -> None:
        try:
            await asyncio.to_thread(self.secrets.delete, ref, ctx.user_id)
        except Exception:  # noqa: BLE001 — сиротский секрет не должен ломать управление
            log.warning("listing_rule: secret delete failed")

    async def _tell(self, ctx: UserContext, text: str, dedup: str | None = None) -> None:
        if self.notify is None:
            return
        if dedup and not await asyncio.to_thread(ctx.scope.claim_event, "listing_rule_notice", dedup):
            return
        try:
            await self.notify(ctx.telegram_id, text)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            if dedup:
                await asyncio.to_thread(ctx.scope.release_event, "listing_rule_notice", dedup)

    async def _save(self, ctx: UserContext, task, st: dict, *, enabled: bool | None = None) -> None:
        st["state_label"] = STATE_LABELS.get(st.get("state", ""), st.get("state", ""))
        await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
        if enabled is not None:
            await asyncio.to_thread(ctx.scope.set_task_enabled, task.id, enabled)

    # ───────────── исполнение ─────────────

    async def created_last_24h(self, ctx: UserContext) -> int:
        cutoff = self.repo.clock() - timedelta(hours=24)
        total = 0
        for task in await self._tasks(ctx):
            for entry in task.settings.get("history", []):
                try:
                    if _parse(entry["at"]) >= cutoff:
                        total += int(entry.get("created", 0))
                except (KeyError, ValueError, TypeError):
                    continue
        return total

    async def run_due(self, ctx: UserContext, client, connection_id: int, tz: tzinfo = timezone.utc) -> int:
        """Выполняет все наступившие запуски пользователя на этом подключении. Возвращает число запусков."""
        if Feature.EXCEL_IMPORT_LISTING not in ctx.enabled_features:
            return 0
        runs = 0
        for task in await self._tasks(ctx):
            st = dict(task.settings)
            if not task.enabled:
                continue
            task_connection_id = st.get("connection_id")
            if task_connection_id is None:
                continue
            try:
                if int(task_connection_id) != int(connection_id):
                    continue
            except (TypeError, ValueError):
                continue
            if st.get("interval_minutes") and Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
                continue                                    # тариф понижен: расписание не работает, правило сохранено
            now = self.repo.clock()
            try:
                state, why = schedule_state(st, now)
            except (KeyError, ValueError):
                continue
            if state == "finished":
                st.update(state="finished", last_error="")
                await self._save(ctx, task, st, enabled=False)
                await self._tell(ctx, f"✅ Правило «{st.get('rule_key')}» завершено: {why}. "
                                      f"Запусков выполнено: {st.get('runs_completed', 0)}.",
                                 f"finished:{task.id}:{st.get('runs_completed', 0)}")
                continue
            if state != "due":
                if st.get("state") == "waiting":
                    st.update(state="active")
                    await self._save(ctx, task, st)
                continue
            runs += await self._run_task(ctx, client, connection_id, task, st, now, tz)
        return runs

    async def _run_task(self, ctx, client, connection_id, task, st: dict, now: datetime, tz: tzinfo) -> int:
        key = st.get("rule_key", "")
        # Сдвигаем расписание ДО обращения к Playerok: параллельный тик не стартует тот же запуск.
        next_at = advance(st, now)
        st["next_run_at"] = next_at or iso(now + timedelta(minutes=RETRY_MINUTES))
        run_no = st.get("current_run") or (int(st.get("runs_offset", 0)) + int(st.get("runs_completed", 0)) + 1)
        if not st.get("current_run"):
            st.update(current_run=run_no, current_run_at=iso(now))          # момент запуска фиксируется для повторов
        run_at = _parse(st["current_run_at"])
        st["state"] = "active"
        await self._save(ctx, task, st)

        try:
            rule = json.loads(await asyncio.to_thread(self.secrets.get, st["rule_ref"], ctx.user_id))
        except Exception:  # noqa: BLE001
            st.update(state="paused_error", last_error="Тело правила недоступно (SecretStore). Загрузите файл заново.")
            await self._save(ctx, task, st, enabled=False)
            await self._tell(ctx, f"⛔ Правило «{key}» остановлено: {st['last_error']}", f"secret:{task.id}")
            return 0
        try:
            if is_quantity_item(rule.get("source_snapshot")):
                raise ExcelInputError(QUANTITY_ITEM_NOTICE)
            items = expand_rule(rule, run_no=run_no, now=run_at, tz=tz)
        except ExcelInputError as error:
            st.update(state="paused_error", last_error=str(error)[:200])
            await self._save(ctx, task, st, enabled=False)
            await self._tell(ctx, f"⛔ Правило «{key}» остановлено: {error}", f"expand:{task.id}:{run_no}")
            return 0

        limit = day_limit(ctx)
        left = limit - await self.created_last_24h(ctx)
        if left <= 0:
            st.update(state="paused_limit", last_error=f"Суточный лимит {limit} товаров исчерпан; повторю в следующий тик.")
            await self._save(ctx, task, st)
            await self._tell(ctx, f"⏸ «{key}»: суточный лимит {limit} товаров исчерпан, запуск отложен.",
                             f"limit:{task.id}:{now.date()}")
            return 0
        deferred_for_limit = len(items) > left
        batch = items[:left]

        result = await self._create_items(ctx, client, connection_id, rule, batch, task_id=task.id)
        if result.get("deleted"):
            # Правило удалили во время пакетного создания: не продолжать следующие карточки.
            return 1
        created, skipped, failed = result["created"], result["skipped"], result["failed"]
        note = result["note"]
        if deferred_for_limit and not result["halt"]:
            note = (note + "; " if note else "") + f"из-за суточного лимита выполнено {len(batch)} из {len(items)}"
            result["retry"] = True
        st["history"] = (list(st.get("history", [])) + [{"run": run_no, "at": iso(now), "created": created,
                                                        "skipped": skipped, "failed": failed, "note": note[:200]}])[-HISTORY_LIMIT:]
        await asyncio.to_thread(ctx.scope.log, "listing_rule_run", "ok" if not failed and not result["halt"] else "fail",
                                f"key={key};run={run_no};created={created};skipped={skipped};failed={failed}")

        if result["auth"]:
            await self._save(ctx, task, st)
            raise ClientAuthError("auth")                              # переподключение обрабатывает общий механизм
        if result["halt"]:                                              # неясный исход / отказ Playerok → пауза
            st.update(state=result["halt"], last_error=note[:200])
            await self._save(ctx, task, st, enabled=False)
            await self._tell(ctx, f"⛔ Правило «{key}» поставлено на паузу: {note}\n"
                                  "Проверьте карточки на Playerok. Возобновить: /rules_resume " + key,
                             f"halt:{task.id}:{run_no}")
            return 1
        if result["retry"]:
            st["consecutive_failures"] = int(st.get("consecutive_failures", 0)) + (0 if result["rate_limited"] else 1)
            st["last_error"] = note[:200]
            if st["consecutive_failures"] >= MAX_FAILURES:
                st.update(state="paused_error")
                await self._save(ctx, task, st, enabled=False)
                await self._tell(ctx, f"⛔ Правило «{key}» остановлено после {MAX_FAILURES} неудачных попыток подряд: {note}\n"
                                      "Возобновить: /rules_resume " + key, f"fail:{task.id}:{run_no}")
                return 1
            if not next_at:                                             # разовое правило: повтор через RETRY_MINUTES
                st["next_run_at"] = iso(now + timedelta(minutes=RETRY_MINUTES))
            await self._save(ctx, task, st)
            return 1
        # запуск выполнен целиком
        st.update(runs_completed=int(st.get("runs_completed", 0)) + 1, current_run=None, current_run_at=None,
                  consecutive_failures=0, last_error=note[:200] if failed else "")
        if not st.get("interval_minutes"):
            st.update(state="finished")
            await self._save(ctx, task, st, enabled=False)
            await self._tell(ctx, f"✅ «{key}»: создано {created}" + (f", ранее было {skipped}" if skipped else "")
                             + (f". ⚠️ {note}" if failed else "."), f"done:{task.id}:{run_no}")
            return 1
        await self._save(ctx, task, st)
        if failed:
            await self._tell(ctx, f"⚠️ «{key}», запуск {run_no}: создано {created}, предупреждений {failed}. {note}",
                             f"warn:{task.id}:{run_no}")
        return 1

    async def _create_items(self, ctx, client, connection_id: int, rule: dict, items: list[dict],
                            *, task_id: int | None = None) -> dict:
        res = {"created": 0, "skipped": 0, "failed": 0, "note": "", "halt": "", "retry": False,
               "rate_limited": False, "auth": False, "deleted": False}
        publish = bool(rule.get("publish"))
        notes: list[str] = []
        source_snapshot = rule.get("source_snapshot")
        if is_quantity_item(source_snapshot):
            res.update(halt="paused_unknown", note=QUANTITY_ITEM_NOTICE)
            return res
        before = await self._draft_ids(client) if items else None    # снимок черновиков для сверки после сбоя
        for index, item in enumerate(items, start=1):
            if task_id is not None:
                live_task = await asyncio.to_thread(ctx.scope.get_task, task_id)
                if live_task is None or live_task.task_type != TASK_TYPE:
                    res.update(deleted=True, note="Правило удалено; дальнейшие карточки не создавались.")
                    return res
            row_hash = item["_idem"]
            payload = {k: v for k, v in item.items() if not k.startswith("_")}
            name = payload["name"]
            claimed = await asyncio.to_thread(ctx.scope.claim_excel_import_row, connection_id, row_hash,
                                              item["_position"], name)
            if not claimed:
                previous = await asyncio.to_thread(ctx.scope.get_excel_import_row, connection_id, row_hash)
                if previous and previous.get("status") == "created_verified":
                    res["skipped"] += 1                                  # этот товар уже создан раньше — дубль заблокирован
                    continue
                res.update(halt="paused_unknown", note=f"товар №{item['_position']} уже был отправлен, но результат не подтверждён — повторно не отправляю")
                return res
            new_id = ""
            try:
                try:
                    if isinstance(source_snapshot, dict):
                        # Full card snapshot is kept only in the encrypted rule body (SecretStore).
                        # Per-run fields override only editable presentation values; private fields stay in memory.
                        clone = dict(source_snapshot)
                        clone.update(name=name, description=str(payload.get("description") or ""),
                                     price=payload["price"], blockers=[])
                        created = await client.create_recreated_item(clone)
                    else:
                        created = await client.create_item(payload)
                except (ClientNotSent, ClientForbidden):
                    raise
                except ClientTransientError:
                    # Ответ не получен, запись могла пройти: ищем свою карточку среди черновиков, а не паузим вслепую.
                    known = await asyncio.to_thread(ctx.scope.excel_import_known_item_ids, connection_id)
                    adopted = await self._adopt_draft(client, name, payload["price"], known, before)
                    if not adopted:
                        raise                                    # не нашли / неоднозначно → прежняя пауза
                    created = {"id": adopted}
                    await asyncio.to_thread(ctx.scope.log, "listing_rule_adopt", "ok", f"item={adopted}")
                new_id = str((created or {}).get("id") or "")
                if not new_id:
                    await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash, "unknown",
                                            error="Playerok не вернул ID")
                    res.update(halt="paused_unknown", note=f"Playerok не вернул ID для товара №{item['_position']}")
                    return res
                await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash,
                                        "created_unverified", new_item_id=new_id)
                actual = await self._get_item_retry(client, new_id)
                if is_quantity_item(actual):
                    res.update(halt="paused_unknown", note=QUANTITY_ITEM_NOTICE)
                    return res
                try:
                    price_ok = Decimal(str(actual.get("price"))) == Decimal(str(payload["price"]))
                except (InvalidOperation, TypeError, ValueError):
                    price_ok = False
                if not (str(actual.get("status") or "").upper() == "DRAFT" and
                        str(actual.get("name") or "").strip() == name and price_ok):
                    await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash, "unknown",
                                            new_item_id=new_id, error="draft_verification_mismatch")
                    res.update(halt="paused_unknown", note=f"{new_id}: чтение не подтвердило черновик со значениями из правила")
                    return res
                await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash,
                                        "created_verified", new_item_id=new_id)
                res["created"] += 1
            except ClientNotSent:
                await asyncio.to_thread(ctx.scope.release_event, "excel_import_row", f"{connection_id}:{row_hash}")
                await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash, "not_sent",
                                        error="ClientNotSent")
                res.update(retry=True, note=f"запрос не отправлен (сеть); повторю: создано {res['created']} из {len(items)}")
                return res
            except ClientRateLimited:
                if not new_id:                                           # запись не ушла → строку можно безопасно повторить
                    await asyncio.to_thread(ctx.scope.release_event, "excel_import_row", f"{connection_id}:{row_hash}")
                    await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash, "not_sent",
                                            error="rate_limited")
                res.update(retry=True, rate_limited=True, note="Playerok ограничил частоту запросов; продолжу в следующий тик")
                return res
            except ClientAuthError:
                await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash, "unknown",
                                        new_item_id=new_id or None, error="auth")
                res.update(auth=True, note="сессия Playerok отклонена")
                return res
            except ClientValidationError as error:
                await asyncio.to_thread(ctx.scope.release_event, "excel_import_row", f"{connection_id}:{row_hash}")
                await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash, "not_sent",
                                        error="ClientValidationError")
                if isinstance(error, QuantityItemError):
                    res.update(halt="paused_error", note=QUANTITY_ITEM_NOTICE)
                    return res
                res.update(halt="paused_error", note="Playerok отклонил поля карточки (категория, способ получения, опции или данные). "
                                                   "Исправьте правило и загрузите файл заново")
                return res
            except Exception as error:  # noqa: BLE001 — исход неизвестен: claim остаётся, повторной отправки нет
                await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash, "unknown",
                                        new_item_id=new_id or None, error=type(error).__name__)
                res.update(halt="paused_unknown", note=f"результат запроса не подтверждён ({type(error).__name__})"
                                                      + (f"; возможна карточка {new_id}" if new_id else ""))
                return res
            if publish:
                try:
                    warn = await self._publish(client, new_id, payload["price"], keep_in_sale=bool(rule.get("keep_in_sale", False)))
                except ClientAuthError:
                    res.update(auth=True, note="сессия Playerok отклонена при публикации")
                    return res
                if warn:
                    res["failed"] += 1
                    notes.append(f"{new_id}: {warn}")
            if index < len(items):
                await asyncio.sleep(self.pause)
        res["note"] = "; ".join(notes[:3])
        return res

    async def _draft_ids(self, client) -> set[str] | None:
        """Снимок ID черновиков ДО записи. None — не удалось/неполный: сверка после сбоя отключается (останется пауза)."""
        ids: set[str] = set()
        cursor = None
        try:
            for _ in range(DRAFT_SCAN_PAGES):
                page = await client.list_my_items("DRAFT", cursor, 24)
                ids.update(str(i["id"]) for i in page.get("items", []))
                if not page.get("has_next") or not page.get("end_cursor"):
                    return ids
                cursor = page["end_cursor"]
                await asyncio.sleep(self.pause)
        except Exception:  # noqa: BLE001
            return None
        return None

    async def _adopt_draft(self, client, name: str, price: Any, known: set[str], before: set[str] | None) -> str | None:
        """После неподтверждённой записи: ровно один НОВЫЙ черновик с тем же именем и ценой — это наша карточка."""
        if before is None:
            return None
        for delay in (0.0, *RECONCILE_DELAYS):
            if delay:
                await asyncio.sleep(delay)
            matches: set[str] = set()
            try:
                cursor = None
                for _ in range(DRAFT_SCAN_PAGES):
                    page = await client.list_my_items("DRAFT", cursor, 24)
                    matches.update(str(i["id"]) for i in page.get("items", [])
                                   if not is_quantity_item(i) and str(i["id"]) not in known and str(i["id"]) not in before
                                   and str(i.get("name") or "").strip() == name and _same_price(i.get("price"), price))
                    if not page.get("has_next") or not page.get("end_cursor"):
                        break
                    cursor = page["end_cursor"]
            except Exception:  # noqa: BLE001 — чтение не удалось, пробуем ещё раз
                continue
            if len(matches) == 1:
                return matches.pop()
            if len(matches) > 1:
                return None                                      # неоднозначно → пауза
        return None

    @staticmethod
    async def _get_item_retry(client, item_id: str) -> dict:
        for attempt in range(3):                                 # чтение безопасно повторять
            try:
                return await client.get_item(item_id)
            except ClientTransientError:
                if attempt == 2:
                    raise
                await asyncio.sleep(2 * (attempt + 1))

    @staticmethod
    async def _publish(client, item_id: str, price: Any, *, keep_in_sale: bool = False) -> str:
        """'' — опубликовано; иначе причина. Черновик остаётся, дубль невозможен."""
        try:
            free_id = await client.free_priority_status(item_id, price)
            if not free_id:
                return "бесплатный тариф не найден — остался черновиком"
            if keep_in_sale:
                await client.publish_item(item_id, free_id, keep_in_sale=True)
            else:
                await client.publish_item(item_id, free_id)  # совместимость старых mock/адаптеров
            return ""
        except ClientRateLimited:
            return "лимит запросов при публикации — остался черновиком"
        except ClientAuthError:
            raise
        except Exception as error:  # noqa: BLE001
            return f"публикация не подтверждена ({type(error).__name__}) — проверьте карточку"


def _same_price(a: Any, b: Any) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except (InvalidOperation, ValueError):
        return False


def _human_minutes(minutes: int) -> str:
    if minutes % 1440 == 0:
        return f"{minutes // 1440} дн"
    if minutes % 60 == 0:
        return f"{minutes // 60} ч"
    return f"{minutes} мин"
