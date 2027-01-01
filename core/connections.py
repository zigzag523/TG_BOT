"""Менеджер подключений Playerok.

ВАЖНО: здесь нет способа ПОЛУЧИТЬ учётные данные пользователя. У Playerok нет официального
API/OAuth (см. вывод аудита), поэтому способ получения доступа ещё не выбран владельцем.
Менеджер работает только со ссылкой на секрет (encrypted_credentials_reference), а сам секрет
берёт из SecretStore. Реальный клиент подставляется через ClientFactory.

Каждый вызов принимает UserContext и проверяет принадлежность подключения этому пользователю
через UserScope (SQL с user_id) — чужое подключение найти нельзя, даже зная его номер.
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Protocol

from config import Config
from database.repository import ConnectionConflictError, Repository

from .permissions import AccessDenied, PermissionService, UserContext
from .secret_store import SecretCorrupted, SecretNotFound, SecretStoreError


class ClientError(Exception): ...
class ClientAuthError(ClientError):
    """Authentication rejection; origin is server-internal and never serialized."""
    source_client = None

class ClientRateLimited(ClientError):
    """429 от Playerok. retry_after — минимальная пауза до следующего обращения."""

    def __init__(self, message: str = "Playerok ограничил частоту запросов.", retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = max(0.0, float(retry_after)) if retry_after is not None else None
class ClientTransientError(ClientError): ...   # сеть/5xx: повторяем с паузой
class ClientItemNotOwned(ClientError): ...  # товар существует, но принадлежит другому аккаунту
class ClientItemNotFound(ClientError): ...  # товар не найден
class ClientValidationError(ClientError): ...   # Playerok отклонил поле/значение (400/422), нужен ввод пользователя
class ClientNotSent(ClientTransientError): ...   # сбой ДО отправки записи на Playerok: побочных эффектов нет, повтор безопасен
class ClientForbidden(ClientTransientError):
    """403 от Playerok; source содержит безопасный код этапа, на котором отказали."""

    def __init__(self, message: str = "Playerok запретил эту операцию.", *, source: str = "upstream"):
        super().__init__(message)
        self.source = str(source or "upstream")[:64]
class ConnectionNotFound(Exception): ...


class SecretStore(Protocol):
    def put(self, user_id: int, secret: str) -> str: ...
    def get(self, ref: str, user_id: int) -> str: ...      # чужой секрет не отдаётся
    def delete(self, ref: str, user_id: int) -> None: ...


class PlayerokClient(Protocol):
    async def whoami(self) -> str: ...         # ID аккаунта Playerok
    async def close(self) -> None: ...


class ClientFactory(Protocol):
    async def create(self, credentials: str) -> PlayerokClient: ...


class ConnectionManager:
    def __init__(self, repo: Repository, secrets: SecretStore, factory: ClientFactory, config: Config,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.repo, self.secrets, self.factory, self.config, self._sleep = repo, secrets, factory, config, sleep
        self._perms = PermissionService(repo, config)
        self._clients: dict[int, tuple[int, Any]] = {}   # connection_id -> (user_id, client)
        self._locks: dict[int, asyncio.Lock] = {}
        # Provenance of clients whose credential was verified at installation.
        # Only the new strict read path uses it; legacy callers are unchanged.
        self._verified_clients: dict[int, tuple[int, str, str, Any]] = {}

    def _lock(self, connection_id: int) -> asyncio.Lock:
        return self._locks.setdefault(connection_id, asyncio.Lock())

    @staticmethod
    async def _safe_close(client: Any) -> None:
        try:
            await client.close()
        except Exception:
            pass

    def _own(self, ctx: UserContext, connection_id: int):
        conn = ctx.scope.get_connection(connection_id)
        if conn is None or conn.status == "disabled":
            raise ConnectionNotFound("Подключение не найдено.")
        return conn

    async def _drop(self, connection_id: int) -> None:
        entry = self._clients.pop(connection_id, None)
        getattr(self, "_verified_clients", {}).pop(connection_id, None)
        if entry:
            await self._safe_close(entry[1])

    def _install_verified_client(self, ctx: UserContext, connection_id: int,
                                 reference: str, account_id: str, client: Any) -> None:
        self._clients[connection_id] = (ctx.user_id, client)
        self._verified_clients[connection_id] = (ctx.user_id, reference, str(account_id), client)

    def verified_cached_client(self, ctx: UserContext, connection) -> PlayerokClient:
        """Pure lookup for a previously authorized exact store; never connect/recover.

        Callers must freshly authorize and read the connection before each lookup.
        Both the recorded reference and the current adapter identity must match;
        an old client or an adapter without a verified identity fails closed.
        """
        cid = ctx.scope.connection_id
        if (cid is None or cid != connection.id or connection.user_id != ctx.user_id
                or connection.status != "active" or not connection.credentials_ref
                or not connection.playerok_account_id):
            raise ConnectionNotFound("Проверенное подключение недоступно.")
        live = self._clients.get(cid)
        verified = self._verified_clients.get(cid)
        if (not live or not verified or live[0] != ctx.user_id
                or verified[:3] != (ctx.user_id, connection.credentials_ref, connection.playerok_account_id)
                or verified[3] is not live[1]):
            raise ConnectionNotFound("Проверенное подключение недоступно.")
        client = live[1]
        account = getattr(client, "verified_account_id", None)
        if not callable(account) or account() != connection.playerok_account_id:
            raise ConnectionNotFound("Проверенное подключение недоступно.")
        return client

    def add_connection(self, ctx: UserContext, credentials: str) -> int:
        """Sync-обёртка для CLI и синхронных фикстур; в async-коде используйте add_connection_async()."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.add_connection_async(ctx, credentials))
        raise RuntimeError("В async-коде используйте await add_connection_async().")

    async def add_connection_async(self, ctx: UserContext, credentials: str) -> int:
        """Сохраняет секрет через worker thread и создаёт подключение без записи секрета в БД.

        Вызывающий код обязан стереть открытый секрет после вызова и не выводить его в чат/логи.
        """
        return (await self._add_connection_record(ctx, credentials)).id

    async def _add_connection_record(self, ctx: UserContext, credentials: str):
        if not isinstance(credentials, str) or not credentials.strip():
            raise ValueError("Учётные данные не должны быть пустыми.")
        ref = await asyncio.to_thread(self.secrets.put, ctx.user_id, credentials)
        try:
            connection = ctx.scope.add_connection(ref, self.config.connection_limit(ctx.plan.value if ctx.plan else None, ctx.is_owner))
        except BaseException:
            try:
                await asyncio.to_thread(self.secrets.delete, ref, ctx.user_id)
            except SecretStoreError:
                pass
            raise
        ctx.scope.log("add_connection", "ok")
        return connection

    async def verify_and_save(self, ctx: UserContext, credentials: str, target: int | None) -> int:
        """Probe before writing. A replacement must match the original account and reference."""
        original = self._own(ctx, target) if target is not None else None
        timeout = self.config.connect_timeout_seconds
        installed = False
        candidate = await asyncio.wait_for(self.factory.create(credentials), timeout)
        try:
            if hasattr(candidate, "priority"):
                candidate.priority = ctx.plan.rank if ctx.plan else 0
            if hasattr(candidate, "lane"):
                candidate.lane = ctx.user_id
            account_id = await asyncio.wait_for(candidate.whoami(), timeout)
            if not account_id:
                raise ClientTransientError()
            if not self._perms.has_access(ctx.user_id) and not (
                self.config.trial_days > 0 and ctx.scope.trial_eligible()
            ):
                raise AccessDenied("no_access", "Нет доступа.")
            if original is None:
                if any(row.playerok_account_id == str(account_id) for row in ctx.scope.list_connections()):
                    raise ConnectionConflictError("Аккаунт уже подключён.")
                created = await self._add_connection_record(ctx, credentials)
                connection_id = created.id
                # A newly inserted row is still private to this event-loop turn.
                # connect() rechecks access. Trials still use its claim path.
                if self._perms.has_access(ctx.user_id):
                    try:
                        if not ctx.scope.set_connection_status(connection_id, "active", str(account_id)):
                            raise ConnectionNotFound("Подключение изменилось.")
                        ctx.scope.log("connect", "ok")
                    except Exception:
                        await self.disconnect(ctx, connection_id)
                        raise
                    self._install_verified_client(ctx, connection_id, created.credentials_ref, str(account_id), candidate)
                    installed = True
                return connection_id
            if not self._perms.has_access(ctx.user_id):
                raise AccessDenied("no_access", "Нет доступа.")
            if not original.playerok_account_id or str(original.playerok_account_id) != str(account_id):
                raise ClientValidationError("Не совпадает аккаунт Playerok.")
            async with self._lock(original.id):
                current = self._own(ctx, original.id)
                if current != original:
                    raise ConnectionNotFound("Подключение изменилось.")
                ref = await asyncio.to_thread(self.secrets.put, ctx.user_id, credentials)
                try:
                    if not ctx.scope.replace_connection_credentials_ref(
                        original.id, original.credentials_ref, ref, verified_id=str(account_id)
                    ):
                        raise ConnectionNotFound("Подключение изменилось.")
                except Exception:
                    await asyncio.to_thread(self.secrets.delete, ref, ctx.user_id)
                    raise
                old = self._clients.get(original.id)
                self._install_verified_client(ctx, original.id, ref, str(account_id), candidate)
                installed = True
                if old:
                    await self._safe_close(old[1])
                try:
                    if original.credentials_ref:
                        await asyncio.to_thread(self.secrets.delete, original.credentials_ref, ctx.user_id)
                except Exception:
                    ctx.scope.log("replace_key", "cleanup_warning")
                return original.id
        finally:
            if not installed:
                await self._safe_close(candidate)

    async def connect(self, ctx: UserContext, connection_id: int) -> Any:
        conn = self._own(ctx, connection_id)
        # Пробный период выдаётся по Playerok-профилю: сначала подключаемся, чтобы узнать ID профиля.
        trial_probe = (not self._perms.has_access(ctx.user_id) and self.config.trial_days > 0
                       and ctx.scope.trial_eligible())
        if not trial_probe and not self._perms.has_access(ctx.user_id):
            async with self._lock(connection_id):
                cached = self._clients.get(connection_id)
                if cached and cached[0] == ctx.user_id:
                    await self._drop(connection_id)
            ctx.scope.log("connect", "denied", "no_access")
            raise AccessDenied("no_access", "Нет действующей подписки или доступ заблокирован.")
        async with self._lock(connection_id):
            conn = self._own(ctx, connection_id)
            cached = self._clients.get(connection_id)
            if cached and cached[0] == ctx.user_id:
                return cached[1]
            if not conn.credentials_ref:
                # Повреждённая/устаревшая запись без секрета должна попадать в re-auth:
                # /connect распознаёт auth_failed и заменяет именно это подключение.
                ctx.scope.set_connection_status(connection_id, "auth_failed")
                ctx.scope.log("connect", "fail", "missing_secret")
                raise ConnectionNotFound("Для подключения не задан секрет.")
            try:
                secret = await asyncio.to_thread(self.secrets.get, conn.credentials_ref, ctx.user_id)
            except SecretStoreError as error:
                # Секрет нечитаем (другой ключ/файл удалён) — это не временный сбой: нужен повторный вход
                # (/connect предложит reauth только для auth_failed; иначе слот занят «error» навсегда).
                unreadable = isinstance(error, (SecretCorrupted, SecretNotFound))
                ctx.scope.set_connection_status(connection_id, "auth_failed" if unreadable else "error")
                ctx.scope.log("connect", "fail", type(error).__name__)
                raise
            timeout = self.config.connect_timeout_seconds
            last_error: Exception | None = None
            for attempt in range(self.config.connect_retries):
                client = None
                try:
                    client = await asyncio.wait_for(self.factory.create(secret), timeout)
                    if hasattr(client, "priority"):       # приоритет очереди запросов = ранг тарифа (запросов не больше)
                        client.priority = ctx.plan.rank if ctx.plan else 0
                    if hasattr(client, "lane"):
                        client.lane = ctx.user_id        # честная round-robin очередь между продавцами

                    account_id = await asyncio.wait_for(client.whoami(), timeout)
                    if conn.playerok_account_id and str(conn.playerok_account_id) != str(account_id):
                        raise ClientAuthError("Ключ принадлежит другому аккаунту.")
                except ClientAuthError:
                    if client:
                        await self._safe_close(client)
                    ctx.scope.set_connection_status(connection_id, "auth_failed")
                    ctx.scope.log("connect", "fail", "auth_failed")
                    raise
                except (ClientForbidden, ClientRateLimited):
                    if client:
                        await self._safe_close(client)
                    ctx.scope.set_connection_status(connection_id, "error")
                    ctx.scope.log("connect", "fail", "permission_or_rate_limit")
                    raise
                except (ClientTransientError, asyncio.TimeoutError) as error:
                    if client:
                        await self._safe_close(client)
                    last_error = error
                    if attempt + 1 < self.config.connect_retries:
                        await self._sleep(2 ** attempt)
                    continue
                except asyncio.CancelledError:
                    if client:
                        await self._safe_close(client)
                    raise
                except Exception as error:      # непредвиденный сбой адаптера: закрываем, фиксируем, не повторяем
                    if client:
                        await self._safe_close(client)
                    ctx.scope.set_connection_status(connection_id, "error")
                    ctx.scope.log("connect", "fail", type(error).__name__)
                    raise
                try:
                    ctx.scope.set_connection_status(connection_id, "active", account_id)
                except ConnectionConflictError:
                    await self._safe_close(client)
                    ctx.scope.set_connection_status(connection_id, "error")
                    ctx.scope.log("connect", "fail", "account_conflict")
                    raise
                if trial_probe:
                    granted = await asyncio.to_thread(ctx.scope.claim_trial, account_id, self.config.trial_days)
                    if granted is None:                       # профиль уже получал пробный период
                        await self._safe_close(client)
                        ctx.scope.set_connection_status(connection_id, "disabled")
                        ctx.scope.log("connect", "denied", "trial_used")
                        raise AccessDenied("no_access", "Нет действующей подписки или доступ заблокирован.")
                self._install_verified_client(ctx, connection_id, conn.credentials_ref, str(account_id), client)
                ctx.scope.log("connect", "ok")
                return client
            ctx.scope.set_connection_status(connection_id, "error")
            ctx.scope.log("connect", "fail", "transient")
            raise ClientTransientError("Не удалось подключиться после нескольких попыток.") from last_error

    def is_current_client(self, ctx: UserContext, client: Any) -> bool:
        """Check a listener's session without opening a new connection or changing the active shop."""
        connection_id = ctx.scope.connection_id
        entry = self._clients.get(connection_id) if connection_id is not None else None
        return entry is not None and entry[0] == ctx.user_id and entry[1] is client

    async def get_client(self, ctx: UserContext, connection_id: int | None = None) -> Any:
        if connection_id is None:
            active = [c for c in ctx.scope.list_connections() if c.status in ("pending", "active", "error")]
            if not active:
                raise ConnectionNotFound("Подключение не настроено.")
            # Без явного номера — активный аккаунт пользователя (scope привязан к нему), иначе первый рабочий.
            chosen = next((c for c in active if c.id == ctx.scope.connection_id), active[0])
            connection_id = chosen.id
        return await self.connect(ctx, connection_id)

    async def reconnect(self, ctx: UserContext, connection_id: int) -> Any:
        self._own(ctx, connection_id)
        async with self._lock(connection_id):
            entry = self._clients.get(connection_id)
            if entry and entry[0] == ctx.user_id:
                await self._drop(connection_id)
        return await self.connect(ctx, connection_id)

    async def check(self, ctx: UserContext, connection_id: int) -> bool:
        client = await self.connect(ctx, connection_id)
        try:
            await asyncio.wait_for(client.whoami(), self.config.connect_timeout_seconds)
            return True
        except ClientAuthError:
            await self.on_auth_error(ctx, connection_id, source_client=client)
            return False
        except (ClientError, asyncio.TimeoutError):
            return False

    async def on_auth_error(self, ctx: UserContext, connection_id: int, *, source_client: Any) -> bool:
        """Only an error from the currently verified client may invalidate its session."""
        if source_client is None:
            return False
        async with self._lock(connection_id):
            try:
                conn = self._own(ctx, connection_id)
            except ConnectionNotFound:
                return False
            entry = self._clients.get(connection_id)
            verified = self._verified_clients.get(connection_id)
            if (entry is None or entry[0] != ctx.user_id or entry[1] is not source_client
                    or verified is None or verified[3] is not source_client
                    or verified[:3] != (ctx.user_id, conn.credentials_ref, conn.playerok_account_id)
                    or conn.status != "active"):
                return False
            if not ctx.scope.reject_verified_connection(connection_id, conn.credentials_ref, conn.playerok_account_id):
                return False
            await self._drop(connection_id)
            ctx.scope.log("auth_error", "fail")
            return True

    async def on_source_auth_error(self, ctx: UserContext, source_client: Any) -> bool:
        """Resolve a verified source by identity, never by the currently selected shop."""
        if source_client is None:
            return False
        matches = [cid for cid, (uid, client) in self._clients.items()
                   if uid == ctx.user_id and client is source_client]
        return len(matches) == 1 and await self.on_auth_error(ctx, matches[0], source_client=source_client)

    async def disconnect(self, ctx: UserContext, connection_id: int) -> None:
        self._own(ctx, connection_id)
        async with self._lock(connection_id):
            entry = self._clients.get(connection_id)
            if entry and entry[0] == ctx.user_id:
                await self._drop(connection_id)
            # Забираем текущую ссылку атомарно с отключением.
            credentials_ref = ctx.scope.disable_connection_and_take_credentials_ref(connection_id)
            if credentials_ref:
                try:
                    await asyncio.to_thread(self.secrets.delete, credentials_ref, ctx.user_id)
                except SecretNotFound:
                    pass                                   # уже удалён — цель достигнута
                except SecretStoreError as error:
                    ctx.scope.log("disconnect", "fail", type(error).__name__)
            ctx.scope.log("disconnect", "ok")

    async def sweep(self, perms: PermissionService) -> list[int]:
        """Закрывает клиентов тех, у кого закончилась подписка или кто заблокирован."""
        closed: list[int] = []
        for connection_id, (user_id, _client) in list(self._clients.items()):
            if not await asyncio.to_thread(perms.has_access, user_id):
                async with self._lock(connection_id):
                    await self._drop(connection_id)
                closed.append(user_id)
        return closed

    async def shutdown(self) -> None:
        for connection_id in list(self._clients):
            await self._drop(connection_id)
