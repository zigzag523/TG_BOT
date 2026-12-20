"""Подключение аккаунта Playerok, переключение и отключение (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Пароль не сохраняется, OTP живёт только в памяти, в логи и чат попадают лишь безопасные
коды диагностики (`bot.safe_errors`). Ошибки 401/403/429 не маскируются под успех.
"""
from __future__ import annotations

import asyncio
import logging

from bot.login_flow import (CONNECT_MAX_FAILURES, CONNECT_WINDOW, LOGIN_TTL,
                            LoginState as _Login, schedule_close as _schedule_close)
from bot.replies import GENERIC_ERROR, Reply
from bot.safe_errors import (connect_error_reply as _connect_error_reply,
                             log_connect_failure as _log_connect_failure)
from bot.version import BOT_VERSION
from core.connections import (ClientAuthError, ClientRateLimited, ClientTransientError,
                              ConnectionNotFound)
from core.permissions import AccessDenied, Feature
from database.repository import (ConnectionConflictError, ConnectionLimitError, account_label,
                                 iso)

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class AccountOpsMixin:
    def accounts(self, telegram_id: int) -> Reply:
        """/accounts: список аккаунтов, выбор активного, добавление и отключение."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        rows = ctx.scope.list_connections()
        if not rows:
            suffix = "\nПодключить: /connect" if ctx.team_role in (None, "operator") else ""
            return Reply("🔗 Аккаунты Playerok не подключены." + suffix)
        limit = self._conn_limit(ctx)
        active = self._active_conn(ctx)
        can_manage = ctx.team_role in (None, "operator")
        lines = [f"🔗 Аккаунты Playerok ({len(rows)} из {limit})", "━━━━━━━━━━━━━━━━━━"]
        menu: list[tuple[str, str]] = []
        for index, row in enumerate(rows, 1):
            label = account_label(row, index)
            is_active = active is not None and row.id == active.id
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
            lines.append("\nРежим просмотра: управлять подключениями может владелец магазина или оператор.")
        return Reply("\n".join(lines), tuple(menu))
    def account_switch(self, telegram_id: int, raw: str) -> Reply:
        try:
            ctx = self._team_operator_ctx(telegram_id)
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
            ctx = self._team_operator_ctx(telegram_id)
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
            ctx = self._team_operator_ctx(telegram_id)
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
        ctx = self._team_operator_ctx(telegram_id)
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
            suffix = "" if ctx.team_role not in (None, "operator") else "\nСпособ передачи доступа ещё настраивается владельцем сервиса."
            return Reply("🔗 Аккаунт Playerok не подключён." + suffix)
        if len(rows) > 1:
            return self.accounts(telegram_id)
        suffix = "" if ctx.team_role not in (None, "operator") else "\nОтключить: /disconnect"
        return Reply("🔗 Аккаунт Playerok: " + names.get(rows[0].status, rows[0].status) + "." + suffix)
    def connect_begin(self, telegram_id: int) -> Reply:
        stage = "authorize_user"
        log.info("Playerok connect_begin stage=start telegram_id=%s auth_flow=SDK-0.3.0-auth_service", telegram_id)
        try:
            ctx = self._team_operator_ctx(telegram_id)
            try:
                self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
            except AccessDenied:
                # Без подписки вход разрешён только при ещё доступном пробном периоде.
                if not (self.config.trial_days > 0 and ctx.scope.trial_eligible()):
                    raise
            stage = "load_accounts"
            if self.auth is None:
                return Reply("Подключение аккаунта сейчас недоступно.")
            reauth_id = None
            rows = ctx.scope.list_connections()
            failed = [r for r in rows if r.status == "auth_failed"]
            if failed:
                reauth_id = next((r.id for r in failed if r.id == ctx.scope.connection_id), failed[0].id)
            elif len(rows) >= self._conn_limit(ctx):
                return Reply(f"Достигнут лимит аккаунтов на вашем тарифе: {self._conn_limit(ctx)}. "
                             "Отключить лишний: /accounts.")
            stage = "replace_login_state"
            old = self._login.pop(telegram_id, None)
            if old:
                _schedule_close(old.session)
            self._login[telegram_id] = _Login("email", self.repo.clock() + LOGIN_TTL, reauth_id=reauth_id)
            log.info("Playerok connect_begin stage=email_wait user_id=%s: жду email", ctx.user_id)
            log.info("Playerok connect_begin stage=ready user_id=%s reauth=%s accounts=%s limit=%s",
                     ctx.user_id, bool(reauth_id), len(rows), self._conn_limit(ctx))
            intro = "🔄 Playerok отклонил сохранённый доступ к вашему аккаунту. Войдите заново.\n\n" if reauth_id else ""
            return Reply(intro + "🔗 Подключение аккаунта Playerok\n\n"
                         "1) Отправьте email, на который зарегистрирован ваш аккаунт Playerok.\n"
                         "2) Playerok пришлёт на него код — отправьте код мне.\n\n"
                         "• Сообщения с email и кодом я сразу удаляю из чата.\n"
                         "• Пароль не нужен. Код никому больше не сообщайте.\n"
                         "• Если включена двухфакторная защита, понадобится код из приложения-аутентификатора.\n"
                         "• Я сохраню только доступ к аккаунту, в зашифрованном виде; стереть его можно командой /disconnect.\n"
                         "• Отмена: /cancel. Ожидание — 10 минут.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:  # noqa: BLE001
            _log_connect_failure(stage, error)
            return _connect_error_reply(stage, error)
    def connect_status(self, telegram_id: int) -> Reply:
        """/connect_status: версия бота и на каком шаге подключения находится пользователь."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        state = self._login.get(telegram_id) if self.awaiting_input(telegram_id) else None
        steps = {"email": "жду ваш email", "code": "жду код из письма", "twofactor": "жду код аутентификатора"}
        left = max(0, int((state.expires - self.repo.clock()).total_seconds() // 60)) if state else 0
        now = f"{steps.get(state.step, state.step)} (ещё ~{left} мин)" if state else "ввода не жду"
        current = self._active_conn(ctx)
        return Reply(f"ℹ️ Версия бота: {BOT_VERSION}\nПодключение Playerok: {current.status if current else 'нет'}\nСейчас: {now}")
    async def _end_login(self, telegram_id: int) -> None:
        state = self._login.pop(telegram_id, None)
        if state and state.session is not None:
            await state.session.close()
    async def connect_input(self, telegram_id: int, text: str) -> Reply:
        """Email/OTP. Весь путь входа находится под единым безопасным обработчиком исключений."""
        stage = "state"
        try:
            if not self.awaiting_input(telegram_id):
                return Reply("Сначала отправьте /connect.", delete_source=True)
            state, text = self._login[telegram_id], (text or "").strip()
            stage = "authorize_user"
            ctx = self._team_operator_ctx(telegram_id)
            self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
            stage = "rate_limit_check"
            since = self.repo.clock() - CONNECT_WINDOW
            if self.repo.count_recent(ctx.user_id, "connect_submit", "fail", since) >= CONNECT_MAX_FAILURES:
                await self._end_login(telegram_id)
                return Reply("🔒 Слишком много неудачных попыток. Повторите позже.", delete_source=True)
            stage = f"step_{state.step}"
            log.info("Playerok connect_input stage=%s user_id=%s", state.step, ctx.user_id)
            if state.step == "email":
                return await self._step_email(ctx, state, telegram_id, text, since)
            if state.step == "twofactor":
                return await self._step_twofactor(ctx, state, telegram_id, text)
            return await self._step_code(ctx, state, telegram_id, text)
        except AccessDenied as error:
            try:
                await self._end_login(telegram_id)
            except Exception as cleanup_error:  # noqa: BLE001
                _log_connect_failure("access_denied_cleanup", cleanup_error)
            return Reply(f"🚫 {error}", delete_source=True)
        except Exception as error:  # noqa: BLE001 — исключение не содержит email/OTP в логах
            _log_connect_failure(stage, error)
            try:
                await self._end_login(telegram_id)
            except Exception as cleanup_error:  # noqa: BLE001
                _log_connect_failure("login_cleanup", cleanup_error)
            return _connect_error_reply(stage, error)
    async def _complete_login(self, ctx, state: _Login, telegram_id: int, token: str) -> Reply:
        await self._end_login(telegram_id)            # сессию входа закрываем сразу
        if state.reauth_id is not None:               # повторный вход: старое (отклонённое) подключение заменяем
            try:
                if self.listeners is not None:
                    await self.listeners.stop_connection(state.reauth_id)
                await self.connections.disconnect(ctx, state.reauth_id)
            except Exception as error:   # noqa: BLE001
                log.error("reauth_disconnect: %s", type(error).__name__)
        return await self._finish_connect(ctx, token)
    async def _finish_connect(self, ctx, token: str) -> Reply:
        connection_id: int | None = None
        try:
            log.info("Playerok connect stage=save_secret user_id=%s", ctx.user_id)
            connection_id = await self.connections.add_connection_async(ctx, token)
            log.info("Playerok connect stage=validate_account user_id=%s connection_id=%s",
                     ctx.user_id, connection_id)
        except ConnectionLimitError:
            return Reply("Достигнут лимит аккаунтов на вашем тарифе. Отключить лишний: /accounts.", delete_source=True)
        except Exception as error:  # noqa: BLE001 — включая SecretStore и SQLite
            _log_connect_failure("save_secret_or_connection_row", error)
            return _connect_error_reply("save_secret", error)

        problem = None
        try:
            await self.connections.connect(ctx, connection_id)
            log.info("Playerok connect stage=validated user_id=%s connection_id=%s",
                     ctx.user_id, connection_id)
        except AccessDenied:
            problem = "🚫 Для подключения требуется действующая подписка. Пробный период для этого профиля Playerok уже использован."
        except ClientAuthError as error:
            log.warning("Playerok connect stage=auth_rejected connection_id=%s exception=%s",
                        connection_id, type(error).__name__)
            problem = "❌ Playerok не принял полученный доступ. Повторите /connect."
        except ConnectionConflictError as error:
            log.warning("Playerok connect stage=account_conflict connection_id=%s exception=%s",
                        connection_id, type(error).__name__)
            problem = "❌ Этот аккаунт Playerok уже подключён другим пользователем."
        except (ClientTransientError, ClientRateLimited) as error:
            log.warning("Playerok connect stage=api_unavailable connection_id=%s exception=%s",
                        connection_id, type(error).__name__)
            problem = "⚠️ Не удалось проверить подключение (Playerok не ответил). Повторите /connect позже."
        except Exception as error:  # noqa: BLE001
            _log_connect_failure("validate_account", error)
            problem = _connect_error_reply("validate_account", error).text

        if problem:
            try:
                ctx.scope.log("connect_submit", "fail", "rejected")
            except Exception as error:  # noqa: BLE001
                _log_connect_failure("audit_failed_connection", error)
            try:
                await self.connections.disconnect(ctx, connection_id)
            except Exception as error:  # noqa: BLE001
                _log_connect_failure("cleanup_failed_connection", error)
            return Reply(problem, delete_source=True)

        try:
            if not ctx.scope.set_active_connection(connection_id):
                raise RuntimeError("set_active_connection returned false")
        except Exception as error:  # noqa: BLE001
            _log_connect_failure("set_active_connection", error)
            try:
                await self.connections.disconnect(ctx, connection_id)
            except Exception as cleanup_error:  # noqa: BLE001
                _log_connect_failure("cleanup_after_activation_failure", cleanup_error)
            return _connect_error_reply("set_active_connection", error)

        try:
            ctx.scope.log("connect_submit", "ok")
        except Exception as error:  # noqa: BLE001 — аудит не должен менять результат успешного входа
            _log_connect_failure("audit_success", error)

        listener_warning = ""
        if self.listeners is not None:
            try:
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
            ctx = self._team_operator_ctx(telegram_id)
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
