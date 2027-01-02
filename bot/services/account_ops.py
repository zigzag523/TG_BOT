"""Подключение аккаунта Playerok, переключение и отключение (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from bot.login_flow import (CONNECT_MAX_FAILURES, CONNECT_WINDOW, LOGIN_TTL,
                            LoginState as _Login)
from bot.replies import GENERIC_ERROR, Reply
from bot.safe_errors import (connect_error_reply as _connect_error_reply,
                             log_connect_failure as _log_connect_failure)
from bot.version import BOT_VERSION
from core.connections import (ClientAuthError, ClientForbidden, ClientValidationError, ClientRateLimited, ClientTransientError,
                              ConnectionNotFound)
from core.permissions import AccessDenied, Feature
from database.models import Plan
from database.repository import (ConnectionConflictError, ConnectionLimitError, account_label,
                                 iso, parse_iso)

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class AccountOpsMixin:
    async def miniapp_key_lifecycle(self, telegram_id: int, connection_id: int, payload: dict | None = None) -> dict:
        """Manual advisory date only, no API key introspection, auth or rotation."""
        from datetime import date
        import re
        from modules.statistics import _timezone_for
        if type(connection_id) is not int or not 1 <= connection_id < 2**63:
            raise ValueError("invalid_connection_id")
        if payload is not None:
            if not isinstance(payload, dict) or set(payload) != {"generation","revision","mode","expiry_date"}:
                raise ValueError("invalid_key_lifecycle")
            token, revision, mode, expiry = (payload[key] for key in ("generation","revision","mode","expiry_date"))
            if (not isinstance(token,str) or not re.fullmatch(r"[a-f0-9]{64}",token)
                    or type(revision) is not int or not 0 <= revision < 2**31
                    or mode not in ("unknown","date","no_expiry")):
                raise ValueError("invalid_key_lifecycle")
            if mode == "date":
                if not isinstance(expiry,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",expiry):
                    raise ValueError("invalid_expiry_date")
                day=date.fromisoformat(expiry)
                if not 2000 <= day.year <= 2100:
                    raise ValueError("invalid_expiry_date")
            elif expiry is not None:
                raise ValueError("invalid_expiry_date")

        def binding():
            ctx=self.perms.authorize(telegram_id,Feature.ITEMS_LIST,audit=False)
            if ctx.team_role is not None or ctx.scope.connection_id != connection_id or ctx.plan is None:
                raise AccessDenied("key_lifecycle_scope_changed","Выберите собственный проверенный магазин.")
            return ctx, (ctx.user_id,ctx.telegram_id,ctx.plan.value,ctx.is_owner,connection_id)

        def read_or_write():
            ctx, initial=binding()
            args=(ctx.telegram_id,ctx.plan.value,ctx.is_owner,self.config.license_pepper)
            if payload is None:
                record=ctx.scope.key_lifecycle_read(*args)
            else:
                record=ctx.scope.key_lifecycle_set(*args,generation=token,revision=revision,mode=mode,expiry_date=expiry)
            # Confirm that scope and credential generation did not change since
            # the transactional snapshot or the explicit manual edit.
            current, latest=binding()
            verified=current.scope.key_lifecycle_read(*args)
            if latest != initial or verified["generation"] != record["generation"]:
                raise AccessDenied("key_lifecycle_scope_changed","Магазин или ключ изменились. Обновите данные.")
            if payload is not None and verified["revision"] != record["revision"]:
                raise ValueError("stale_key_lifecycle")
            record=verified
            tz,tz_name=_timezone_for(current.scope)
            today=self.repo.clock().astimezone(tz).date()
            days=(date.fromisoformat(record["expiry_date"])-today).days if record["mode"]=="date" else None
            return {**record,"connection_id":connection_id,"source":"seller_note" if record["recorded_at"] else "unknown",
                    "days_remaining":days,"as_of_date":today.isoformat(),"timezone":str(tz_name)[:64],
                    "actual_expiry_verified":False}
        return await asyncio.to_thread(read_or_write)

    def _miniapp_onboarding_readiness(self, telegram_id: int, ctx) -> dict | None:
        """First-value checklist from local evidence; never a live auth or policy check."""
        def own_scope(candidate, connection_id):
            return (getattr(candidate, "team_role", None) is None
                    and getattr(candidate, "telegram_id", None) == telegram_id
                    and getattr(candidate, "user_id", None) == getattr(ctx, "user_id", None)
                    and getattr(candidate.scope, "user_id", None) == getattr(ctx, "user_id", None)
                    and getattr(candidate.scope, "connection_id", None) == connection_id)

        connection_id = getattr(ctx.scope, "connection_id", None)
        if not own_scope(ctx, connection_id):
            return None
        if connection_id is not None and (type(connection_id) is not int or connection_id <= 0):
            return None

        def connection_state():
            if connection_id is None:
                rows = ctx.scope.list_connections(include_disabled=True)
                state = ("missing" if not rows else "disabled"
                         if all(row.status == "disabled" for row in rows) else "unknown")
                return None, state
            row = ctx.scope.get_connection(connection_id)
            if row is None or row.id != connection_id or row.user_id != ctx.user_id:
                return None, "unknown"
            if row.status == "active":
                state = ("recorded" if row.credentials_ref and (row.playerok_account_id or "").strip()
                         else "unverified")
            else:
                state = row.status if row.status in {"pending", "auth_failed", "error", "disabled"} else "unknown"
            return row, state

        try:
            row, connection = connection_state()
            try:
                catalog_ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST, audit=False)
            except AccessDenied as error:
                access = ("no_subscription" if error.code == "no_subscription" else "disabled"
                          if error.code in {"feature_disabled", "feature_not_enabled", "plan_too_low"} else "unknown")
                catalog_ctx = None
            else:
                access = "allowed" if own_scope(catalog_ctx, connection_id) else "unknown"

            snapshot = "unknown"
            if connection == "recorded" and access == "allowed":
                batch = catalog_ctx.scope.latest_metric_totals()
                # Presence of an observed batch is not proof of full or current catalog coverage.
                if isinstance(batch, dict) and type(batch.get("items")) is int and batch["items"] > 0:
                    try:
                        observed = datetime.fromisoformat(batch["collected_at"])
                        if observed.tzinfo is not None and observed <= self.repo.clock():
                            snapshot = "observed"
                    except (KeyError, TypeError, ValueError, OverflowError):
                        pass

            current = self.perms.authorize_basic(telegram_id)
            if (not own_scope(current, connection_id)
                    or current.plan != ctx.plan or current.enabled_features != ctx.enabled_features
                    or connection_state() != (row, connection)):
                return None
            if access == "allowed":
                current_catalog = self.perms.authorize(telegram_id, Feature.ITEMS_LIST, audit=False)
                if not own_scope(current_catalog, connection_id):
                    return None
            return {"version": 1, "connection_id": connection_id, "connection": connection,
                    "catalog_access": access, "first_snapshot": snapshot}
        except AccessDenied:
            return None
        except Exception as error:  # optional checklist cannot break the existing dashboard
            log.warning("onboarding readiness: %s", type(error).__name__)
            return None

    def _miniapp_subscription_timeline(self, telegram_id: int, ctx, subscription, now) -> dict | None:
        """Seller-owner only: persisted intervals, not a promise of renewal or future rights."""
        def personal(candidate):
            return (getattr(candidate, "team_role", None) is None
                    and getattr(candidate, "telegram_id", None) == telegram_id
                    and getattr(candidate, "user_id", None) == getattr(ctx, "user_id", None)
                    and getattr(candidate.scope, "user_id", None) == getattr(ctx, "user_id", None))

        if not personal(ctx):
            return None
        as_of = iso(now)
        empty = {"version": 1, "source": "local_subscription_records", "as_of": as_of,
                 "state": "unknown", "current": None, "queued": [], "has_more": False}

        def period(row):
            plan = Plan(row["plan"])
            start, end = parse_iso(row["starts_at"]), parse_iso(row["expires_at"])
            if (start >= end or iso(start) != row["starts_at"] or iso(end) != row["expires_at"]):
                raise ValueError("invalid_subscription_interval")
            return {"plan": plan.value, "starts_at": iso(start), "expires_at": iso(end)}

        try:
            if ctx.is_owner:
                result = {**empty, "state": "owner"}
            else:
                snapshot = ctx.scope.subscription_schedule(as_of)
                try:
                    current = [period(row) for row in snapshot["current"]]
                    queued = [period(row) for row in snapshot["queued"]]
                except (KeyError, TypeError, ValueError, OverflowError):
                    result = empty
                else:
                    recorded = ({"plan": subscription.plan.value, "starts_at": subscription.starts_at,
                                 "expires_at": subscription.expires_at} if subscription else None)
                    # Never assign contradictory records to a timeline or infer a continuous period.
                    intervals = current + queued
                    if (len(current) > 1 or (current[0] if current else None) != recorded
                            or ctx.plan != (subscription.plan if subscription else None)
                            or any(left["expires_at"] > right["starts_at"]
                                   for left, right in zip(intervals, intervals[1:]))):
                        result = empty
                    else:
                        result = {**empty, "state": "active" if current else "none",
                                  "current": current[0] if current else None,
                                  "queued": queued, "has_more": snapshot["has_more"]}
            latest = self.perms.authorize_basic(telegram_id)
            if (not personal(latest) or latest.is_owner != ctx.is_owner or latest.plan != ctx.plan
                    or latest.enabled_features != ctx.enabled_features
                    or (not ctx.is_owner and latest.scope.current_subscription() != subscription)):
                return None
            return result
        except AccessDenied:
            return None
        except Exception as error:  # optional projection: fail closed on invalid local state
            log.warning("subscription timeline: %s", type(error).__name__)
            return None

    def _account_owner_ctx(self, telegram_id: int):
        """Global connection state belongs to the actual shop owner, not a team role."""
        ctx = self._ctx(telegram_id)
        if ctx.team_role is not None:
            raise AccessDenied("team_role_restricted", "Управление подключениями доступно только владельцу магазина.")
        return ctx

    def accounts(self, telegram_id: int) -> Reply:
        """/accounts: список аккаунтов, выбор активного, добавление и отключение."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        rows = ctx.scope.list_connections()
        if not rows:
            suffix = "\nПодключить: /connect" if ctx.team_role is None else ""
            return Reply("🔗 Аккаунты Playerok не подключены." + suffix)
        limit = self._conn_limit(ctx)
        active = self._active_conn(ctx)
        can_manage = ctx.team_role is None
        lines = [f"🔗 Аккаунты Playerok ({len(rows)} из {limit})" if can_manage else "🔗 Выбранный владельцем магазин", "━━━━━━━━━━━━━━━━━━"]
        menu: list[tuple[str, str]] = []
        for index, row in enumerate(rows, 1):
            label = account_label(row, index)
            is_active = active is not None and row.id == active.id
            if not can_manage and not is_active:
                continue
            lines.append(f"{'✅' if is_active else '▫️'} {label} — {self._CONN_NAMES.get(row.status, row.status)}")
            if can_manage and not is_active:
                menu.append((f"➡️ Сделать активным: {label}", f"m:acc:switch:{row.id}"))
            if can_manage:
                menu.append((f"⛔ Отключить: {label}", f"m:acc:off:{row.id}"))
        if can_manage and len(rows) < limit:
            menu.append(("➕ Добавить аккаунт", "m:conn:connect:"))
        lines.append("\nАктивный аккаунт используется в статистике, прибыли, товарах и остальных командах. "
                     "Уведомления приходят со всех аккаунтов с пометкой.")
        if not can_manage:
            lines.append("\nРежим просмотра: управлять подключениями может только владелец магазина.")
        return Reply("\n".join(lines), tuple(menu))
    def account_switch(self, telegram_id: int, raw: str) -> Reply:
        try:
            ctx = self._account_owner_ctx(telegram_id)
            connection_id = int(raw)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError):
            return self.accounts(telegram_id)
        if ctx.scope.set_active_connection(connection_id):       # чужой/отключённый номер не принимается
            ctx.scope.log("account_switch", "ok")
        return self.accounts(telegram_id)
    def account_off_ask(self, telegram_id: int, raw: str) -> Reply:
        try:
            ctx = self._account_owner_ctx(telegram_id)
            conn = ctx.scope.get_connection(int(raw))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError):
            conn = None
        if conn is None or conn.status == "disabled":
            return self.accounts(telegram_id)
        index = next((i for i, r in enumerate(ctx.scope.list_connections(), 1) if r.id == conn.id), 0)
        return Reply(f"⛔ Отключить {account_label(conn, index)}?\nСохранённый доступ будет удалён, "
                     "автоматизации и уведомления по этому аккаунту остановятся. Данные сделок сохранятся.",
                     (("✅ Да, отключить", f"m:acc:off_ok:{conn.id}"), ("↩️ Нет", "m:acc:list:")))
    async def account_off(self, telegram_id: int, raw: str) -> Reply:
        try:
            ctx = self._account_owner_ctx(telegram_id)
            conn = ctx.scope.get_connection(int(raw))
            if conn is not None and conn.status != "disabled":
                if self.listeners is not None:
                    await self.listeners.stop_connection(conn.id)
                await self.connections.disconnect(ctx, conn.id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError, ConnectionNotFound):
            pass
        except Exception as error:   # noqa: BLE001
            log.error("account_off: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        return self.accounts(telegram_id)
    async def miniapp_check_playerok_connection(self, telegram_id: int) -> dict:
        """Явная read-only проверка активного аккаунта через ConnectionManager.check()."""
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.ITEMS_LIST)
        active = await asyncio.to_thread(self._active_conn, ctx)
        if active is None:
            return {"ok": False, "code": "connection_missing", "message": "Аккаунт Playerok не подключён."}
        import time as _time
        started = _time.monotonic()
        try:
            ok = await self.connections.check(ctx, int(active.id))
            code = "ok" if ok else "playerok_unavailable"
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 — не раскрываем сообщения SDK/секреты
            ok, code = False, type(error).__name__[:48]
        elapsed_ms = max(0, int((_time.monotonic() - started) * 1000))
        result = {
            "ok": bool(ok), "code": code, "connection_id": int(active.id),
            "latency_ms": elapsed_ms, "checked_at": iso(self.repo.clock()),
            "message": "Playerok отвечает на проверочный запрос." if ok else "Проверка не пройдена. Проверьте подключение и авторизацию в Telegram-боте.",
        }
        await asyncio.to_thread(ctx.scope.log, "miniapp_connection_check", "ok" if ok else "fail", code)
        return result
    def miniapp_switch_connection(self, telegram_id: int, connection_id: int) -> dict:
        """Переключает только собственный аккаунт; секреты подключения никогда не возвращаются."""
        if isinstance(connection_id, bool) or int(connection_id) <= 0:
            raise ValueError("invalid_connection_id")
        ctx = self._account_owner_ctx(telegram_id)
        connection = ctx.scope.get_connection(int(connection_id))
        if connection is None or connection.status == "disabled":
            raise ValueError("connection_not_available")
        if not ctx.scope.set_active_connection(int(connection_id)):
            raise ValueError("connection_not_available")
        ctx.scope.log("miniapp_connection_switch", "ok", f"connection={int(connection_id)}")
        return {"active_connection_id": int(connection_id), "status": connection.status,
                "message": "Активный аккаунт Playerok переключён."}
    def connections_info(self, telegram_id: int) -> Reply:
        try:
            ctx = self._ctx(telegram_id)
            self.perms.authorize(telegram_id, Feature.ITEMS_LIST)    # подключение нужно любому тарифу
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        names = {"pending": "ожидает подключения", "active": "подключён", "auth_failed": "доступ отклонён Playerok",
                 "error": "ошибка подключения"}
        rows = ctx.scope.list_connections()
        if not rows:
            suffix = "" if ctx.team_role is not None else "\nСпособ передачи доступа ещё настраивается владельцем сервиса."
            return Reply("🔗 Аккаунт Playerok не подключён." + suffix)
        if len(rows) > 1:
            return self.accounts(telegram_id)
        suffix = "" if ctx.team_role is not None else "\nОтключить: /disconnect"
        return Reply("🔗 Аккаунт Playerok: " + names.get(rows[0].status, rows[0].status) + "." + suffix)
    def _connect_context(self, telegram_id: int):
        ctx = self._account_owner_ctx(telegram_id)
        try:
            self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
        except AccessDenied as error:
            if error.code != "no_subscription" or not (self.config.trial_days > 0 and ctx.scope.trial_eligible()):
                raise
        return ctx

    def connect_begin(self, telegram_id: int, *, replace_active: bool = False) -> Reply:
        try:
            ctx = self._connect_context(telegram_id)
            rows = ctx.scope.list_connections()
            active = self._active_conn(ctx)
            target = active if replace_active else None
            if not target:
                failed = [r for r in rows if r.status == "auth_failed"]
                target = active if active in failed else next(iter(failed), None)
            if not target and len(rows) >= self._conn_limit(ctx):
                return Reply("Достигнут лимит аккаунтов. Для замены ключа активного аккаунта — /reauth.")
            self._login[telegram_id] = _Login(self.repo.clock() + LOGIN_TTL, target.id if target else None)
            action = f"Заменить ключ подключения №{target.id}" if target else "Добавить аккаунт"
            return Reply(f"{action}. Откройте Mini App → Аккаунт → API-ключ Playerok. "
                         "Если панель недоступна, отправьте ключ plk_… в этот личный чат. "
                         "Я попробую удалить сообщение. Отмена /cancel. Ожидание 10 минут.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    def connect_status(self, telegram_id: int) -> Reply:
        try:
            current = self._active_conn(self._ctx(telegram_id))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        now = "жду API-ключ" if self.awaiting_input(telegram_id) else "ввода не жду"
        return Reply(f"Версия бота: {BOT_VERSION}\nPlayerok: {current.status if current else 'нет'}\nСейчас: {now}")

    async def _end_login(self, telegram_id: int) -> None:
        self._login.pop(telegram_id, None)

    async def connect_input(self, telegram_id: int, text: str) -> Reply:
        if not self.awaiting_input(telegram_id):
            return Reply("Сначала отправьте /connect.", delete_source=True)
        state = self._login.pop(telegram_id)
        try:
            return await self.submit_playerok_key(telegram_id, text, state.reauth_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}", delete_source=True)

    async def submit_playerok_key(self, telegram_id: int, text: str, target: int | None) -> Reply:
        from playerok.auth import api_key_from_secret

        ctx = self._connect_context(telegram_id)
        self._login.pop(telegram_id, None)
        since = self.repo.clock() - CONNECT_WINDOW
        if self.repo.count_recent(ctx.user_id, "connect_submit", "fail", since) >= CONNECT_MAX_FAILURES:
            return Reply("🔒 Слишком много неудачных попыток. Повторите позже.", delete_source=True)
        if target is None and len(ctx.scope.list_connections()) >= self._conn_limit(ctx):
            return Reply("Достигнут лимит аккаунтов. Выберите замену ключа.", delete_source=True)
        connection_id = None
        problem = None
        try:
            key = api_key_from_secret(text.strip())
            connection_id = await self.connections.verify_and_save(ctx, key, target)
            if target is None:
                await self.connections.connect(ctx, connection_id)
        except ClientValidationError:
            problem = "❌ Аккаунт не совпадает с выбранным подключением. Проверьте ключ."
        except ClientAuthError:
            problem = "❌ Нужен действующий API-ключ Playerok (plk_…). Повторите /connect."
        except ClientForbidden:
            problem = "🚫 Playerok запретил доступ. Проверьте разрешения API-ключа."
        except ClientRateLimited:
            problem = "⚠️ Лимит запросов Playerok. Повторите позже."
        except (ClientTransientError, asyncio.TimeoutError):
            problem = "⚠️ Нет ответа от Playerok. Проверьте сеть и повторите позже."
        except ConnectionLimitError:
            problem = "Достигнут лимит аккаунтов."
        except ConnectionConflictError:
            problem = "Этот аккаунт Playerok уже подключён."
        except ConnectionNotFound:
            problem = "Подключение не найдено или изменилось. Обновите список."
        except AccessDenied:
            problem = "🚫 Нет доступа или пробный период уже использован."
        except Exception as error:
            _log_connect_failure("verify_key", error)
            problem = GENERIC_ERROR

        if problem:
            ctx.scope.log("connect_submit", "fail", "rejected")
            if target is None and connection_id is not None:
                await self.connections.disconnect(ctx, connection_id)
            return Reply(problem, delete_source=True)

        try:
            if not ctx.scope.set_active_connection(connection_id):
                raise RuntimeError("set_active_connection returned false")
        except Exception as error:
            _log_connect_failure("set_active_connection", error)
            if target is None:
                await self.connections.disconnect(ctx, connection_id)
            return _connect_error_reply("set_active_connection", error)


        try:
            ctx.scope.log("connect_submit", "ok")
        except Exception as error:  # noqa: BLE001 — аудит не должен менять результат успешного входа
            _log_connect_failure("audit_success", error)

        listener_warning = ""
        if self.listeners is not None:
            try:
                if target is not None:
                    await self.listeners.stop_connection(target)
                await self.listeners.start(ctx, connection_id)
            except Exception as error:  # noqa: BLE001 — клиент уже валиден и сохранён; не откатываем вход из-за listener
                _log_connect_failure("start_listener", error)
                listener_warning = " Слушатель событий не запустился автоматически; бот попробует восстановить его при следующем обращении."

        try:
            extra = " Он выбран активным; переключение: /accounts." if len(ctx.scope.list_connections()) > 1 else ""
        except Exception as error:  # noqa: BLE001 — не отменяем уже сохранённое подключение из-за экрана списка
            _log_connect_failure("list_connections_after_success", error)
            extra = " Переключить аккаунт можно через /accounts."
        log.info("Playerok connect stage=completed user_id=%s connection_id=%s", ctx.user_id, connection_id)
        return Reply("✅ Аккаунт Playerok подключён. Доступ сохранён в зашифрованном виде." + extra + listener_warning,
                     delete_source=True)
    async def disconnect(self, telegram_id: int) -> Reply:
        try:
            ctx = self._account_owner_ctx(telegram_id)
            current = self._active_conn(ctx)
            if current is None:
                return Reply("У вас нет подключённого аккаунта Playerok.")
            if self.listeners is not None:
                await self.listeners.stop_connection(current.id)
            await self.connections.disconnect(ctx, current.id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except ConnectionNotFound:
            return Reply("У вас нет подключённого аккаунта Playerok.")
        except Exception as error:   # noqa: BLE001
            log.error("disconnect: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        left = len(self.repo.scope(ctx.user_id).list_connections())
        return Reply("✅ Активный аккаунт Playerok отключён, сохранённый доступ удалён."
                     + (" Остальные аккаунты продолжают работать: /accounts." if left else ""))
