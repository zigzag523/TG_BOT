"""Aiohttp adapter for the authenticated Telegram Mini App API."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import hashlib
import hmac
import logging
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from config import Config
from core.listing_safety import LISTING_POLICY_NOTICE, ListingPolicyError, PROMOTION_NOTICE, QUANTITY_ITEM_NOTICE, QuantityItemError
from core.connections import ClientAuthError, ClientForbidden, ClientRateLimited, ConnectionNotFound
from core.identifiers import is_uuid
from core.permissions import AccessDenied, Feature
from core.stock_identity import StockLot
from modules.plugin_manager import PluginError, normalize_kosell_cap
from modules.partner_catalogs import PartnerCatalogError
from core.ratelimit import RateLimiter

from .auth import MiniAppAuthError, validate_init_data

log = logging.getLogger(__name__)
SERVICE_KEY = web.AppKey("service", object)
IDENTITY_KEY = web.AppKey("telegram_identity", object)
JOBS_KEY = web.AppKey("jobs", object)
STATIC_DIR = Path(__file__).resolve().parent / "static"
JOB_TTL_SECONDS = 3600
# Верхняя граница одного HTTP-запроса Mini App: долгие операции должны уходить в job.
MINIAPP_REQUEST_TIMEOUT_SECONDS = 60.0
# POST is used to enqueue this read-only report; it does not mutate Playerok listings/deals.
READ_ONLY_POST_PATHS = frozenset({"/api/analytics/jobs"})

# Match the service-level checks; Excel mode is determined from its server-side
# confirmation metadata, and analytics may include further entitled reports.
JOB_FEATURES = {
    "analytics": (Feature.ITEMS_LIST,),
    "deal_problem_report": (Feature.RECONCILE,),
    "promotion_purchase": (Feature.EDIT_ITEMS,),
    "bulk_edit": (Feature.BULK_MANAGE,),
    "bulk_promotion": (Feature.EDIT_ITEMS,),
    "competitor_batch": (Feature.COMPETITOR_PRICES, Feature.EDIT_ITEMS),
    "relist": (Feature.RELIST_EXPIRED,),
    "recreate": (Feature.RECREATE_ITEMS,),
    "plugin_kosell_operation_retry": (Feature.PLUGINS,),
    "plugin_kosell_rent": (Feature.PLUGINS,),
    "kosell_fulfillment_retry": (Feature.PLUGINS, Feature.AUTO_DELIVERY),
    "kosell_offline_subscription_purchase": (Feature.PLUGINS,),
    "kosell_offline_fulfillment_retry": (Feature.PLUGINS, Feature.AUTO_DELIVERY),
    "plugin_kosell_extend": (Feature.PLUGINS,),
    "plugin_kosell_terminate": (Feature.PLUGINS,),
    "kosell_rotate_password": (Feature.PLUGINS,),
    "kosell_full_logout": (Feature.PLUGINS,),
}
EXCEL_JOB_FEATURES = {
    "create": Feature.EXCEL_IMPORT_LISTING, "rules": Feature.EXCEL_IMPORT_LISTING,
    "edit": Feature.EDIT_ITEMS, "recreate": Feature.RECREATE_ITEMS,
}
# Provider-only jobs can work without a Playerok connection; fulfillment cannot.
USER_SCOPED_JOB_ACTIONS = frozenset(
    action for action, features in JOB_FEATURES.items() if features == (Feature.PLUGINS,)
)


class MiniAppJobLimitError(Exception):
    """The user or server has reached the bounded background-job capacity."""


class MiniAppJobConflictError(Exception):
    """A previous request key cannot safely be interpreted as this request."""


def _blocked_listing_job(action: str, required_features: str | None) -> bool:
    # Legacy Excel jobs without an exact edit scope cannot safely be replayed.
    return action == "recreate" or (action == "excel_listing" and required_features != Feature.EDIT_ITEMS.value)


class MiniAppJobManager:
    """Manage long-running background tasks with per-user/global concurrency and memory bounds.

    При наличии `store` состояние заданий дополнительно сохраняется в SQLite
    (`miniapp_jobs`), поэтому статус переживает рестарт процесса. Активные задания
    хранятся в памяти; после падения процесса они помечаются как `interrupted`
    и не повторяются автоматически.
    """

    def __init__(self, *, max_active_per_user: int = 4, max_active_global: int = 100,
                 max_retained_jobs: int = 1000, clock=time.monotonic, store=None) -> None:
        if (int(max_active_per_user) < 1 or int(max_active_global) < 1
                or int(max_retained_jobs) < int(max_active_global)):
            raise ValueError("Invalid Mini App job limits")
        self.max_active_per_user = int(max_active_per_user)
        self.max_active_global = int(max_active_global)
        self.max_retained_jobs = int(max_retained_jobs)
        self._clock = clock
        self.store = store
        self._jobs: dict[str, dict] = {}
        self._idempotency: dict[tuple[int, str, int | None, str], str] = {}
        self._tasks: set[asyncio.Task] = set()
        self._last_store_prune = 0.0

    def _remove(self, job_id: str) -> None:
        job = self._jobs.pop(job_id, None)
        if job is not None and job.get("idempotency_key"):
            self._idempotency.pop((job["telegram_id"], job["action"], job["connection_id"], job["idempotency_key"]), None)

    def _prune(self, now: float) -> None:
        for job_id, job in list(self._jobs.items()):
            if job["status"] != "running" and now - job["created_mono"] > JOB_TTL_SECONDS:
                self._remove(job_id)
        # Очистка SQLite-истории не чаще раза в минуту, чтобы не блокировать loop на каждом старте.
        if self.store is not None and now - self._last_store_prune >= 60.0:
            self._last_store_prune = now
            try:
                self.store.prune(keep_seconds=JOB_TTL_SECONDS)
            except Exception as error:  # noqa: BLE001 — очистка истории не должна ломать новые задания
                log.warning("miniapp_job_prune_failed exception=%s", type(error).__name__)
        # History is bounded independently of active jobs. Remove oldest completed
        # records first; active work is never evicted to make room.
        while len(self._jobs) >= self.max_retained_jobs:
            oldest_id = next((job_id for job_id, job in self._jobs.items()
                              if job["status"] != "running"), None)
            if oldest_id is None:
                break
            self._remove(oldest_id)

    def start(self, telegram_id: int, action: str, runner, *, idempotency_key: str = "",
              timeout_seconds: float | None = None, connection_id: int | None = None,
              user_id: int | None = None, request_hash: str | None = None,
              required_features: str | None = None) -> dict:
        telegram_id = int(telegram_id)
        action = str(action).strip()
        if _blocked_listing_job(action, required_features):
            raise ListingPolicyError()
        idempotency_key = str(idempotency_key or "")
        if telegram_id <= 0 or not action or len(action) > 64 or not callable(runner):
            raise ValueError("Invalid background job parameters")
        if len(idempotency_key) > 128:
            raise ValueError("Idempotency key is too long")
        if timeout_seconds is not None:
            try:
                timeout_seconds = float(timeout_seconds)
            except (TypeError, ValueError):
                raise ValueError("Invalid background job timeout") from None
            if not 0 < timeout_seconds <= 3600:
                raise ValueError("Background job timeout must be between 0 and 3600 seconds")

        if idempotency_key and request_hash is None:
            raise MiniAppJobConflictError("Невозможно подтвердить соответствие запроса ключу. Повтор не запущен.")
        if request_hash is not None and (not re.fullmatch(r"[a-f0-9]{64}", request_hash)
                                         or (user_id is not None and not required_features)):
            raise ValueError("Invalid scoped job identity")

        def reuse(existing_id, existing):
            if (existing.get("connection_id") != connection_id
                    or existing.get("request_hash") != request_hash
                    or (user_id is not None and existing.get("user_id") != user_id)
                    or existing.get("required_features") != required_features):
                raise MiniAppJobConflictError("Ключ уже связан с другим или неподтверждённым запросом. Проверьте состояние операции.")
            return {"job_id": existing_id, "status": existing["status"], "reused": True}

        now = self._clock()
        self._prune(now)
        key = (telegram_id, action, connection_id, idempotency_key) if idempotency_key else None
        if key is not None and key in self._idempotency:
            existing_id = self._idempotency[key]
            existing = self._jobs.get(existing_id)
            if existing is not None:
                return reuse(existing_id, existing)
        for job_id, job in self._jobs.items():
            if (not idempotency_key and job["telegram_id"] == telegram_id and
                    job["action"] == action and job["status"] == "running"
                    and job["connection_id"] == connection_id and job["user_id"] == user_id
                    and job["request_hash"] == request_hash and job["required_features"] == required_features):
                return reuse(job_id, job)
        # Устойчивое хранилище: повтор запроса после рестарта возвращает существующее задание,
        # а не запускает торговую мутацию второй раз. Разные idempotency_key не схлопываются.
        if self.store is not None:
            stored = None
            if idempotency_key:
                if request_hash is not None and self.store.has_unverified_key(telegram_id, action, idempotency_key):
                    raise MiniAppJobConflictError("Старое задание требует ручной сверки; повтор не запущен.")
                stored = self.store.find_by_idempotency(telegram_id, action, idempotency_key,
                                                        connection_id=connection_id)
            else:
                stored = self.store.find_running(telegram_id, action, connection_id=connection_id,
                                                 request_hash=request_hash, user_id=user_id)
            if stored is not None:
                return reuse(stored["job_id"], stored)

        if self.store is not None:
            active_global, active_user = self.store.count_running_pair(telegram_id)
        else:
            active_global = sum(job["status"] == "running" for job in self._jobs.values())
            active_user = sum(job["telegram_id"] == telegram_id and job["status"] == "running"
                              for job in self._jobs.values())
        if active_user >= self.max_active_per_user:
            raise MiniAppJobLimitError("У вас уже выполняется несколько операций. Дождитесь завершения текущих.")
        if active_global >= self.max_active_global:
            raise MiniAppJobLimitError("Сервис занят выполнением операций. Повторите запрос немного позже.")
        if len(self._jobs) >= self.max_retained_jobs:
            raise MiniAppJobLimitError("История фоновых операций временно переполнена. Повторите позже.")

        job_id = secrets.token_urlsafe(18)
        if self.store is not None and not self.store.create(
            job_id, telegram_id, action, idempotency_key=idempotency_key,
            connection_id=connection_id, user_id=user_id, request_hash=request_hash,
            required_features=required_features,
        ):
            if request_hash is not None and self.store.has_unverified_key(telegram_id, action, idempotency_key):
                raise MiniAppJobConflictError("Старое задание требует ручной сверки; повтор не запущен.")
            stored = self.store.find_by_idempotency(telegram_id, action, idempotency_key,
                                                    connection_id=connection_id)
            if stored is not None:
                return reuse(stored["job_id"], stored)
            raise MiniAppJobLimitError("Не удалось зарегистрировать фоновую операцию. Повторите позже.")
        self._jobs[job_id] = {
            "telegram_id": int(telegram_id), "action": action, "status": "running",
            "created_mono": now, "created_at": time.time(), "result": None,
            "idempotency_key": idempotency_key, "connection_id": connection_id, "user_id": user_id,
            "request_hash": request_hash, "required_features": required_features,
        }
        if key is not None:
            self._idempotency[key] = job_id
        task = asyncio.create_task(
            self._execute(job_id, runner, timeout_seconds),
            name=f"miniapp:{action}:{job_id[:8]}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {"job_id": job_id, "status": "running", "reused": False}

    async def _heartbeat(self, job_id: str) -> None:
        while True:
            await asyncio.sleep(60)
            if self.store is None:
                return
            try:
                await asyncio.to_thread(self.store.touch, job_id)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — heartbeat не должен ронять задание
                log.warning("miniapp_job_heartbeat_failed exception=%s", type(error).__name__)

    async def _execute(self, job_id: str, runner, timeout_seconds: float | None = None) -> None:
        job = self._jobs.get(job_id)
        if not job or job.get("status") != "running":
            return
        if _blocked_listing_job(job["action"], job.get("required_features")):
            # Do not turn an unknown historical outcome into a known failure.
            job.update(status="interrupted", result=job.get("result") or {"message": LISTING_POLICY_NOTICE})
            self._persist(job_id, "interrupted", job["result"], error_code="listing_policy")
            return
        heartbeat = (asyncio.create_task(self._heartbeat(job_id), name=f"miniapp-heartbeat:{job_id[:8]}")
                     if self.store is not None else None)
        try:
            if timeout_seconds is None:
                result = await runner()
            else:
                result = await asyncio.wait_for(runner(), timeout=timeout_seconds)
            job = self._jobs.get(job_id)
            if job is not None:
                job["result"] = result if isinstance(result, dict) else {"message": str(result)[:2000]}
                job["status"] = "failed" if isinstance(result, dict) and result.get("success") is False else "succeeded"
                self._persist(job_id, job["status"], job["result"])
        except asyncio.CancelledError:
            job = self._jobs.get(job_id)
            if job is not None:
                job["status"] = "cancelled"
                job["result"] = {"message": "Операция остановлена вместе с сервером. Проверьте статус товара перед повтором."}
                self._persist(job_id, "cancelled", job["result"], error_code="job_cancelled")
            raise
        except asyncio.TimeoutError:
            job = self._jobs.get(job_id)
            if job is not None:
                job["status"] = "failed"
                job["result"] = {
                    "message": "Фоновая операция превысила допустимое время. Проверьте подключение и повторите позже.",
                    "error": "job_timeout",
                }
                self._persist(job_id, "failed", job["result"], error_code="job_timeout")
        except Exception as error:  # noqa: BLE001 — не выдаём внутренние сообщения/секреты в Mini App
            log.warning("miniapp_job_failure action=%s exception=%s",
                        self._jobs.get(job_id, {}).get("action", "unknown"), type(error).__name__)
            job = self._jobs.get(job_id)
            if job is not None:
                job["status"] = "failed"
                job["result"] = {"message": "Операция не завершена. Проверьте состояние товара в Playerok и журнал операций.",
                                  "error": type(error).__name__}
                self._persist(job_id, "failed", job["result"], error_code=type(error).__name__)
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)

    def _persist(self, job_id: str, status: str, result: dict | None, *, error_code: str | None = None) -> None:
        """Сохраняет конечное состояние; сбой записи не должен терять ответ пользователю."""
        if self.store is None:
            return
        try:
            self.store.finish(job_id, status, result, error_code=error_code)
        except Exception as error:  # noqa: BLE001
            log.warning("miniapp_job_persist_failed status=%s exception=%s", status, type(error).__name__)

    def recent_for_user(self, telegram_id: int, limit: int = 10, *, authorize=None) -> list[dict]:
        """Метаданные фоновых заданий только текущего пользователя, без результатов и payload."""
        bounded = min(20, max(1, int(limit)))
        if self.store is not None:
            try:
                rows = self.store.recent(telegram_id, bounded, include_context=authorize is not None)
                return [{"job_id": row["job_id"], "action": str(row["action"])[:32],
                         "status": row["status"], "created_at": row["created_at"]}
                        for row in rows if authorize is None or authorize(row)]
            except Exception as error:  # noqa: BLE001 — память остаётся резервным источником
                log.warning("miniapp_job_recent_failed exception=%s", type(error).__name__)
        rows = [
            (job_id, job) for job_id, job in self._jobs.items()
            if job["telegram_id"] == int(telegram_id) and (authorize is None or authorize(job))
        ]
        rows.sort(key=lambda row: row[1]["created_mono"], reverse=True)
        return [{
            "job_id": job_id,
            "action": str(job["action"])[:32],
            "status": str(job["status"])[:16],
            "created_at": int(job["created_at"]),
        } for job_id, job in rows[:bounded]]

    def get(self, telegram_id: int, job_id: str, *, authorize=None) -> dict | None:
        job = self._jobs.get(str(job_id))
        if job is not None and job["telegram_id"] == int(telegram_id):
            if authorize is not None and not authorize(job):
                return None
            return {"job_id": str(job_id), "status": job["status"], "result": job["result"]}
        if self.store is not None:
            # Задание могло быть создано до рестарта процесса.
            try:
                stored = self.store.get(telegram_id, job_id)
            except Exception as error:  # noqa: BLE001
                log.warning("miniapp_job_lookup_failed exception=%s", type(error).__name__)
                return None
            if stored is not None and (authorize is None or authorize(stored)):
                return {"job_id": stored["job_id"], "status": stored["status"], "result": stored["result"]}
        return None

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


def _build_job_store(service):
    """SQLite-хранилище заданий, если у сервиса есть репозиторий; иначе память процесса."""
    repo = getattr(service, "repo", None)
    db = getattr(repo, "db", None)
    clock = getattr(repo, "clock", None)
    if db is None:
        return None
    try:
        from database.jobs import MiniAppJobStore

        store = MiniAppJobStore(db, clock if callable(clock) else None)
        interrupted = store.interrupt_running()
        if interrupted:
            log.warning("Mini App: %s незавершённых заданий помечены как interrupted после рестарта", interrupted)
        return store
    except Exception as error:  # noqa: BLE001 — Mini App должен подняться даже без хранилища заданий
        log.warning("Mini App job store unavailable: %s", type(error).__name__)
        return None


def create_app(config: Config, service) -> web.Application:
    limiter = RateLimiter(max(10, config.rate_limit_requests), max(10.0, config.rate_limit_window_seconds))
    jobs = MiniAppJobManager(store=_build_job_store(service))
    # Short-lived workbook capabilities keep Telegram initData in the signed POST.
    template_ticket_ttl = 120
    template_tickets: dict[str, tuple[float, bytes, str]] = {}

    @web.middleware
    async def security_middleware(request: web.Request, handler):
        if not config.mock_mode and request.path in {
                "/api/procurement/mock/preview", "/api/procurement/mock/execute",
                "/api/procurement/mock/status", "/api/procurement/mock/reconcile",
                "/api/procurement/mock/history"}:
            return web.Response(status=404)
        request[IDENTITY_KEY] = None
        response: web.StreamResponse
        if request.path.startswith("/api/"):
            raw = request.headers.get("Authorization", "")
            if raw.startswith("tma "):
                raw = raw[4:]
            else:
                raw = request.headers.get("X-Telegram-Init-Data", "")
            try:
                identity = validate_init_data(
                    raw, config.telegram_bot_token,
                    max_age_seconds=config.mini_app_auth_max_age_seconds,
                )
            except MiniAppAuthError:
                response = web.json_response(
                    {"error": "telegram_auth_required", "message": "Откройте Mini App из Telegram заново."}, status=401
                )
            else:
                if not limiter.allow(identity.telegram_id):
                    response = web.json_response(
                        {"error": "rate_limited", "message": "Слишком много запросов. Повторите позже."}, status=429
                    )
                else:
                    request[IDENTITY_KEY] = identity
                    permissions = getattr(service, "perms", None)
                    if permissions is None:
                        response = await _dispatch(request, handler)
                    else:
                        try:
                            team_role = permissions.team_role_for(identity.telegram_id)
                        except Exception:
                            response = web.json_response(
                                {"error": "team_access_unavailable", "message": "Не удалось проверить права команды."},
                                status=503,
                            )
                        else:
                            if (team_role == "analyst" and request.method != "GET"
                                    and request.path not in READ_ONLY_POST_PATHS):
                                response = web.json_response(
                                    {"error": "team_role_read_only", "message": "Роль аналитика разрешает только просмотр данных."},
                                    status=403,
                                )
                            else:
                                response = await _dispatch(request, handler)
        else:
            response = await _dispatch(request, handler)

        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, private"
            response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' https://telegram.org; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    async def _dispatch(request: web.Request, handler) -> web.StreamResponse:
        try:
            try:
                async with asyncio.timeout(MINIAPP_REQUEST_TIMEOUT_SECONDS):
                    return await handler(request)
            except TimeoutError:
                log.warning("miniapp_request_timeout path=%s", request.path)
                return web.json_response(
                    {"error": "request_timeout",
                     "message": "Операция заняла слишком много времени. Повторите позже."},
                    status=504,
                )
        except AccessDenied as error:
            return web.json_response({"error": "access_denied", "message": str(error)}, status=403)
        except PermissionError as error:
            return web.json_response({"error": "access_denied", "message": str(error)[:180]}, status=403)
        except MiniAppJobLimitError as error:
            return web.json_response({"error": "job_capacity_reached", "message": str(error)[:180]}, status=429)
        except MiniAppJobConflictError as error:
            return web.json_response({"error": "job_request_conflict", "message": str(error)[:180]}, status=409)
        except PartnerCatalogError as error:
            return web.json_response({"error": error.code, "message": str(error)}, status=error.status)
        except PluginError as error:
            status = error.status or (429 if error.code == "rate_limited" else 502)
            body = {"error": error.code, "message": str(error)[:240]}
            if error.retry_after is not None:
                body["retry_after"] = error.retry_after
            return web.json_response(body, status=status)
        except ClientRateLimited:
            return web.json_response(
                {"error": "playerok_rate_limited", "message": "Playerok ограничил частоту запросов. Повторите позже."},
                status=429,
            )
        except ClientForbidden as error:
            # A Playerok 403 is not an internal 502. Log only the safe source code,
            # never request bodies, credentials, or upstream exception text.
            source = getattr(error, "source", "upstream")
            log.warning("miniapp_playerok_forbidden path=%s source=%s", request.path, source)
            if (request.path.startswith("/api/listing-catalog/categories/")
                    and request.path.endswith("/obtaining")):
                return web.json_response(
                    {"error": "playerok_obtaining_types_forbidden",
                     "message": "Playerok запретил получение списка способов для этой категории. Бот проверил собственные карточки продавца и доступные публичные карточки, но восстановить варианты не удалось. Это ограничение API Playerok, а не ошибка Mini App."},
                    status=403,
                )
            if (request.path.startswith("/api/listing-catalog/categories/")
                    and request.path.endswith("/options")):
                return web.json_response(
                    {"error": "playerok_category_options_forbidden",
                     "message": "Playerok запретил получение параметров этой категории. Повторите попытку позже."},
                    status=403,
                )
            if (request.path.startswith("/api/listing-catalog/categories/")
                    and request.path.endswith("/data-fields")):
                return web.json_response(
                    {"error": "playerok_category_data_fields_forbidden",
                     "message": "Playerok запретил получение обязательных полей товара для этого способа получения. Повторите попытку позже."},
                    status=403,
                )
            if request.path == "/api/seller/transactions":
                return web.json_response(
                    {"error": "playerok_wallet_history_forbidden",
                     "message": "Playerok вернул 403 на запрос истории кошелька (transactions.search). Для этого аккаунта полный журнал операций недоступен через API. Это не влияет на отдельное получение доступного и замороженного баланса."},
                    status=403,
                )
            return web.json_response(
                {"error": "playerok_operation_forbidden",
                 "message": "Playerok запретил эту операцию для подключённого аккаунта. Это ограничение API Playerok; повторная активация подписки бота не поможет."},
                status=403,
            )
        except ClientAuthError:
            return web.json_response(
                {"error": "playerok_key_rejected", "message": "Playerok отклонил API-ключ. Замените его через /connect."},
                status=401,
            )
        except ConnectionNotFound:
            return web.json_response(
                {"error": "playerok_connection_required", "message": "Подключите или переподключите аккаунт Playerok в Telegram-боте."},
                status=409,
            )
        except (ValueError, TypeError, QuantityItemError) as error:
            messages = {
                "invalid_stock_variant": "Укажите точные коды платформы, региона, номинала и валюты для товара и партии. Неизвестный вариант требует сверки.",
                "stock_variant_mismatch": "Варианты товара и партии или сохранённая привязка различаются. Импорт отменён.",
                "stock_variant_required": "У этого товара включён контроль варианта. Подтвердите характеристики товара и партии.",
                "invalid_stock_expiry": "Нужен точный ID товара и будущий срок UTC до секунды, бессрочность или неизвестный срок.",
                "stock_expiry_busy": "Сначала проверьте незавершённые выдачи и резервы. Контроль срока не включён.",
                "stock_expiry_required": "Для этого склада уже включён контроль срока. Выберите срок активации партии.",
                "invalid_stock_cost": "Укажите себестоимость от 0 до 99 999 999,99 ₽ с точностью до копейки или оставьте поле пустым.",
                "stock_scope_changed": "Проверьте активный магазин и обновите список шаблонов перед импортом.",
                "stock_duplicate": "В магазине уже была такая позиция. Весь список отклонён. Удалите повторы из файла.",
                "stock_history_incomplete": "Импорт остановлен. Старая история склада требует ручной сверки администратором.",
                "stock_key_unavailable": "Импорт остановлен. Администратору нужно восстановить исходный ключ проверки склада.",
                "invalid_delivery_stock_import": "Обновите страницу, проверьте магазин и список позиций.",
                "invalid_buyer_paid_reply": "Введите текст автоответа длиной до 1500 символов.",
                "buyer_paid_reply_text_required": "Введите текст, чтобы включить автоответ.",
                "buyer_paid_reply_policy": "Уберите внешние контакты, ссылки и предложения оплаты вне Playerok.",
                "invalid_link": "Выберите свой товар и укажите ID или ссылку https://playerok.com/products/…",
                "invalid_competitor": "Нужна активная публичная карточка другого продавца.",
                "stale_preview": "Данные изменились или время истекло. Повторите проверку.",
                "duplicate_link": "Карточка уже связана. Существующее правило сохранено.",
                "invalid_cost": "Введите сумму от 0 до 999 999 999 999,99 ₽ с точностью до копеек.",
                "invalid_cost_batch": "Укажите от 1 до 20 своих товаров с уникальными ID.",
                "stale_cost": "Себестоимость изменилась. Ничего не записано. Проверьте заново.",
            }
            if str(error) in messages:
                return web.json_response({"error": "invalid_request", "message": messages[str(error)]}, status=400)
            if str(error) == QUANTITY_ITEM_NOTICE:
                return web.json_response({"error": "invalid_request", "message": QUANTITY_ITEM_NOTICE}, status=400)
            if request.path == "/api/listings/template-ticket":
                detail = str(error).strip()
                safe_messages = {
                    "invalid_template_selection": "Игра, категория или способ получения устарели. Выберите их заново.",
                    "invalid_template_options": "Выбранные параметры категории некорректны. Выберите их заново.",
                    "invalid_template_data_fields": "Значения обязательных полей товара некорректны. Заполните их заново.",
                    "Некорректные данные обязательных полей товара.": "Некорректные данные обязательных полей товара.",
                    "Список полей товара устарел. Выберите способ получения заново.": "Список полей товара устарел. Выберите способ получения заново.",
                    "Выберите игру, категорию и способ получения из списков.": "Выберите игру, категорию и способ получения из списков.",
                    "Категория не относится к выбранной игре. Выберите её заново.": "Категория не относится к выбранной игре. Выберите её заново.",
                    "Способ получения недоступен в выбранной категории. Выберите его заново.": "Способ получения недоступен в выбранной категории. Выберите его заново.",
                    "Некорректный выбор параметров категории.": "Некорректный выбор параметров категории.",
                    "Одна из опций категории выбрана несколько раз.": "Одна из опций категории выбрана несколько раз.",
                    "Параметры категории устарели. Выберите категорию и параметры заново.": "Параметры категории устарели. Выберите категорию и параметры заново.",
                }
                if detail in safe_messages:
                    message = safe_messages[detail]
                elif (detail.startswith("Выберите параметр «") or detail.startswith("Для параметра «")
                      or detail.startswith("Заполните обязательное поле «")):
                    message = detail[:180]
                else:
                    message = "Не удалось сформировать Excel-шаблон. Обновите выбор игры, категории и способа получения."
                if isinstance(error, TypeError):
                    log.exception("miniapp_template_ticket_type_error")
                else:
                    log.warning("miniapp_template_ticket_rejected exception=%s", type(error).__name__)
                return web.json_response(
                    {"error": "template_parameters_invalid", "message": message}, status=400
                )
            return web.json_response({"error": "invalid_request", "message": "Проверьте параметры запроса."}, status=400)
        except web.HTTPException as error:
            return web.json_response({"error": "http_error", "message": error.reason}, status=error.status)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            log.warning("miniapp_api_failure exception=%s", type(error).__name__)
            return web.json_response(
                {"error": "upstream_unavailable", "message": "Не удалось выполнить запрос. Повторите позже."},
                status=502,
            )

    # Большой лимит нужен только для одноразового склада; json_body держит остальные API ≤64 KiB.
    app = web.Application(middlewares=[security_middleware], client_max_size=5_250_000)
    app[SERVICE_KEY] = service
    app[JOBS_KEY] = jobs
    app.on_cleanup.append(lambda _app: jobs.close())

    async def index(_request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    def identity(request: web.Request):
        return request[IDENTITY_KEY]

    def job_features_valid(action: str, required: tuple[Feature, ...]) -> bool:
        if action == "excel_listing":
            return len(required) == 1 and required[0] in EXCEL_JOB_FEATURES.values()
        if action == "analytics":
            return (required and required[0] == Feature.ITEMS_LIST
                    and len(set(required)) == len(required)
                    and set(required) <= {Feature.ITEMS_LIST, Feature.SALES_STATS, Feature.PROFIT})
        return action in JOB_FEATURES and required == JOB_FEATURES[action]

    def authorize_job(telegram_id: int, action: str, required: tuple[Feature, ...]):
        if not job_features_valid(action, required):
            raise AccessDenied("job_scope_unknown", "Права задания не подтверждены.")
        permissions = service.perms
        ctx = permissions.authorize_basic(telegram_id)
        if ctx.team_role == "analyst" and action != "analytics":
            raise AccessDenied("team_role_restricted", "Роль аналитика разрешает только просмотр данных.")
        expected = (ctx.user_id, ctx.scope.connection_id)
        if expected[1] is None and action not in USER_SCOPED_JOB_ACTIONS:
            raise AccessDenied("job_connection_required", "Сначала выберите аккаунт Playerok.")
        if expected[1] is not None:
            connection = ctx.scope.get_connection(expected[1])
            if connection is None or connection.status == "disabled":
                raise AccessDenied("job_connection_changed", "Подключение недоступно.")
        for feature in required:
            checked = permissions.authorize(telegram_id, feature, audit=False)
            if (checked.user_id, checked.scope.connection_id) != expected:
                raise AccessDenied("job_scope_changed", "Активный аккаунт изменился.")
        if action == "analytics" and Feature.SALES_STATS in required and (
                ctx.scope.get_settings().get("stats_visible", True) is False):
            raise AccessDenied("job_stats_hidden", "Статистика скрыта в настройках аккаунта.")
        return expected

    def analytics_features(telegram_id: int) -> tuple[Feature, ...]:
        permissions = service.perms
        ctx = permissions.authorize_basic(telegram_id)
        features = [Feature.ITEMS_LIST]
        if (permissions.allows(ctx, Feature.SALES_STATS)
                and ctx.scope.get_settings().get("stats_visible", True) is not False):
            features.append(Feature.SALES_STATS)
        if permissions.allows(ctx, Feature.PROFIT):
            features.append(Feature.PROFIT)
        return tuple(features)

    def job_access(telegram_id: int, job: dict) -> bool:
        # The actual bot always has a repository. A lightweight in-memory
        # adapter without one has no persisted user/account authorization state.
        if getattr(service, "repo", None) is None:
            return True
        try:
            if not job.get("request_hash") or not job.get("required_features") or job.get("user_id") is None:
                return False  # legacy context cannot be inferred safely
            required = tuple(Feature(value) for value in job["required_features"].split(","))
            actual = authorize_job(telegram_id, job["action"], required)
            return actual == (job["user_id"], job.get("connection_id"))
        except (AccessDenied, ValueError, TypeError, KeyError, AttributeError):
            return False
        except Exception as error:
            log.warning("miniapp_job_access_failed exception=%s", type(error).__name__)
            return False

    async def start_job(request: web.Request, telegram_id: int, action: str, runner, *,
                        idempotency_key: str = "", timeout_seconds: float | None = None) -> dict:
        # Bind the validated JSON and exact resource path without persisting the
        # request body. A keyed digest also avoids disclosure of low-entropy text.
        raw = await request.read()
        payload = json.loads(raw) if raw else None
        encoded = json.dumps([request.method, request.path_qs, payload],
                             sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        request_hash = hmac.new(config.telegram_bot_token.encode("utf-8"), encoded, hashlib.sha256).hexdigest()
        if getattr(service, "repo", None) is None:
            if _blocked_listing_job(action, None):
                raise ListingPolicyError()
            return jobs.start(telegram_id, action, runner, idempotency_key=idempotency_key,
                              timeout_seconds=timeout_seconds, request_hash=request_hash)
        if jobs.store is None:
            raise PermissionError("Хранилище фоновых операций недоступно. Повтор не запущен.")

        basic = service.perms.authorize_basic(telegram_id)
        if action == "excel_listing":
            prior = jobs.store.find_by_idempotency(telegram_id, action, idempotency_key,
                                                   connection_id=basic.scope.connection_id)
            if prior is not None:
                if prior.get("request_hash") != request_hash or not prior.get("required_features"):
                    raise MiniAppJobConflictError("Подтверждение уже связано с другим или старым заданием.")
                required = tuple(Feature(value) for value in prior["required_features"].split(","))
            else:
                refs = basic.scope.get_settings().get("excel_pending_confirmations") or {}
                meta = refs.get(idempotency_key) if isinstance(refs, dict) else None
                if (not isinstance(meta, dict) or meta.get("telegram_id") != telegram_id
                        or meta.get("connection_id") != basic.scope.connection_id
                        or meta.get("mode") not in EXCEL_JOB_FEATURES):
                    raise AccessDenied("job_scope_unknown", "Подтверждение не найдено или подключение изменилось.")
                required = (EXCEL_JOB_FEATURES[meta["mode"]],)
        elif action == "analytics":
            required = analytics_features(telegram_id)
        else:
            required = JOB_FEATURES.get(action, ())
        owner_id, connection_id = authorize_job(telegram_id, action, required)
        if (owner_id, connection_id) != (basic.user_id, basic.scope.connection_id):
            raise AccessDenied("job_scope_changed", "Активный аккаунт изменился.")
        required_text = ",".join(feature.value for feature in required)
        if _blocked_listing_job(action, required_text):
            raise ListingPolicyError()

        async def scoped_runner():
            # No await between this recheck and entry into the existing service
            # runner; that service still enforces its own action permissions.
            if (authorize_job(telegram_id, action, required) != (owner_id, connection_id)
                    or (action == "analytics" and analytics_features(telegram_id) != required)):
                raise AccessDenied("job_scope_changed", "Активный аккаунт или права изменились.")
            return await runner()

        return jobs.start(telegram_id, action, scoped_runner, idempotency_key=idempotency_key,
                          timeout_seconds=timeout_seconds, connection_id=connection_id, user_id=owner_id,
                          request_hash=request_hash, required_features=required_text)

    async def json_body(request: web.Request, *, max_bytes: int = 65_536, unique_fields=False) -> dict:
        if request.content_type != "application/json":
            raise ValueError("json_required")
        if request.content_length is not None and request.content_length > max_bytes:
            raise ValueError("request_too_large")
        raw = await request.read()
        if len(raw) > max_bytes:
            raise ValueError("request_too_large")
        try:
            def unique_object(pairs):
                if len(dict(pairs)) != len(pairs):
                    raise ValueError("duplicate_field")
                return dict(pairs)

            body = json.loads(raw, object_pairs_hook=unique_object if unique_fields else None)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("invalid_json") from None
        if not isinstance(body, dict):
            raise ValueError("invalid_json_object")
        return body

    def check_write_origin(request: web.Request) -> None:
        """Reject cross-origin state changes. The configured public Mini App origin is authoritative."""
        origin = request.headers.get("Origin")
        if not origin:
            raise web.HTTPForbidden(reason="Origin header required")
        public_url = getattr(service, "mini_app_url", "") or config.mini_app_url
        if public_url:
            parsed = urlsplit(public_url)
            expected = f"{parsed.scheme}://{parsed.netloc}"
        else:
            expected = f"{request.scheme}://{request.host}"
        if origin.rstrip("/") != expected.rstrip("/"):
            raise web.HTTPForbidden(reason="Cross-origin request rejected")

    balance_tasks = {}

    async def refresh_home_balance(refresh, telegram_id):
        try:
            await asyncio.wait_for(refresh(telegram_id), timeout=5.0)
        except Exception as error:  # noqa: BLE001 — keep the last verified snapshot
            log.warning("Mini App balance refresh: %s", type(error).__name__)

    async def close_balances(_app):
        pending = list(balance_tasks.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    app.on_cleanup.append(close_balances)

    from .gtd_catalogue import gtd_catalogue_enabled, register_gtd_catalogue
    from .bulkepin_catalogue import register_bulkepin_catalogue
    from .resellcodes_catalogue import register_resellcodes_catalogue
    from .topix_catalogue import register_topix_catalogue
    from .foxreload_catalogue import foxreload_catalogue_enabled, register_foxreload_catalogue
    from .g2bulk_account import g2bulk_account_enabled, register_g2bulk_account
    owner_probe_enabled = config.mock_mode is False
    credit_enabled = owner_probe_enabled and getattr(config, "manual_procurement_credit", False) is True

    def active_system_owner(telegram_id: int) -> bool:
        if not owner_probe_enabled or telegram_id != config.owner_telegram_id:
            return False
        try:
            service.perms.require_owner(telegram_id)
        except AccessDenied:
            return False
        return True

    async def bootstrap(request: web.Request) -> web.Response:
        current = identity(request)
        dashboard = await asyncio.to_thread(service.miniapp_dashboard, current.telegram_id)
        owner = await asyncio.to_thread(active_system_owner, current.telegram_id)
        refresh = getattr(service, "miniapp_refresh_dashboard_balance", None)
        active = next((row["id"] for row in dashboard.get("connections", []) if row.get("active")), None)
        key = (current.telegram_id, active)
        if callable(refresh) and key not in balance_tasks:
            task = asyncio.create_task(refresh_home_balance(refresh, current.telegram_id))
            balance_tasks[key] = task
            task.add_done_callback(lambda _: balance_tasks.pop(key, None))
        can_request_mapping = (owner_probe_enabled and dashboard.get("can_manage_connections") is True
                               and dashboard.get("active_connection_status") == "active"
                               and {"plugins","items_list","profit","auto_delivery"}.issubset(dashboard.get("features") or []))
        return web.json_response({
            "user": {
                "first_name": current.first_name,
                "last_name": current.last_name,
                "username": current.username,
                "language_code": current.language_code,
                "can_manual_procurement_credit": owner and credit_enabled,
                "can_check_yupay_roblox_catalog": owner,
                "can_read_procurement_orders": owner_probe_enabled and dashboard.get("can_manage_connections") is True,
                "can_check_procurement_payment": owner_probe_enabled and dashboard.get("can_manage_connections") is True
                    and dashboard.get("active_connection_status") == "active" and "sales_stats" in (dashboard.get("features") or []),
                "can_request_procurement_mapping": can_request_mapping,
                "can_read_foxreload_products": foxreload_catalogue_enabled(config, service)
                    and dashboard.get("can_manage_connections") is True
                    and dashboard.get("active_connection_status") == "active"
                    and "plugins" in (dashboard.get("features") or []),
                "can_read_g2bulk_account": g2bulk_account_enabled(config, service)
                    and dashboard.get("can_manage_connections") is True
                    and dashboard.get("active_connection_status") == "active"
                    and "plugins" in (dashboard.get("features") or []),
                "can_read_topix_games": gtd_catalogue_enabled(config, service)
                    and dashboard.get("can_manage_connections") is True
                    and dashboard.get("active_connection_status") == "active"
                    and "plugins" in (dashboard.get("features") or []),
                "can_read_resellcodes_giftcards": gtd_catalogue_enabled(config, service)
                    and dashboard.get("can_manage_connections") is True
                    and dashboard.get("active_connection_status") == "active"
                    and "plugins" in (dashboard.get("features") or []),
                "can_read_bulkepin_giftcards": gtd_catalogue_enabled(config, service)
                    and dashboard.get("can_manage_connections") is True
                    and dashboard.get("active_connection_status") == "active"
                    and "plugins" in (dashboard.get("features") or []),
                "can_read_gtd_giftcards": gtd_catalogue_enabled(config, service)
                    and dashboard.get("can_manage_connections") is True
                    and dashboard.get("active_connection_status") == "active"
                    and "plugins" in (dashboard.get("features") or []),
            },
            "dashboard": dashboard,
        })

    async def operations(request: web.Request) -> web.Response:
        current = identity(request)
        result = await service.miniapp_operations(current.telegram_id)
        # Задания существуют только в текущем процессе; содержимое результата и параметры скрыты.
        result["jobs"] = jobs.recent_for_user(
            current.telegram_id, authorize=lambda job: job_access(current.telegram_id, job)
        )
        return web.json_response(result)

    async def items(request: web.Request) -> web.Response:
        current = identity(request)
        status = request.query.get("status", "ALL")
        try:
            page = int(request.query.get("page", "1"))
        except ValueError:
            raise ValueError("invalid page") from None
        if not 1 <= page <= 50:
            raise ValueError("invalid page")
        result = await service.miniapp_items(current.telegram_id, status=status, page=page)
        return web.json_response(result)

    async def bound_catalog_page(request: web.Request) -> web.Response:
        keys = set(request.query)
        if ("connection_id" not in keys or not keys <= {"connection_id", "status", "favorites_only"}
                or any(len(request.query.getall(key)) != 1 for key in keys)):
            raise ValueError("invalid_catalog_page")
        current = identity(request)
        connection_id = int(request.query["connection_id"])
        favorite = request.query.get("favorites_only", "false")
        if favorite not in {"true", "false"}:
            raise ValueError("invalid_favorites_only")
        return web.json_response(await service.miniapp_bound_catalog_page(
            current.telegram_id, connection_id, status=request.query.get("status", "ALL"),
            favorites_only=favorite == "true"))

    async def catalog_saved_views(request: web.Request) -> web.Response:
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id")) != 1:
            raise ValueError("invalid_connection_id")
        current = identity(request)
        connection_id = int(request.query["connection_id"])
        if request.method == "POST":
            check_write_origin(request)
            payload = await json_body(request, max_bytes=1024)
            result = await service.miniapp_catalog_saved_view_set(current.telegram_id, connection_id, payload)
        else:
            result = await service.miniapp_catalog_saved_views(current.telegram_id, connection_id)
        return web.json_response(result)

    async def cost_package(request: web.Request) -> web.Response:
        actor = identity(request)
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id")) != 1:
            raise ValueError("invalid_connection_id")
        connection_id = int(request.query["connection_id"])
        text = None
        if request.method == "POST":
            check_write_origin(request)
            payload = await json_body(request, max_bytes=65536)
            if set(payload) != {"package_text"} or not isinstance(payload["package_text"], str):
                raise ValueError("invalid_cost_package")
            text = payload["package_text"]
        result = await service.miniapp_cost_package(actor.telegram_id, connection_id, text)
        return web.json_response(result, headers={"Cache-Control":"no-store, private"})

    async def cached_items(request: web.Request) -> web.Response:
        current = identity(request)
        if set(request.query) != {"q", "connection_id"} or len(request.query) != 2:
            raise ValueError("invalid_catalog_query")
        try:
            connection_id = int(request.query["connection_id"])
        except ValueError:
            raise ValueError("invalid_catalog_query") from None
        query = request.query["q"]
        if connection_id <= 0 or len(query) > 128 or len(" ".join(query.split())) < 2:
            raise ValueError("invalid_catalog_query")
        return web.json_response(await service.miniapp_cached_items(
            current.telegram_id, query=query, connection_id=connection_id))

    async def item_organization(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_item_organization(current.telegram_id))

    async def local_change(request: web.Request) -> web.Response:
        check_write_origin(request)
        actor = identity(request).telegram_id
        body = await json_body(request)
        link = request.path.startswith("/api/competitors/")
        if request.path.endswith("/confirm") and set(body) == {"confirmation_token"}:
            confirm = service.miniapp_link_confirm if link else service.miniapp_cost_confirm
            return web.json_response(await confirm(actor, body["confirmation_token"]))
        if request.path.endswith("/preview"):
            if link and set(body) == {"own_item_id", "competitor"}:
                return web.json_response(await service.miniapp_link_preview(
                    actor, body["own_item_id"], body["competitor"]))
            if not link and set(body) == {"items"}:
                return web.json_response(await service.miniapp_cost_preview(actor, body["items"]))
        raise ValueError("invalid_request")

    async def item_cost_save(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"cost_price"}:
            raise ValueError("invalid_item_cost_payload")
        value = body["cost_price"]
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float, str))):
            raise ValueError("invalid_item_cost")
        return web.json_response(await service.miniapp_item_cost_set(
            current.telegram_id, request.match_info.get("item_id", ""), value
        ))

    async def item_organization_save(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        return web.json_response(await service.miniapp_item_organization_save(
            current.telegram_id, request.match_info.get("item_id", ""), body
        ))

    async def analytics(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_analytics(current.telegram_id))

    async def analytics_start(request: web.Request) -> web.Response:
        # Full catalog analytics may require many sequential Playerok pages.
        # Run it outside the HTTP request so WebView/proxy timeouts cannot cancel it.
        check_write_origin(request)
        current = identity(request)
        return web.json_response(await start_job(request,
            current.telegram_id,
            "analytics",
            lambda: service.miniapp_analytics(current.telegram_id),
            timeout_seconds=900,
        ), status=202)

    async def finance(request: web.Request) -> web.Response:
        current = identity(request)
        raw_days = request.query.get("days", "30")
        try:
            days = int(raw_days)
        except (TypeError, ValueError):
            raise ValueError("invalid_period") from None
        if days not in {7, 30, 90}:
            raise ValueError("invalid_period")
        return web.json_response(await service.miniapp_financials(current.telegram_id, days))

    async def sku_economics(request: web.Request) -> web.Response:
        actor = identity(request)
        if set(request.query) - {"days", "connection_id", "compare"} or any(
                len(request.query.getall(key, [])) != 1 for key in request.query):
            raise ValueError("invalid_sku_query")
        try:
            days = int(request.query.get("days", "30"))
            connection_id = int(request.query.get("connection_id", "0"))
        except (TypeError, ValueError):
            raise ValueError("invalid_sku_query") from None
        compare = request.query.get("compare", "0")
        if compare not in ("0", "1"):
            raise ValueError("invalid_sku_query")
        return web.json_response(await service.miniapp_sku_economics(actor.telegram_id, days, connection_id, compare=compare == "1"))

    async def shared_prices(request: web.Request) -> web.Response:
        return web.json_response(service.shared_catalog.prices(identity(request).telegram_id))

    async def shared_sources(request: web.Request) -> web.Response:
        return web.json_response(service.shared_catalog.registry(identity(request).telegram_id))

    async def configure_shared_source(request: web.Request) -> web.Response:
        check_write_origin(request)
        body = await json_body(request, max_bytes=512)
        service.shared_catalog.configure(identity(request).telegram_id, request.match_info["source"], body)
        return web.Response(status=204)

    async def owner_portfolio(request: web.Request) -> web.Response:
        actor = identity(request)
        if set(request.query) != {"days"} or len(request.query.getall("days", [])) != 1:
            raise ValueError("invalid_portfolio_query")
        try:
            days = int(request.query["days"])
        except (TypeError, ValueError):
            raise ValueError("invalid_portfolio_query") from None
        if days not in (7, 30, 90):
            raise ValueError("invalid_portfolio_query")
        return web.json_response(await service.miniapp_owner_portfolio(actor.telegram_id, days))

    async def account_analytics(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            days = int(request.query.get("days", "30"))
        except (TypeError, ValueError):
            raise ValueError("invalid_period") from None
        if days not in {7, 30, 90}:
            raise ValueError("invalid_period")
        return web.json_response(await service.miniapp_accounts_analytics(current.telegram_id, days))

    async def card_review(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_card_review(
            current.telegram_id, request.match_info.get("item_id", "")))

    async def item_testimonial_stats(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_item_testimonial_stats(
            current.telegram_id, request.match_info.get("item_id", "")))

    async def auto_replies(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_auto_reply_config(current.telegram_id))

    async def auto_reply_add(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"contains", "reply", "match_type"} or any(not isinstance(body.get(k), str) for k in body):
            raise ValueError("invalid_auto_reply_rule")
        return web.json_response(await service.miniapp_auto_reply_add(
            current.telegram_id, body["contains"], body["reply"], body["match_type"]), status=201)

    async def auto_reply_toggle(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
            raise ValueError("invalid_auto_reply_toggle")
        return web.json_response(await service.miniapp_auto_reply_toggle(current.telegram_id, body["enabled"]))

    async def auto_reply_rule_toggle(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            index = int(request.match_info["index"])
        except (TypeError, ValueError):
            raise ValueError("invalid_auto_reply_index") from None
        body = await json_body(request)
        if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
            raise ValueError("invalid_auto_reply_toggle")
        return web.json_response(await service.miniapp_auto_reply_rule_toggle(current.telegram_id, index, body["enabled"]))

    async def auto_reply_rule_remove(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            index = int(request.match_info["index"])
        except (TypeError, ValueError):
            raise ValueError("invalid_auto_reply_index") from None
        return web.json_response(await service.miniapp_auto_reply_remove(current.telegram_id, index))

    async def auto_reply_settings(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        return web.json_response(await service.miniapp_auto_reply_settings(current.telegram_id, body))

    async def buyers(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            limit = int(request.query.get("limit", "50"))
            offset = int(request.query.get("offset", "0"))
        except (TypeError, ValueError):
            raise ValueError("invalid_buyer_page") from None
        sort = str(request.query.get("sort", "spent")).strip().lower()
        if not 1 <= limit <= 50 or not 0 <= offset <= 1_000_000:
            raise ValueError("invalid_buyer_page")
        if sort not in {"spent", "sales", "recent", "average"}:
            raise ValueError("invalid_buyer_sort")
        return web.json_response(await service.miniapp_buyers(
            current.telegram_id, limit=limit, offset=offset, sort=sort))

    async def notification_target(request: web.Request) -> web.Response:
        current = identity(request)
        values = request.query.getall("ref", [])
        result = (await service.miniapp_notification_target(current.telegram_id, values[0])
                  if set(request.query) == {"ref"} and len(values) == 1 else {"available": False})
        return web.json_response(result, headers={"Cache-Control": "no-store, private"})

    async def buyer_cohorts(request: web.Request) -> web.Response:
        current = identity(request)
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id")) != 1:
            raise ValueError("invalid_connection_id")
        try:
            cid = int(request.query["connection_id"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("invalid_connection_id") from None
        return web.json_response(await service.miniapp_buyer_cohorts(current.telegram_id, cid),
                                 headers={"Cache-Control": "no-store, private"})

    async def buyer_conversation(request: web.Request) -> web.Response:
        current = identity(request)
        cid = int(request.query.get("connection_id", ""))
        return web.json_response(await service.miniapp_buyer_conversation(
            current.telegram_id, request.match_info["buyer_id"], cid))

    async def buyer_paid_reply(request: web.Request) -> web.Response:
        if request.method == "PATCH":
            check_write_origin(request)
        current = identity(request)
        body = await json_body(request) if request.method == "PATCH" else None
        connection_id = body.get("connection_id") if body is not None else int(request.query.get("connection_id", ""))
        return web.json_response(await service.miniapp_buyer_paid_reply(
            current.telegram_id, request.match_info["buyer_id"], connection_id, body))

    async def buyer_profile(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        buyer_id = str(request.match_info.get("buyer_id") or "")
        body = await json_body(request)
        return web.json_response(await service.miniapp_buyer_profile_update(current.telegram_id, buyer_id, body))

    async def seller_account(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_seller_account(current.telegram_id))

    async def seller_reviews(request: web.Request) -> web.Response:
        current = identity(request)
        cursor = request.query.get("cursor")
        if cursor is not None and len(cursor) > 512:
            raise ValueError("invalid_review_cursor")
        return web.json_response(await service.miniapp_seller_reviews(current.telegram_id, cursor))

    async def seller_review_quality(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            connection_id = int(request.query["connection_id"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("invalid_connection_id") from None
        return web.json_response(await service.miniapp_review_quality(current.telegram_id, connection_id))

    async def seller_calendar(request: web.Request) -> web.Response:
        current = identity(request)
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id")) != 1:
            raise ValueError("invalid_connection_id")
        try:
            connection_id = int(request.query["connection_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_connection_id") from None
        if request.method == "POST":
            check_write_origin(request)
            payload = await json_body(request)
            result = await service.miniapp_seller_calendar_set(current.telegram_id, connection_id, payload)
        else:
            result = await service.miniapp_seller_calendar(current.telegram_id, connection_id)
        return web.json_response(result)

    async def sku_review_journal(request: web.Request) -> web.Response:
        current = identity(request)
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id")) != 1:
            raise ValueError("invalid_connection_id")
        try:
            connection_id = int(request.query["connection_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_connection_id") from None
        if request.method == "POST":
            check_write_origin(request)
            payload = await json_body(request)
            result = await service.miniapp_sku_journal_set(current.telegram_id, connection_id, payload)
        else:
            result = await service.miniapp_sku_journal(current.telegram_id, connection_id)
        return web.json_response(result)

    async def seller_transactions(request: web.Request) -> web.Response:
        current = identity(request)
        cursor = request.query.get("cursor")
        if cursor is not None and len(cursor) > 512:
            raise ValueError("invalid_transaction_cursor")
        return web.json_response(await service.miniapp_seller_transactions(current.telegram_id, cursor))

    async def item_promotion_options(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_promotion_options(
            current.telegram_id, request.match_info.get("item_id", "")
        ))

    async def deal_problem_templates(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_deal_problem_templates(
            current.telegram_id, request.match_info.get("deal_id", "")
        ))

    async def deal_problem_report(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"description", "problem_type_id", "request_id"}:
            raise ValueError("invalid_deal_problem")
        if (not isinstance(body.get("description"), str)
                or not isinstance(body.get("problem_type_id"), str)
                or not isinstance(body.get("request_id"), str)
                or not 10 <= len(body["description"]) <= 2000
                or not 1 <= len(body["problem_type_id"]) <= 128
                or not 16 <= len(body["request_id"]) <= 100):
            raise ValueError("invalid_deal_problem")
        request_id = body["request_id"]
        return web.json_response(await start_job(request,
            current.telegram_id, "deal_problem_report",
            lambda: service.miniapp_report_deal_problem(
                current.telegram_id, request.match_info.get("deal_id", ""), body["description"],
                body["problem_type_id"], request_id,
            ),
            idempotency_key=request_id,
        ), status=202)

    async def item_promotion_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"priority_status_id"}:
            raise ValueError("invalid_promotion_preview")
        status_id = body.get("priority_status_id")
        if not isinstance(status_id, str) or not status_id or len(status_id) > 128:
            raise ValueError("invalid_promotion_preview")
        return web.json_response(await service.miniapp_promotion_preview(
            current.telegram_id, request.match_info.get("item_id", ""), status_id
        ))

    async def deny_paid_promotion(telegram_id: int, action: str) -> web.Response:
        # Even starting a job can replay a historical success.
        if getattr(service, "repo", None) is not None:
            await asyncio.to_thread(authorize_job, telegram_id, action, JOB_FEATURES[action])
        return web.json_response({"error": "promotion_unavailable", "message": PROMOTION_NOTICE,
                                  "purchase_available": False}, status=409)
    async def item_promotion_purchase(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"confirmation_token", "request_id"}:
            raise ValueError("invalid_promotion_purchase")
        token = body.get("confirmation_token")
        request_id = body.get("request_id")
        if (not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token)
                or not isinstance(request_id, str) or not 16 <= len(request_id) <= 100):
            raise ValueError("invalid_promotion_purchase")
        return await deny_paid_promotion(current.telegram_id, "promotion_purchase")

    async def chat_send_image(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        if request.content_type != "multipart/form-data":
            raise ValueError("multipart_required")
        reader = await request.multipart()
        values: dict[str, str] = {}
        image_bytes = None
        image_mime = ""
        async for field in reader:
            name = str(field.name or "")
            if name not in {"request_id", "text", "image"} or name in values or (name == "image" and image_bytes is not None):
                raise ValueError("invalid_chat_image_form")
            if name == "image":
                image_mime = str(field.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
                chunks = []
                total = 0
                while True:
                    chunk = await field.read_chunk(size=65_536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 4 * 1024 * 1024:
                        raise ValueError("chat_image_too_large")
                    chunks.append(chunk)
                image_bytes = b"".join(chunks)
            else:
                value = await field.text()
                values[name] = value
                if len(value) > (1000 if name == "text" else 100):
                    raise ValueError("invalid_chat_image_form")
        if image_bytes is None or not values.get("request_id"):
            raise ValueError("invalid_chat_image_form")
        result = await service.miniapp_chat_send_image(
            current.telegram_id, request.match_info.get("chat_id", ""), image_bytes,
            image_mime, values.get("text", ""), values["request_id"],
        )
        # 403 — явный отказ Playerok: отправки не было, клиент показывает причину.
        status = 403 if result.get("status") == "refused" else 202
        return web.json_response(result, status=status)

    async def multi_store_inbox(request: web.Request) -> web.Response:
        actor=identity(request)
        if set(request.query)!={"connection_id"}:
            raise ValueError("invalid_inbox_stores")
        raw=request.query.getall("connection_id")
        if not 2<=len(raw)<=3 or not all(re.fullmatch(r"[1-9][0-9]{0,18}",value) for value in raw):
            raise ValueError("invalid_inbox_stores")
        result=await service.miniapp_multi_store_inbox(actor.telegram_id,[int(value) for value in raw])
        return web.json_response(result,headers={"Cache-Control":"no-store, private"})

    async def chats(request: web.Request) -> web.Response:
        current = identity(request)
        cursor = request.query.get("cursor")
        if cursor is not None and len(cursor) > 500:
            raise ValueError("invalid_chat_cursor")
        return web.json_response(await service.miniapp_chats(current.telegram_id, cursor))

    async def chat_detail(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_chat_detail(
            current.telegram_id, request.match_info.get("chat_id", "")
        ))

    async def chat_send(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        recipient = {}
        if set(body) == {"text", "request_id", "buyer_id", "connection_id", "confirm"}:
            if (body.pop("confirm") is not True or type(body["connection_id"]) is not int
                    or not isinstance(body["buyer_id"], str) or not body["buyer_id"]):
                raise ValueError("invalid_recipient")
            recipient = {key: body.pop(key) for key in ("buyer_id", "connection_id")}
        if set(body) != {"text", "request_id"} or not isinstance(body.get("text"), str) \
                or not isinstance(body.get("request_id"), str):
            raise ValueError("invalid_chat_message")
        result = await service.miniapp_chat_send(
            current.telegram_id, request.match_info.get("chat_id", ""),
            body["text"], body["request_id"], **recipient,
        )
        # 403 — явный отказ Playerok: сообщения не было, клиент показывает причину.
        status = 403 if result.get("status") == "refused" else 202
        return web.json_response(result, status=status)

    async def chat_mark_read(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body:
            raise ValueError("invalid_chat_read_payload")
        return web.json_response(await service.miniapp_chat_mark_read(
            current.telegram_id, request.match_info.get("chat_id", "")
        ))

    async def chat_mark_all_read(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body != {"confirm": True}:
            raise ValueError("invalid_chat_read_all_confirmation")
        result = await service.miniapp_chat_mark_all_read(current.telegram_id, confirm=True, limit=100)
        return web.json_response(result)

    async def compliance_review(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"kind", "text"} or body.get("kind") not in {"listing", "message"}                 or not isinstance(body.get("text"), str):
            raise ValueError("invalid_compliance_review")
        return web.json_response(await service.miniapp_compliance_review(
            current.telegram_id, kind=body["kind"], text=body["text"]))

    async def premium_estimate(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        return web.json_response(await service.miniapp_premium_estimate(current.telegram_id, body))

    async def business_risks(request: web.Request) -> web.Response:
        current = identity(request)
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id", [])) != 1:
            raise ValueError("invalid_business_risk_query")
        try:
            connection_id = int(request.query["connection_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_business_risk_query") from None
        return web.json_response(await service.miniapp_business_risks(current.telegram_id, connection_id))

    async def observed_deal_worklist(request: web.Request) -> web.Response:
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id")) != 1:
            raise ValueError("invalid_connection_id")
        current = identity(request)
        return web.json_response(await service.miniapp_observed_deal_worklist(
            current.telegram_id, int(request.query["connection_id"])))

    async def deal_evidence(request: web.Request) -> web.Response:
        if set(request.query) != {"connection_id", "deal_id"} or any(
                len(request.query.getall(key)) != 1 for key in request.query):
            raise ValueError("invalid_deal_evidence")
        actor = identity(request)
        return web.json_response(await service.miniapp_deal_evidence(
            actor.telegram_id, int(request.query["connection_id"]), request.query["deal_id"]))

    async def deal_deadlines(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_deal_deadlines(current.telegram_id))

    async def sales_heatmap(request: web.Request) -> web.Response:
        current = identity(request)
        raw_period = str(request.query.get("days", "30")).strip().lower()
        if raw_period == "all":
            days = None
        else:
            try:
                days = int(raw_period)
            except (TypeError, ValueError):
                raise ValueError("invalid_period") from None
            if days not in {7, 30, 90}:
                raise ValueError("invalid_period")
        return web.json_response(await service.miniapp_sales_heatmap(current.telegram_id, days))

    async def card_draft_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"seller_facts"} or not isinstance(body["seller_facts"], str):
            raise ValueError("invalid_card_draft")
        return web.json_response(await service.miniapp_card_draft_preview(
            current.telegram_id, request.match_info.get("item_id", ""), body["seller_facts"]))

    async def card_draft_confirm(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        token = body.get("confirmation_token")
        if set(body) != {"confirmation_token"} or not isinstance(token, str):
            raise ValueError("invalid_card_confirmation")
        return web.json_response(await service.miniapp_card_draft_confirm(current.telegram_id, token), status=202)

    async def seller_intelligence(request: web.Request) -> web.Response:
        current = identity(request)
        raw = request.query.get("connection_id", "")
        if (set(request.query) != {"connection_id"} or len(request.query.getall("connection_id", [])) != 1
                or not raw.isascii() or not raw.isdecimal() or not 1 <= len(raw) <= 16 or int(raw) <= 0):
            raise ValueError("invalid_forecast_query")
        return web.json_response(await service.miniapp_seller_intelligence(current.telegram_id, int(raw)))

    async def bulk_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"item_ids", "field", "value"} or not isinstance(body.get("item_ids"), list) \
                or not isinstance(body.get("field"), str) or not isinstance(body.get("value"), (str, int, float)):
            raise ValueError("invalid_bulk_payload")
        return web.json_response(await service.miniapp_bulk_preview(
            current.telegram_id, body["item_ids"], body["field"], str(body["value"])
        ))

    async def bulk_confirm(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        token = body.get("confirmation_token")
        if set(body) != {"confirmation_token"} or not isinstance(token, str) or not 16 <= len(token) <= 64:
            raise ValueError("invalid_bulk_confirmation")
        return web.json_response(await start_job(request,
            current.telegram_id, "bulk_edit", lambda: service.miniapp_bulk_confirm(current.telegram_id, token),
            idempotency_key=token,
        ), status=202)

    async def bulk_promotion_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        item_ids = body.get("item_ids")
        if (set(body) != {"item_ids"} or not isinstance(item_ids, list) or not 1 <= len(item_ids) <= 50
                or any(not isinstance(item_id, str) for item_id in item_ids)):
            raise ValueError("invalid_bulk_promotion_payload")
        return web.json_response(await service.miniapp_bulk_promotion_preview(current.telegram_id, item_ids))

    async def bulk_promotion_confirm(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        token, status_id, request_id = body.get("confirmation_token"), body.get("priority_status_id"), body.get("request_id")
        if (set(body) != {"confirmation_token", "priority_status_id", "request_id"}
                or not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token)
                or not isinstance(status_id, str) or not status_id or len(status_id) > 128
                or not isinstance(request_id, str) or not 16 <= len(request_id) <= 100):
            raise ValueError("invalid_bulk_promotion_confirmation")
        return await deny_paid_promotion(current.telegram_id, "bulk_promotion")

    async def key_lifecycle_get(request: web.Request) -> web.Response:
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id")) != 1:
            raise ValueError("invalid_key_lifecycle")
        actor=identity(request)
        return web.json_response(await service.miniapp_key_lifecycle(actor.telegram_id,int(request.query["connection_id"])))

    async def key_lifecycle_set(request: web.Request) -> web.Response:
        check_write_origin(request)
        actor=identity(request)
        body=await json_body(request)
        if set(body) != {"connection_id","generation","revision","mode","expiry_date"}:
            raise ValueError("invalid_key_lifecycle")
        cid=body.pop("connection_id")
        return web.json_response(await service.miniapp_key_lifecycle(actor.telegram_id,cid,body))

    async def account_key(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        target = body.get("connection_id")
        if (set(body) != {"api_key", "connection_id"} or not isinstance(body["api_key"], str)
                or (target is not None and (type(target) is not int or target <= 0))):
            raise ValueError("invalid_key_payload")
        reply = await service.submit_playerok_key(current.telegram_id, body["api_key"], target)
        return web.json_response({"ok": reply.text.startswith("✅"), "message": reply.text})

    async def account_switch(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"connection_id"} or isinstance(body["connection_id"], bool):
            raise ValueError("invalid_connection_payload")
        try:
            connection_id = int(body["connection_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_connection_payload") from None
        result = await asyncio.to_thread(
            service.miniapp_switch_connection, current.telegram_id, connection_id
        )
        return web.json_response(result)

    async def team_state(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(service.miniapp_team(current.telegram_id))

    async def team_invites(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(service.miniapp_team_invites(current.telegram_id))

    async def team_invite_respond(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        token = str(request.match_info.get("token", "")).strip()
        if len(token) != 32 or any(ch not in "0123456789abcdef" for ch in token):
            raise ValueError("invalid_team_invite_token")
        body = await json_body(request)
        if set(body) != {"accept"} or not isinstance(body.get("accept"), bool):
            raise ValueError("invalid_team_invite_response")
        return web.json_response(service.miniapp_team_invite_respond(
            current.telegram_id, token, body["accept"]))

    async def team_add(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"telegram_id", "role"} or isinstance(body.get("telegram_id"), bool) \
                or not isinstance(body.get("telegram_id"), int):
            raise ValueError("invalid_team_member_payload")
        member_telegram_id = body["telegram_id"]
        if member_telegram_id <= 0 or body.get("role") not in {"operator", "analyst"}:
            raise ValueError("Некорректный Telegram ID или роль сотрудника.")
        return web.json_response(service.miniapp_team_add(current.telegram_id, member_telegram_id, body["role"]), status=201)

    async def team_remove(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            member_id = int(request.match_info["member_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_team_member_id") from None
        return web.json_response(service.miniapp_team_remove(current.telegram_id, member_id))

    async def delivery_state(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_delivery_state(current.telegram_id))

    async def delivery_stock_observed(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            connection_id = int(request.query["connection_id"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("invalid_connection_id") from None
        return web.json_response(await service.miniapp_stock_observed(current.telegram_id, connection_id))

    async def delivery_auto_pause(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"enabled"} or not isinstance(body.get("enabled"), bool):
            raise ValueError("invalid_delivery_auto_pause_payload")
        return web.json_response(await service.miniapp_delivery_set_auto_pause(current.telegram_id, body["enabled"]))

    async def delivery_save(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"item_id", "payload"}:
            raise ValueError("invalid_delivery_template_payload")
        if not isinstance(body["item_id"], str) or not isinstance(body["payload"], str):
            raise ValueError("invalid_delivery_template_payload")
        if not 1 <= len(body["payload"].strip()) <= 8000:
            raise ValueError("invalid_delivery_template_payload")
        result = await service.miniapp_delivery_save_template(
            current.telegram_id, body["item_id"], body["payload"]
        )
        return web.json_response(result, status=201)

    async def delivery_toggle(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if (set(body) != {"item_id", "enabled"}
                or not isinstance(body.get("item_id"), str)
                or not isinstance(body.get("enabled"), bool)):
            raise ValueError("invalid_delivery_toggle_payload")
        return web.json_response(await service.miniapp_delivery_toggle_template(
            current.telegram_id, body["item_id"], body["enabled"]
        ))

    async def delivery_stock(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"item_id", "left"} or not isinstance(body.get("item_id"), str):
            raise ValueError("invalid_delivery_stock_payload")
        left = body["left"]
        if left is not None and (isinstance(left, bool) or not isinstance(left, int) or not 0 <= left <= 100000):
            raise ValueError("invalid_delivery_stock_payload")
        return web.json_response(await service.miniapp_delivery_set_limit(
            current.telegram_id, body["item_id"], left
        ))

    async def delivery_remove(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"item_id"} or not isinstance(body.get("item_id"), str):
            raise ValueError("invalid_delivery_remove_payload")
        return web.json_response(await service.miniapp_delivery_remove_template(
            current.telegram_id, body["item_id"]
        ))

    async def competitors(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_competitors(current.telegram_id))

    async def competitor_own_items(request: web.Request) -> web.Response:
        current = identity(request)
        query = request.query.get("q", "")
        return web.json_response(await service.miniapp_competitor_own_items(current.telegram_id, query))

    async def competitor_add(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) - {"url", "threshold_percent"} or not isinstance(body.get("url"), str):
            raise ValueError("invalid_competitor_payload")
        result = await service.miniapp_competitor_add(
            current.telegram_id, body["url"], body.get("threshold_percent", 5),
        )
        return web.json_response(result, status=201)

    async def competitor_toggle(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            watch_id = int(request.match_info["watch_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_competitor_id") from None
        body = await json_body(request)
        if set(body) != {"enabled"} or not isinstance(body.get("enabled"), bool):
            raise ValueError("invalid_competitor_toggle")
        return web.json_response(service.miniapp_competitor_toggle(current.telegram_id, watch_id, body["enabled"]))

    async def competitor_remove(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            watch_id = int(request.match_info["watch_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_competitor_id") from None
        return web.json_response(service.miniapp_competitor_remove(current.telegram_id, watch_id))

    async def competitor_history(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            watch_id = int(request.match_info["watch_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_competitor_id") from None
        data = await service.miniapp_competitors(current.telegram_id)
        item = next((row for row in data["items"] if row["id"] == watch_id), None)
        if item is None:
            return web.json_response({"error": "not_found", "message": "Наблюдение не найдено."}, status=404)
        return web.json_response({"id": watch_id, "history": item["history"]})

    async def competitor_rule_save(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            watch_id = int(request.match_info["watch_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_competitor_id") from None
        body = await json_body(request)
        result = await service.miniapp_competitor_save_rule(current.telegram_id, watch_id, body)
        return web.json_response(result)

    async def competitor_rule_remove(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            watch_id = int(request.match_info["watch_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_competitor_id") from None
        return web.json_response(service.miniapp_competitor_remove_rule(current.telegram_id, watch_id))

    async def competitor_recommendations(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_competitor_recommendations(current.telegram_id))

    async def competitor_apply(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            watch_id = int(request.match_info["watch_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_competitor_id") from None
        body = await json_body(request)
        if body:
            raise ValueError("invalid_competitor_apply_payload")
        return web.json_response(await service.miniapp_competitor_apply(current.telegram_id, watch_id), status=202)

    async def competitor_apply_batch(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        watch_ids = body.get("watch_ids")
        request_id = body.get("request_id")
        if (set(body) != {"watch_ids", "request_id"} or not isinstance(watch_ids, list)
                or not isinstance(request_id, str) or not 16 <= len(request_id) <= 100
                or not all(ch.isalnum() or ch in "_-" for ch in request_id)):
            raise ValueError("invalid_competitor_batch")
        return web.json_response(await start_job(request,
            current.telegram_id, "competitor_batch",
            lambda: service.miniapp_competitor_apply_batch(current.telegram_id, watch_ids),
            idempotency_key=request_id), status=202)

    async def listing_template_ticket(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        required_keys = {"mode", "game_id", "category_id", "obtaining_id"}
        allowed_keys = required_keys | {"option_ids", "data_fields"}
        if (not required_keys.issubset(body) or set(body) - allowed_keys
                or body.get("mode") not in {"create", "recreate"}
                or not all(isinstance(body.get(key), str) and body[key].strip()
                           for key in ("game_id", "category_id", "obtaining_id"))):
            raise ValueError("invalid_template_selection")
        option_ids = body.get("option_ids", [])
        if (not isinstance(option_ids, list) or len(option_ids) > 100
                or any(not isinstance(value, str) or not value.strip() or len(value) > 128
                       for value in option_ids)):
            raise ValueError("invalid_template_options")
        data_fields = body.get("data_fields", {})
        if (not isinstance(data_fields, dict) or len(data_fields) > 48
                or any(not isinstance(field_id, str) or not field_id.strip() or len(field_id) > 128
                       or not isinstance(value, str) or len(value) > 10_000
                       for field_id, value in data_fields.items())):
            raise ValueError("invalid_template_data_fields")
        mode = body["mode"]
        content = await service.miniapp_listing_template(
            current.telegram_id, mode, body["game_id"], body["category_id"], body["obtaining_id"],
            option_ids, data_fields,
        )
        token = secrets.token_urlsafe(32)
        filename = "playerok_create_template.xlsx" if mode == "create" else "playerok_recreate_template.xlsx"
        template_tickets[token] = (time.monotonic() + template_ticket_ttl, content, filename)
        asyncio.get_running_loop().call_later(template_ticket_ttl, template_tickets.pop, token, None)
        return web.json_response({"url": f"/download/listings/template/{token}", "filename": filename,
                                  "expires_in": template_ticket_ttl})

    async def listing_template_download(request: web.Request) -> web.Response:
        token = request.match_info.get("token", "")
        ticket = template_tickets.get(token)
        if ticket is None or ticket[0] <= time.monotonic():
            template_tickets.pop(token, None)
            return web.Response(status=410, text="Ссылка на шаблон истекла. Подготовьте шаблон заново.",
                                headers={"Cache-Control": "no-store, private"})
        _expires, content, filename = ticket
        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            # Telegram WebApp.downloadFile expects an explicit origin permission.
            "Access-Control-Allow-Origin": "https://web.telegram.org",
            "Vary": "Origin",
        }
        # Telegram Android uses a GET to inspect the MIME type and size before
        # DownloadManager makes a separate GET. Both require the same capability.
        if request.method == "HEAD":
            headers["Content-Length"] = str(len(content))
            return web.Response(status=200, headers=headers,
                                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        return web.Response(body=content,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=headers)

    async def listing_template(request: web.Request) -> web.Response:
        current = identity(request)
        mode = request.query.get("mode", "create")
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_template_mode")
        data = await service.miniapp_listing_template(current.telegram_id, mode)
        filename = "playerok_create_template.xlsx" if mode == "create" else "playerok_recreate_template.xlsx"
        return web.Response(body=data,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store, private"})

    async def listing_upload(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        if request.content_type != "multipart/form-data":
            raise ValueError("multipart_required")
        reader = await request.multipart()
        mode = ""
        payload = None
        filename = ""
        async for part in reader:
            if part.name == "mode":
                mode = (await part.text()).strip()
            elif part.name == "file":
                filename = str(part.filename or "")[:180]
                if not filename.lower().endswith(".xlsx"):
                    raise ValueError("xlsx_required")
                payload = bytes(await part.read(decode=False))
                if len(payload) > 5 * 1024 * 1024:
                    raise ValueError("upload_too_large")
        if mode not in {"create", "recreate"} or not payload:
            raise ValueError("invalid_listing_upload")
        result = await service.miniapp_listing_prepare(current.telegram_id, mode, payload)
        return web.json_response(result, status=201)

    async def listing_cancel(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        token = body.get("confirmation_token")
        if set(body) != {"confirmation_token"} or not isinstance(token, str):
            raise ValueError("invalid_listing_confirmation")
        return web.json_response(await service.miniapp_excel_listing_cancel(current.telegram_id, token))

    async def listing_confirm(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        token = body.get("confirmation_token")
        if set(body) != {"confirmation_token"} or not isinstance(token, str) or not 8 <= len(token) <= 32:
            raise ValueError("invalid_listing_confirmation")
        return web.json_response(await start_job(request,
            current.telegram_id, "excel_listing",
            lambda: service.miniapp_excel_listing_confirm(current.telegram_id, token),
            idempotency_key=token), status=202)

    async def delivery_stock_import(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request, max_bytes=2_050_000)
        if set(body) - {"lot"} != {"item_id", "entries", "connection_id"} or type(body.get("connection_id")) is not int \
                or body["connection_id"] <= 0 or not isinstance(body.get("item_id"), str) \
                or not isinstance(body.get("entries"), str) or len(body["entries"]) > 2_000_000:
            raise ValueError("invalid_delivery_stock_import")
        options = {"lot": StockLot.parse(body["lot"])} if "lot" in body else {}
        result = await service.miniapp_delivery_stock_import(current.telegram_id, body["item_id"], body["entries"],
                                                             body["connection_id"], **options)
        return web.json_response(result, status=201)

    async def delivery_stock_clear(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"item_id"} or not isinstance(body.get("item_id"), str):
            raise ValueError("invalid_delivery_stock_template")
        return web.json_response(await service.miniapp_delivery_stock_clear(
            current.telegram_id, body["item_id"]
        ))

    async def delivery_stock_remove(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"stock_id"} or isinstance(body.get("stock_id"), bool) or not isinstance(body.get("stock_id"), int):
            raise ValueError("invalid_delivery_stock_id")
        return web.json_response(await service.miniapp_delivery_stock_remove(current.telegram_id, body["stock_id"]))

    async def price_queue(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await asyncio.to_thread(service.miniapp_price_queue, current.telegram_id))

    async def price_set(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"item_id", "price"}:
            raise ValueError("invalid_price_payload")
        result = await service.miniapp_set_price(current.telegram_id, body["item_id"], body["price"])
        return web.json_response(result, status=202)

    async def relist_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) - {"limit"} or ("limit" in body and
                                     (type(body["limit"]) is not int or not 1 <= body["limit"] <= 20)):
            raise ValueError("Лимит EXPIRED должен быть целым числом от 1 до 20.")
        return web.json_response(await service.miniapp_relist_preview(current.telegram_id, **body))

    async def relist_start(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        token = body.get("confirmation_token")
        if not isinstance(token, str) or not 20 <= len(token) <= 128:
            raise ValueError("invalid_confirmation_token")
        return web.json_response(await start_job(request,
            current.telegram_id, "relist", lambda: service.miniapp_relist_run(current.telegram_id, token),
            idempotency_key=token), status=202)

    async def recreate_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        return web.json_response(await service.miniapp_recreate_preview(current.telegram_id))

    async def recreate_confirm(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        token = body.get("confirmation_token")
        if not isinstance(token, str) or not 20 <= len(token) <= 128:
            raise ValueError("explicit_confirmation_required")
        return web.json_response(await start_job(request,
            current.telegram_id, "recreate", lambda: service.miniapp_recreate_confirm(current.telegram_id, token),
            idempotency_key=token), status=202)

    async def recreate_cancel(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        return web.json_response(service.miniapp_recreate_cancel(current.telegram_id))

    async def plugins(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(service.miniapp_plugins(current.telegram_id))

    async def plugin_kosell_connect(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request, max_bytes=2048)
        if set(body) != {"api_key"} or not isinstance(body.get("api_key"), str):
            raise ValueError("invalid_plugin_credentials")
        result = await service.miniapp_plugin_kosell_connect(current.telegram_id, body["api_key"])
        return web.json_response(result, status=201)

    async def plugin_yupay_connect(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request, max_bytes=2048)
        if set(body) != {"api_key"} or not isinstance(body.get("api_key"), str):
            raise ValueError("invalid_yupay_credentials")
        result = await service.miniapp_plugin_yupay_connect(current.telegram_id, body["api_key"])
        return web.json_response(result, status=201)

    async def plugin_yupay_disconnect(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body:
            raise ValueError("invalid_yupay_disconnect")
        return web.json_response(service.miniapp_plugin_disconnect(current.telegram_id, "yupay_reseller"))

    async def owner_yupay_evidence(request: web.Request) -> web.Response:
        current = identity(request)
        check_write_origin(request)
        service.perms.require_owner(current.telegram_id)
        if request.query:
            raise ValueError("unexpected_query")
        body = await json_body(request, max_bytes=256, unique_fields=True)
        if body != {"action": "check_my_saved_yupay_roblox_catalog_only"}:
            raise ValueError("explicit_owner_action_required")
        return web.json_response(await service.miniapp_owner_yupay_evidence(current.telegram_id))

    async def plugin_yupay_me(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_yupay_me(current.telegram_id))

    async def plugin_yupay_catalog(request: web.Request) -> web.Response:
        current = identity(request)
        force_refresh = request.query.get("refresh") == "1"
        game = request.query.get("game")
        if game is not None:
            from modules.provider_comparison import SUPPORTED_GAMES
            from modules.yupay_catalog import CATALOGUE_GAME
            if game != CATALOGUE_GAME and game not in SUPPORTED_GAMES:
                raise ValueError("unknown_game")
        return web.json_response(await service.miniapp_plugin_yupay_catalog(
            current.telegram_id, force_refresh=force_refresh, **({"game": game} if game else {})))

    async def plugin_yupay_estimate(request: web.Request) -> web.Response:
        current = identity(request)
        check_write_origin(request)
        if request.query:
            raise ValueError("unexpected_query")
        body = await json_body(request, max_bytes=2048, unique_fields=True)
        return web.json_response(await service.miniapp_plugin_yupay_estimate(current.telegram_id, body))

    async def plugin_foxreload_connect(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request, max_bytes=2048)
        if set(body) != {"api_key"} or not isinstance(body.get("api_key"), str):
            raise ValueError("invalid_foxreload_credentials")
        result = await service.miniapp_plugin_foxreload_connect(current.telegram_id, body["api_key"])
        return web.json_response(result, status=201)

    async def plugin_foxreload_disconnect(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body:
            raise ValueError("invalid_foxreload_disconnect")
        return web.json_response(service.miniapp_plugin_disconnect(current.telegram_id, "foxreload_rest"))

    async def plugin_foxreload_me(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_foxreload_me(current.telegram_id))

    async def plugin_foxreload_catalog(request: web.Request) -> web.Response:
        current = identity(request)
        force_refresh = request.query.get("refresh") == "1"
        game = request.query.get("game")
        if game is not None and len(game) > 80:
            raise ValueError("invalid_game")
        return web.json_response(await service.miniapp_plugin_foxreload_catalog(
            current.telegram_id, game=game, force_refresh=force_refresh))

    async def plugin_foxreload_category_products(request: web.Request) -> web.Response:
        current = identity(request)
        category_id = request.match_info.get("category_id", "")
        force_refresh = request.query.get("refresh") == "1"
        return web.json_response(await service.miniapp_plugin_foxreload_category_products(
            current.telegram_id, category_id, force_refresh=force_refresh))

    async def plugin_resellcodes_connect(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request, max_bytes=2048)
        if set(body) != {"api_key"} or not isinstance(body.get("api_key"), str):
            raise ValueError("invalid_resellcodes_credentials")
        result = await service.miniapp_plugin_resellcodes_connect(current.telegram_id, body["api_key"])
        return web.json_response(result, status=201)

    async def plugin_resellcodes_disconnect(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body:
            raise ValueError("invalid_resellcodes_disconnect")
        return web.json_response(service.miniapp_plugin_disconnect(current.telegram_id, "resellcodes_rest"))

    async def plugin_resellcodes_me(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_resellcodes_me(current.telegram_id))

    async def plugin_resellcodes_catalog(request: web.Request) -> web.Response:
        current = identity(request)
        force_refresh = request.query.get("refresh") == "1"
        game = request.query.get("game")
        family = request.query.get("family", "topups")
        if game is not None and len(game) > 80:
            raise ValueError("invalid_game")
        return web.json_response(await service.miniapp_plugin_resellcodes_catalog(
            current.telegram_id, game=game, family=family, force_refresh=force_refresh))

    async def plugin_resellcodes_category_offers(request: web.Request) -> web.Response:
        current = identity(request)
        category_id = request.match_info.get("category_id", "")
        family = request.query.get("family", "topups")
        force_refresh = request.query.get("refresh") == "1"
        return web.json_response(await service.miniapp_plugin_resellcodes_category_offers(
            current.telegram_id, category_id, family=family, force_refresh=force_refresh))

    async def plugin_g2bulk_catalog(request: web.Request) -> web.Response:
        current = identity(request)
        force_refresh = request.query.get("refresh") == "1"
        return web.json_response(await service.miniapp_plugin_g2bulk_catalog(
            current.telegram_id, force_refresh=force_refresh))

    async def steam_gifts(request: web.Request) -> web.Response:
        actor = identity(request).telegram_id
        detail = "appid" in request.match_info
        if len(request.query) != len(set(request.query)) or (detail and request.query):
            raise ValueError("invalid_parameters")
        params = {"appid": request.match_info["appid"]} if detail else dict(request.query)
        return web.json_response(await service.miniapp_steam_gifts(actor, "detail" if detail else "search", params))

    async def steamru_catalog(request: web.Request, family: str) -> web.Response:
        actor = identity(request).telegram_id
        detail = "appid" in request.match_info
        if len(request.query) != len(set(request.query)) or (detail and set(request.query) != {"shop"}):
            raise ValueError("invalid_parameters")
        params = dict(request.query)
        if detail:
            params["appid"] = request.match_info["appid"]
        return web.json_response(await service.miniapp_steamru_gifts(actor, "detail" if detail else "search", params, family=family))

    async def steamru_gifts(request: web.Request) -> web.Response:
        return await steamru_catalog(request, "gifts")

    async def steamru_keys(request: web.Request) -> web.Response:
        return await steamru_catalog(request, "keys")

    async def plugin_supplier_item(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        return web.json_response(await service.miniapp_supplier_item(current.telegram_id, await json_body(request)))

    async def plugin_refresh_prices(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        return web.json_response(await service.miniapp_refresh_prices(current.telegram_id, await json_body(request)))

    async def plugin_comparison_catalog(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        return web.json_response(await service.miniapp_comparison_catalog(
            current.telegram_id, await json_body(request)))

    async def plugin_provider_comparison(request: web.Request) -> web.Response:
        current = identity(request)
        game = request.query.get("game", "PUBG Mobile")
        if not 1 <= len(game) <= 64:
            raise ValueError("invalid_comparison_game")
        g2bulk_currency = request.query.get("g2bulk_currency") or None
        if g2bulk_currency is not None and g2bulk_currency.upper() not in {"USD", "RUB"}:
            raise ValueError("invalid_g2bulk_currency")
        return web.json_response(service.miniapp_plugin_provider_comparison(
            current.telegram_id, game, g2bulk_currency))

    async def plugin_kosell_disconnect(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body:
            raise ValueError("invalid_plugin_disconnect")
        return web.json_response(service.miniapp_plugin_disconnect(current.telegram_id, "kosell_rentals"))

    async def plugin_operations(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(service.miniapp_plugin_operations(current.telegram_id, 30))

    async def plugin_kosell_mappings(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_kosell_mappings(current.telegram_id))

    async def plugin_kosell_mapping_add(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"playerok_item_id", "kosell_product_id", "duration_hours", "currency"}:
            raise ValueError("invalid_kosell_mapping")
        if (not isinstance(body["playerok_item_id"], str) or not body["playerok_item_id"].strip()
                or isinstance(body["kosell_product_id"], bool) or not isinstance(body["kosell_product_id"], int)
                or isinstance(body["duration_hours"], bool) or not isinstance(body["duration_hours"], int)
                or body["currency"] not in {"RUB", "USD"}):
            raise ValueError("invalid_kosell_mapping")
        return web.json_response(await service.miniapp_plugin_kosell_mapping_add(current.telegram_id, body), status=201)

    async def plugin_kosell_mapping_remove(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        item_id = str(request.match_info.get("item_id", ""))
        if not 1 <= len(item_id) <= 128 or any(ch in item_id for ch in ("/", "\\", "\x00")):
            raise ValueError("invalid_kosell_mapping_item")
        return web.json_response(service.miniapp_plugin_kosell_mapping_remove(current.telegram_id, item_id))

    async def plugin_operation_retry(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"confirm"} or body.get("confirm") is not True:
            raise ValueError("explicit_plugin_operation_retry_confirmation_required")
        operation_key = str(request.match_info.get("operation_key", ""))
        if not is_uuid(operation_key):
            raise ValueError("invalid_plugin_operation_key")
        return web.json_response(await start_job(request, current.telegram_id, "plugin_kosell_operation_retry",
            lambda: service.miniapp_plugin_kosell_operation_retry(current.telegram_id, operation_key),
            idempotency_key=operation_key), status=202)

    async def plugin_kosell_balance(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_kosell_balance(current.telegram_id))

    async def plugin_kosell_catalog(request: web.Request) -> web.Response:
        current = identity(request)
        search = request.query.get("search", "")[:100]
        currency = request.query.get("currency", "RUB").upper()
        force_refresh = request.query.get("refresh", "0").lower() in {"1", "true", "yes"}
        return web.json_response(await service.miniapp_plugin_kosell_catalog(
            current.telegram_id, search, currency, force_refresh=force_refresh
        ))

    async def plugin_kosell_quote(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            product_id, hours = int(request.query.get("product_id", "0")), int(request.query.get("hours", "0"))
        except (ValueError, TypeError):
            raise ValueError("invalid_kosell_quote") from None
        return web.json_response(await service.miniapp_plugin_kosell_quote(current.telegram_id, product_id, hours))

    async def plugin_kosell_rent_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"product_id", "hours", "currency"}:
            raise ValueError("invalid_kosell_rent_preview")
        if (isinstance(body["product_id"], bool) or not isinstance(body["product_id"], int)
                or isinstance(body["hours"], bool) or not isinstance(body["hours"], int)
                or body["currency"] not in {"RUB", "USD"}):
            raise ValueError("invalid_kosell_rent_preview")
        return web.json_response(await service.miniapp_plugin_kosell_rent_preview(
            current.telegram_id, body["product_id"], body["hours"], body["currency"]))

    async def plugin_kosell_rent(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"confirmation_token", "request_id", "max_price"}:
            raise ValueError("invalid_kosell_rent")
        if (not isinstance(body["confirmation_token"], str)
                or not re.fullmatch(r"[a-f0-9]{32}", body["confirmation_token"])
                or not is_uuid(body["request_id"])):
            raise ValueError("invalid_kosell_rent")
        cap = normalize_kosell_cap(body["max_price"])
        return web.json_response(await start_job(request, current.telegram_id, "plugin_kosell_rent",
            lambda: service.miniapp_plugin_kosell_rent(current.telegram_id, body["confirmation_token"],
                                                       body["request_id"], cap),
            idempotency_key=body["request_id"]), status=202)

    async def plugin_kosell_fulfillment_retry(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"confirm"} or body.get("confirm") is not True:
            raise ValueError("explicit_fulfillment_retry_confirmation_required")
        deal_id = str(request.match_info.get("deal_id", ""))
        if not 1 <= len(deal_id) <= 160 or any(ch in deal_id for ch in ("/", "\\", "\x00")):
            raise ValueError("invalid_kosell_fulfillment_deal")
        return web.json_response(await start_job(request, current.telegram_id, "kosell_fulfillment_retry",
            lambda: service.miniapp_plugin_kosell_fulfillment_retry(current.telegram_id, deal_id),
            idempotency_key=deal_id), status=202)

    async def plugin_kosell_offline_status(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_kosell_offline_status(current.telegram_id))

    async def plugin_kosell_offline_catalog(request: web.Request) -> web.Response:
        current = identity(request)
        search = request.query.get("search", "")[:100]
        return web.json_response(await service.miniapp_plugin_kosell_offline_catalog(current.telegram_id, search))

    async def plugin_kosell_offline_library(request: web.Request) -> web.Response:
        current = identity(request)
        buyer_ref = request.query.get("buyer_ref") or None
        result = await service.miniapp_plugin_kosell_offline_library(current.telegram_id, buyer_ref)
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    async def plugin_kosell_offline_buyers(request: web.Request) -> web.Response:
        current = identity(request)
        search = request.query.get("search", "")[:128]
        before_raw = request.query.get("before")
        if before_raw and not before_raw.isdigit():
            raise ValueError("invalid_kosell_offline_buyers_cursor")
        before = int(before_raw) if before_raw else None
        result = await service.miniapp_plugin_kosell_offline_buyers(current.telegram_id, search, before)
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    async def plugin_kosell_offline_account(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            product_id = int(request.query.get("product_id", "0"))
        except (TypeError, ValueError):
            raise ValueError("invalid_kosell_offline_product_id") from None
        buyer_ref = request.query.get("buyer_ref", "")
        result = await service.miniapp_plugin_kosell_offline_account(current.telegram_id, product_id, buyer_ref)
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    async def plugin_kosell_offline_quote(request: web.Request) -> web.Response:
        current = identity(request)
        currency = request.query.get("currency", "RUB").upper()
        if currency not in {"RUB", "USD"}:
            raise ValueError("invalid_kosell_offline_currency")
        return web.json_response(await service.miniapp_plugin_kosell_offline_quote(current.telegram_id, currency))

    async def plugin_kosell_offline_purchase(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"quote_id", "request_id", "confirm"} or body.get("confirm") is not True:
            raise ValueError("explicit_offline_subscription_purchase_confirmation_required")
        quote_id, request_id = str(body.get("quote_id") or ""), body.get("request_id")
        if not 1 <= len(quote_id) <= 200 or not is_uuid(request_id):
            raise ValueError("invalid_kosell_offline_purchase")
        return web.json_response(await start_job(request, current.telegram_id, "kosell_offline_subscription_purchase",
            lambda: service.miniapp_plugin_kosell_offline_purchase(current.telegram_id, quote_id, request_id),
            idempotency_key=request_id), status=202)

    async def plugin_kosell_offline_auto_renew(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"enabled", "confirm"} or body.get("confirm") is not True or not isinstance(body.get("enabled"), bool):
            raise ValueError("explicit_offline_auto_renew_confirmation_required")
        return web.json_response(await service.miniapp_plugin_kosell_offline_auto_renew(
            current.telegram_id, body["enabled"]))

    async def plugin_kosell_offline_mappings(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_kosell_offline_mappings(current.telegram_id))

    async def plugin_kosell_offline_mapping_add(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"playerok_item_id", "kosell_product_id"}:
            raise ValueError("invalid_kosell_offline_mapping")
        if (not isinstance(body["playerok_item_id"], str) or isinstance(body["kosell_product_id"], bool)
                or not isinstance(body["kosell_product_id"], int) or body["kosell_product_id"] <= 0):
            raise ValueError("invalid_kosell_offline_mapping")
        result = await service.miniapp_plugin_kosell_offline_mapping_add(current.telegram_id, body)
        return web.json_response(result, status=201)

    async def plugin_kosell_offline_mapping_remove(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        item_id = str(request.match_info.get("item_id", ""))
        if not 1 <= len(item_id) <= 128 or any(ch in item_id for ch in ("/", "\\", "\x00")):
            raise ValueError("invalid_kosell_offline_mapping_item")
        return web.json_response(service.miniapp_plugin_kosell_offline_mapping_remove(current.telegram_id, item_id))

    async def plugin_kosell_offline_fulfillment_retry(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body != {"confirm": True}:
            raise ValueError("explicit_offline_fulfillment_retry_confirmation_required")
        deal_id = str(request.match_info.get("deal_id", ""))
        if not 1 <= len(deal_id) <= 160 or any(ch in deal_id for ch in ("/", "\\", "\x00")):
            raise ValueError("invalid_kosell_offline_fulfillment_deal")
        return web.json_response(await start_job(request, current.telegram_id, "kosell_offline_fulfillment_retry",
            lambda: service.miniapp_plugin_kosell_offline_fulfillment_retry(current.telegram_id, deal_id),
            idempotency_key=deal_id), status=202)

    async def plugin_kosell_offline_guard_rules(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            issue_id = int(request.match_info.get("issue_id", "0"))
        except (TypeError, ValueError):
            raise ValueError("invalid_kosell_offline_issue_id") from None
        buyer_ref = request.query.get("buyer_ref", "")
        response = web.json_response(await service.miniapp_plugin_kosell_offline_guard_rules(
            current.telegram_id, issue_id, buyer_ref))
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    async def plugin_kosell_offline_guard(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"buyer_ref", "request_id"} or not is_uuid(body.get("request_id")):
            raise ValueError("invalid_kosell_offline_guard_request")
        try:
            issue_id = int(request.match_info.get("issue_id", "0"))
        except (TypeError, ValueError):
            raise ValueError("invalid_kosell_offline_issue_id") from None
        result = await service.miniapp_plugin_kosell_offline_guard(
            current.telegram_id, issue_id, str(body["buyer_ref"]), body["request_id"])
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    async def plugin_kosell_active(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_kosell_active(current.telegram_id))

    def valid_rental_uid(request: web.Request) -> str:
        value = str(request.match_info.get("rental_uid", ""))
        if not 1 <= len(value) <= 160 or any(ch in value for ch in ("/", "\\", "\x00")):
            raise ValueError("invalid_rental_uid")
        return value

    async def plugin_kosell_delivery(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_kosell_delivery(current.telegram_id, valid_rental_uid(request)))

    async def plugin_kosell_credentials(request: web.Request) -> web.Response:
        current = identity(request)
        result = await service.miniapp_plugin_kosell_credentials(current.telegram_id, valid_rental_uid(request))
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    async def plugin_kosell_extend_quote(request: web.Request) -> web.Response:
        current = identity(request)
        try:
            hours = int(request.query.get("hours", "0"))
        except (ValueError, TypeError):
            raise ValueError("invalid_kosell_extend_quote") from None
        return web.json_response(await service.miniapp_plugin_kosell_extend_quote(
            current.telegram_id, valid_rental_uid(request), hours))

    async def plugin_kosell_extend_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"hours", "currency"}:
            raise ValueError("invalid_kosell_extend_preview")
        if (isinstance(body["hours"], bool) or not isinstance(body["hours"], int)
                or body["currency"] not in {"RUB", "USD"}):
            raise ValueError("invalid_kosell_extend_preview")
        return web.json_response(await service.miniapp_plugin_kosell_extend_preview(
            current.telegram_id, valid_rental_uid(request), body["hours"], body["currency"]))

    async def plugin_kosell_extend(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"confirmation_token", "request_id", "max_price"}:
            raise ValueError("invalid_kosell_extend")
        if (not isinstance(body["confirmation_token"], str)
                or not re.fullmatch(r"[a-f0-9]{32}", body["confirmation_token"])
                or not is_uuid(body["request_id"])):
            raise ValueError("invalid_kosell_extend")
        rental_uid = valid_rental_uid(request)
        cap = normalize_kosell_cap(body["max_price"])
        return web.json_response(await start_job(request, current.telegram_id, "plugin_kosell_extend",
            lambda: service.miniapp_plugin_kosell_extend(current.telegram_id, body["confirmation_token"],
                                                          body["request_id"], cap, expected_rental_uid=rental_uid),
            idempotency_key=body["request_id"]), status=202)

    async def plugin_kosell_terminate(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"request_id", "confirm"} or body.get("confirm") is not True:
            raise ValueError("explicit_termination_confirmation_required")
        request_id = body["request_id"]
        if not is_uuid(request_id):
            raise ValueError("invalid_kosell_terminate")
        rental_uid = valid_rental_uid(request)
        return web.json_response(await start_job(request, current.telegram_id, "plugin_kosell_terminate",
            lambda: service.miniapp_plugin_kosell_terminate(current.telegram_id, rental_uid, request_id),
            idempotency_key=request_id), status=202)

    async def plugin_kosell_rotate_password_status(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_kosell_rotate_password_status(
            current.telegram_id, valid_rental_uid(request)))

    async def plugin_kosell_rotate_password(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if (set(body) != {"request_id", "confirm"} or body.get("confirm") is not True
                or not isinstance(body.get("request_id"), str) or not is_uuid(body["request_id"])):
            raise ValueError("invalid_kosell_rotate_password")
        rental_uid = valid_rental_uid(request)
        return web.json_response(await start_job(request, current.telegram_id, "kosell_rotate_password",
            lambda: service.miniapp_plugin_kosell_rotate_password(
                current.telegram_id, rental_uid, body["request_id"], confirm=True),
            idempotency_key=body["request_id"]), status=202)

    async def plugin_kosell_full_logout_status(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_plugin_kosell_full_logout_status(
            current.telegram_id, valid_rental_uid(request)))

    async def plugin_kosell_full_logout(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"confirm", "request_id"} or body.get("confirm") is not True or not isinstance(body.get("request_id"), str) or not is_uuid(body["request_id"]):
            raise ValueError("explicit_kosell_full_logout_confirmation_required")
        rental_uid = valid_rental_uid(request)
        return web.json_response(await start_job(request, current.telegram_id, "kosell_full_logout",
            lambda: service.miniapp_plugin_kosell_full_logout(current.telegram_id, rental_uid, body["request_id"]),
            idempotency_key=body["request_id"]), status=202)

    async def plugin_kosell_rockstar_code(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"request_id"} or not isinstance(body.get("request_id"), str) or not is_uuid(body["request_id"]):
            raise ValueError("invalid_kosell_rockstar_code")
        rental_uid = valid_rental_uid(request)
        result = await service.miniapp_plugin_kosell_rockstar_code(current.telegram_id, rental_uid, body["request_id"])
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    async def plugin_kosell_guard(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"request_id"} or not is_uuid(body.get("request_id")):
            raise ValueError("invalid_kosell_guard_request")
        result = await service.miniapp_plugin_kosell_guard(current.telegram_id, valid_rental_uid(request), body["request_id"])
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    async def automations(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_automations(current.telegram_id))

    async def automation_history(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_automation_history(current.telegram_id))

    async def workflow_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request, max_bytes=16_384)
        if set(body) != {"connection_id", "settings", "sample"}:
            raise ValueError("invalid_automation_payload")
        return web.json_response(await service.miniapp_workflow_preview(
            current.telegram_id, body["connection_id"], body["settings"], body["sample"]))

    async def automation_create(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"type", "settings"}:
            raise ValueError("invalid_automation_payload")
        task_type = body.get("type")
        settings = body.get("settings")
        allowed_settings = (
            {"interval_minutes", "limit"} if task_type == "relist_expired"
            else {"interval_minutes", "per_run", "per_day", "quarantine_hours"}
            if task_type == "recreate_auto"
            else {"item_id", "percent", "interval_hours", "min_price", "min_profit"}
            if task_type == "auto_discount"
            else {"trigger", "item_id", "buyer_id", "min_price", "max_price", "message", "actions"}
            if task_type == "event_workflow" else set()
        )
        if (not isinstance(settings, dict) or not allowed_settings
                or not set(settings).issubset(allowed_settings)):
            raise ValueError("invalid_automation_payload")
        if task_type == "auto_discount" and not {"item_id", "percent", "interval_hours", "min_price"}.issubset(settings):
            raise ValueError("invalid_automation_payload")
        if task_type == "auto_discount":
            item_id = settings.get("item_id")
            if (not isinstance(item_id, str) or not item_id.strip() or item_id != item_id.strip()
                    or len(item_id) > 128 or any(ch.isspace() for ch in item_id)):
                raise ValueError("invalid_automation_payload")
            for key in ("percent", "interval_hours", "min_price"):
                value = settings.get(key)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError("invalid_automation_payload")
            min_profit = settings.get("min_profit")
            if min_profit is not None and (isinstance(min_profit, bool) or not isinstance(min_profit, int)):
                raise ValueError("invalid_automation_payload")
        return web.json_response(await service.miniapp_create_automation(current.telegram_id, task_type, settings), status=201)

    async def automation_change(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            task_id = int(request.match_info["task_id"])
        except (ValueError, TypeError):
            raise ValueError("invalid_task_id") from None
        body = await json_body(request)
        if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
            raise ValueError("invalid_automation_payload")
        return web.json_response(await service.miniapp_change_automation(
            current.telegram_id, task_id, enabled=body["enabled"]))

    async def automation_delete(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            task_id = int(request.match_info["task_id"])
        except (ValueError, TypeError):
            raise ValueError("invalid_task_id") from None
        return web.json_response(await service.miniapp_change_automation(current.telegram_id, task_id, delete=True))

    async def listing_catalog_games(request: web.Request) -> web.Response:
        current = identity(request)
        query = request.query.get("q", "")
        mode = request.query.get("mode", "create")
        return web.json_response(await service.miniapp_listing_catalog_games(current.telegram_id, query, mode))

    async def listing_catalog_categories(request: web.Request) -> web.Response:
        current = identity(request)
        mode = request.query.get("mode", "create")
        return web.json_response(await service.miniapp_listing_catalog_categories(
            current.telegram_id, request.match_info.get("game_id", ""), mode))

    async def listing_catalog_options(request: web.Request) -> web.Response:
        current = identity(request)
        mode = request.query.get("mode", "create")
        return web.json_response(await service.miniapp_listing_catalog_options(
            current.telegram_id, request.match_info.get("category_id", ""), mode))

    async def listing_catalog_obtaining(request: web.Request) -> web.Response:
        current = identity(request)
        mode = request.query.get("mode", "create")
        return web.json_response(await service.miniapp_listing_catalog_obtaining(
            current.telegram_id, request.match_info.get("category_id", ""), mode))

    async def listing_catalog_data_fields(request: web.Request) -> web.Response:
        current = identity(request)
        mode = request.query.get("mode", "create")
        obtaining_id = request.query.get("obtaining_id", "")
        return web.json_response(await service.miniapp_listing_catalog_data_fields(
            current.telegram_id, request.match_info.get("category_id", ""), obtaining_id, mode))

    async def listing_rules(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_listing_rules(current.telegram_id))

    async def listing_rule_preview(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        return web.json_response(await service.miniapp_listing_preview(current.telegram_id, body))

    async def listing_rule_confirm(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if set(body) != {"confirmation_token"}:
            raise ValueError("invalid_listing_confirmation")
        token = body.get("confirmation_token")
        if not isinstance(token, str) or not 20 <= len(token) <= 128:
            raise ValueError("invalid_listing_confirmation")
        return web.json_response(await service.miniapp_listing_confirm(current.telegram_id, token), status=201)

    async def listing_rule_change(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            task_id = int(request.match_info["task_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_task_id") from None
        body = await json_body(request)
        if set(body) != {"action"} or body.get("action") not in {"pause", "resume"}:
            raise ValueError("invalid_listing_rule_action")
        return web.json_response(await service.miniapp_change_listing_rule(current.telegram_id, task_id, body["action"]))

    async def listing_rule_delete(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        try:
            task_id = int(request.match_info["task_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_task_id") from None
        return web.json_response(await service.miniapp_change_listing_rule(current.telegram_id, task_id, "delete"))

    async def job_status(request: web.Request) -> web.Response:
        current = identity(request)
        result = jobs.get(current.telegram_id, request.match_info["job_id"],
                          authorize=lambda job: job_access(current.telegram_id, job))
        if result is None:
            return web.json_response({"error": "job_not_found", "message": "Задание не найдено."}, status=404)
        return web.json_response(result)

    async def notifications(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_notification_settings(current.telegram_id))

    async def notifications_update(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        allowed = {"sales", "refunds", "messages", "competitors", "radar", "deadlines", "digest_enabled",
                   "digest_hour", "digest_minute", "timezone"}
        if not body or not set(body).issubset(allowed):
            raise ValueError("invalid_notification_settings")
        return web.json_response(await service.miniapp_update_notification_settings(current.telegram_id, body))

    async def notifications_test(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body:
            raise ValueError("invalid_test_notification_payload")
        return web.json_response(await service.miniapp_send_test_notification(current.telegram_id))

    async def support_snapshot(request: web.Request) -> web.Response:
        actor = identity(request)
        if set(request.query) != {"connection_id"} or len(request.query.getall("connection_id", [])) != 1:
            raise ValueError("invalid_support_query")
        try:
            connection_id = int(request.query["connection_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_support_query") from None
        return web.json_response(await service.miniapp_support_snapshot(actor.telegram_id, connection_id))

    async def diagnostics(request: web.Request) -> web.Response:
        current = identity(request)
        return web.json_response(await service.miniapp_diagnostics(current.telegram_id))

    async def connection_diagnostic(request: web.Request) -> web.Response:
        check_write_origin(request)
        current = identity(request)
        body = await json_body(request)
        if body:
            raise ValueError("invalid_connection_check_payload")
        return web.json_response(await service.miniapp_check_playerok_connection(current.telegram_id))

    async def export_financial_summary(request: web.Request) -> web.Response:
        current = identity(request)
        raw_days = request.query.get("days", "30")
        try:
            days = int(raw_days)
        except (TypeError, ValueError):
            raise ValueError("invalid_export_period") from None
        if days not in {7, 30, 90}:
            raise ValueError("unsupported_export_period")
        data = await service.miniapp_financials(current.telegram_id, days)
        output = io.StringIO(newline="")
        writer = csv.writer(output, delimiter=";")
        writer.writerow(("Показатель", "Значение"))
        writer.writerow(("Период, дней", days))
        writer.writerow(("Часовой пояс", data.get("timezone") or "—"))
        writer.writerow(("Начало периода UTC", data.get("start_at") or "—"))
        writer.writerow(("Конец периода UTC", data.get("end_at") or "—"))
        sales = data.get("sales") or {}
        refunds = data.get("refunds") or {}
        cancellations = data.get("cancellations") or {}
        profit = data.get("profit") or {}
        rows = (
            ("Подтверждённые продажи", sales.get("confirmed_count")),
            ("Выручка", sales.get("revenue")),
            ("Ожидают подтверждения", sales.get("waiting_count")),
            ("Сумма в ожидании", sales.get("waiting_total")),
            ("Возвраты, количество", refunds.get("count")),
            ("Сделки с возвратом, сохранённая сумма", refunds.get("amount")),
            ("Фактическая сумма возвратов", None),
            ("Неудачные сделки, количество", cancellations.get("count")),
            ("Неудачные сделки, сохранённая сумма", cancellations.get("amount")),
            ("Себестоимость", profit.get("recorded_cost")),
            ("Валовая прибыль", profit.get("gross_profit")),
            ("Комиссия", profit.get("commission")),
            ("Зачислено по учтённым сделкам", profit.get("revenue_net")),
            ("Учтено в чистой прибыли, шт.", profit.get("net_count")),
            ("Из них с неизвестной комиссией, шт.", profit.get("net_only_count")),
            ("Чистая прибыль по учтённым сделкам", profit.get("net_profit")),
            ("Продажи без себестоимости", profit.get("missing_cost")),
            ("Продажи без цены", sales.get("missing_price_count")),
        )
        for label, value in rows:
            writer.writerow((label, "недоступно" if value is None else value))
        payload = "\ufeff" + output.getvalue()
        return web.Response(
            text=payload, content_type="text/csv", charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="playerok-finance-{days}d.csv"',
                     "Cache-Control": "no-store, private"},
        )

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "service": "playerok-assistant-miniapp"})

    app.router.add_get("/", index)
    app.router.add_get("/healthz", health)
    app.router.add_get("/api/bootstrap", bootstrap)
    app.router.add_get("/api/operations", operations)
    app.router.add_get("/api/diagnostics", diagnostics)
    app.router.add_get("/api/diagnostics/support", support_snapshot)
    app.router.add_post("/api/diagnostics/connection", connection_diagnostic)
    app.router.add_get("/api/notifications", notifications)
    app.router.add_post("/api/notifications", notifications_update)
    app.router.add_post("/api/notifications/test", notifications_test)
    app.router.add_get("/api/export/finance.csv", export_financial_summary)
    app.router.add_get("/api/items", items)
    app.router.add_get("/api/items/bound-page", bound_catalog_page)

    app.router.add_get("/api/items/saved-views", catalog_saved_views)
    app.router.add_post("/api/items/saved-views", catalog_saved_views)

    app.router.add_get("/api/items/cost-package", cost_package)
    app.router.add_post("/api/items/cost-package", cost_package)
    app.router.add_get("/api/items/cached-search", cached_items)
    app.router.add_get("/api/items/organization", item_organization)
    app.router.add_patch("/api/items/{item_id}/organization", item_organization_save)
    for action in ("preview", "confirm"):
        app.router.add_post(f"/api/items/costs/{action}", local_change)
        app.router.add_post(f"/api/competitors/link/{action}", local_change)
    app.router.add_patch("/api/items/{item_id}/cost", item_cost_save)
    app.router.add_get("/api/analytics", analytics)
    app.router.add_post("/api/analytics/jobs", analytics_start)
    app.router.add_get("/api/finance", finance)
    app.router.add_get("/api/finance/sku", sku_economics)
    app.router.add_get("/api/analytics/accounts", account_analytics)
    if config.mock_mode:
        app.router.add_get("/api/shared-catalog/prices", shared_prices)
        app.router.add_get("/api/shared-catalog/sources", shared_sources)
        app.router.add_put("/api/shared-catalog/sources/{source}", configure_shared_source)
    app.router.add_get("/api/analytics/portfolio", owner_portfolio)
    app.router.add_get("/api/items/{item_id}/review", card_review)
    app.router.add_get("/api/items/{item_id}/testimonial-stats", item_testimonial_stats)
    app.router.add_post("/api/items/{item_id}/draft-preview", card_draft_preview)
    app.router.add_post("/api/items/draft-confirm", card_draft_confirm)
    app.router.add_post("/api/listings/template-ticket", listing_template_ticket)
    app.router.add_get("/download/listings/template/{token}", listing_template_download)
    app.router.add_get("/api/listings/template", listing_template)
    app.router.add_post("/api/listings/upload", listing_upload)
    app.router.add_post("/api/listings/confirm", listing_confirm)
    app.router.add_post("/api/listings/cancel", listing_cancel)
    app.router.add_get("/api/auto-replies", auto_replies)
    app.router.add_post("/api/auto-replies", auto_reply_add)
    app.router.add_post("/api/auto-replies/toggle", auto_reply_toggle)
    app.router.add_post("/api/auto-replies/settings", auto_reply_settings)
    app.router.add_patch("/api/auto-replies/{index}", auto_reply_rule_toggle)
    app.router.add_delete("/api/auto-replies/{index}", auto_reply_rule_remove)
    app.router.add_get("/api/buyers", buyers)
    app.router.add_get("/api/buyers/cohorts", buyer_cohorts)
    app.router.add_get("/api/notification-target", notification_target)
    app.router.add_get("/api/buyers/{buyer_id}/conversation", buyer_conversation)
    app.router.add_get("/api/buyers/{buyer_id}/paid-reply", buyer_paid_reply)
    app.router.add_patch("/api/buyers/{buyer_id}/paid-reply", buyer_paid_reply)
    app.router.add_patch("/api/buyers/{buyer_id}", buyer_profile)
    app.router.add_get("/api/seller/account", seller_account)
    app.router.add_get("/api/seller/reviews", seller_reviews)
    app.router.add_get("/api/seller/review-quality", seller_review_quality)
    app.router.add_get("/api/seller/calendar", seller_calendar)
    app.router.add_post("/api/seller/calendar", seller_calendar)
    app.router.add_get("/api/seller/sku-review-journal", sku_review_journal)
    app.router.add_post("/api/seller/sku-review-journal", sku_review_journal)
    app.router.add_get("/api/seller/transactions", seller_transactions)
    app.router.add_get("/api/deals/{deal_id}/problem-templates", deal_problem_templates)
    app.router.add_post("/api/deals/{deal_id}/problem", deal_problem_report)
    app.router.add_get("/api/items/{item_id}/promotion-options", item_promotion_options)
    app.router.add_post("/api/items/{item_id}/promotion/preview", item_promotion_preview)
    app.router.add_post("/api/items/{item_id}/promotion/purchase", item_promotion_purchase)
    app.router.add_get("/api/chats/store-preview", multi_store_inbox)
    app.router.add_get("/api/chats", chats)
    app.router.add_get("/api/chats/{chat_id}", chat_detail)
    app.router.add_post("/api/chats/{chat_id}/messages", chat_send)
    app.router.add_post("/api/chats/{chat_id}/images", chat_send_image)
    app.router.add_post("/api/chats/{chat_id}/read", chat_mark_read)
    app.router.add_post("/api/chats/read-all", chat_mark_all_read)
    app.router.add_get("/api/seller-intelligence", seller_intelligence)
    app.router.add_post("/api/compliance/review", compliance_review)
    app.router.add_post("/api/premium/estimate", premium_estimate)
    app.router.add_get("/api/seller-tools/deadlines", deal_deadlines)
    app.router.add_get("/api/seller-tools/worklist", observed_deal_worklist)
    app.router.add_get("/api/seller-tools/business-risks", business_risks)
    app.router.add_get("/api/seller-tools/deal-evidence", deal_evidence)
    app.router.add_get("/api/seller-tools/heatmap", sales_heatmap)
    app.router.add_post("/api/items/promotion/bulk/preview", bulk_promotion_preview)
    app.router.add_post("/api/items/promotion/bulk/confirm", bulk_promotion_confirm)
    app.router.add_post("/api/bulk/preview", bulk_preview)
    app.router.add_post("/api/bulk/confirm", bulk_confirm)
    app.router.add_post("/api/accounts/key", account_key)
    app.router.add_get("/api/accounts/key-lifecycle", key_lifecycle_get)
    app.router.add_post("/api/accounts/key-lifecycle", key_lifecycle_set)
    app.router.add_post("/api/accounts/active", account_switch)
    app.router.add_get("/api/team", team_state)
    app.router.add_get("/api/team/invites", team_invites)
    app.router.add_post("/api/team/invites/{token}", team_invite_respond)
    app.router.add_post("/api/team", team_add)
    app.router.add_delete("/api/team/{member_id}", team_remove)
    app.router.add_get("/api/delivery", delivery_state)
    app.router.add_get("/api/delivery/stock/observed", delivery_stock_observed)
    app.router.add_patch("/api/delivery/auto-pause", delivery_auto_pause)
    app.router.add_post("/api/delivery/templates", delivery_save)
    app.router.add_patch("/api/delivery/templates/toggle", delivery_toggle)
    app.router.add_patch("/api/delivery/templates/stock", delivery_stock)
    app.router.add_post("/api/delivery/templates/remove", delivery_remove)
    app.router.add_post("/api/delivery/stock/import", delivery_stock_import)
    app.router.add_post("/api/delivery/stock/remove", delivery_stock_remove)
    app.router.add_post("/api/delivery/stock/clear", delivery_stock_clear)
    app.router.add_get("/api/competitors", competitors)
    app.router.add_get("/api/competitors/own-items", competitor_own_items)
    app.router.add_post("/api/competitors", competitor_add)
    app.router.add_get("/api/competitors/recommendations", competitor_recommendations)
    app.router.add_patch("/api/competitors/{watch_id}", competitor_toggle)
    app.router.add_delete("/api/competitors/{watch_id}", competitor_remove)
    app.router.add_get("/api/competitors/{watch_id}/history", competitor_history)
    app.router.add_post("/api/competitors/{watch_id}/rule", competitor_rule_save)
    app.router.add_delete("/api/competitors/{watch_id}/rule", competitor_rule_remove)
    app.router.add_post("/api/competitors/{watch_id}/apply", competitor_apply)
    app.router.add_post("/api/competitors/apply-batch", competitor_apply_batch)
    app.router.add_get("/api/price-queue", price_queue)
    app.router.add_post("/api/actions/price", price_set)
    app.router.add_post("/api/actions/relist/preview", relist_preview)
    app.router.add_post("/api/actions/relist/run", relist_start)
    if config.mock_mode:
        from database.shared_catalog import SQLiteSharedCatalog
        from modules.procurement_preview import preview
        from playerok.mock_procurement import MockProcurement
        from playerok.manual_procurement import Conflict, manual_request, verified_client

        async def procurement_preview(request: web.Request) -> web.Response:
            check_write_origin(request)
            body = await json_body(request, max_bytes=1024)
            ctx = service.perms.authorize(identity(request).telegram_id, Feature.PLUGINS)
            published = SQLiteSharedCatalog(service.perms.repo.db).snapshot()
            data = preview(ctx, body, int(service.perms.repo.clock().timestamp()), published)
            if data["recommended"] and getattr(service, "connections", None):
                try:
                    client = verified_client(service, ctx)
                    await MockProcurement(service.perms, service.connections, {}).balance(ctx, client)
                except (AccessDenied, PermissionError):
                    pass
                else:
                    data["can_submit"] = True
            return web.json_response(data)

        async def procurement_manual(request: web.Request) -> web.Response:
            check_write_origin(request)
            body = await json_body(request, max_bytes=1024)
            ctx = service.perms.authorize(identity(request).telegram_id, Feature.PLUGINS)
            try:
                data = await manual_request(service, ctx, body, request.match_info["action"])
            except Conflict as error:
                return web.json_response({"error": "manual_conflict", "message": str(error)}, status=409)
            except LookupError:
                raise web.HTTPNotFound() from None
            return web.json_response(data)

        app.router.add_post("/api/procurement/mock/{action:execute|status|reconcile|history}", procurement_manual)

        app.router.add_post("/api/procurement/mock/preview", procurement_preview)

    app.router.add_post("/api/actions/recreate/preview", recreate_preview)
    app.router.add_post("/api/actions/recreate/confirm", recreate_confirm)
    app.router.add_post("/api/actions/recreate/cancel", recreate_cancel)
    app.router.add_get("/api/plugins", plugins)
    app.router.add_post("/api/plugins/kosell/connect", plugin_kosell_connect)
    app.router.add_post("/api/plugins/yupay/connect", plugin_yupay_connect)
    app.router.add_post("/api/plugins/yupay/disconnect", plugin_yupay_disconnect)
    app.router.add_get("/api/plugins/yupay/me", plugin_yupay_me)
    app.router.add_get("/api/plugins/yupay/catalog", plugin_yupay_catalog)
    app.router.add_post("/api/plugins/yupay/catalog/estimate", plugin_yupay_estimate)
    app.router.add_post("/api/plugins/foxreload/connect", plugin_foxreload_connect)
    app.router.add_post("/api/plugins/foxreload/disconnect", plugin_foxreload_disconnect)
    app.router.add_get("/api/plugins/foxreload/me", plugin_foxreload_me)
    app.router.add_get("/api/plugins/foxreload/catalog", plugin_foxreload_catalog)
    app.router.add_get("/api/plugins/foxreload/catalog/{category_id}/products", plugin_foxreload_category_products)
    app.router.add_post("/api/plugins/resellcodes/connect", plugin_resellcodes_connect)
    app.router.add_post("/api/plugins/resellcodes/disconnect", plugin_resellcodes_disconnect)
    app.router.add_get("/api/plugins/resellcodes/me", plugin_resellcodes_me)
    app.router.add_get("/api/plugins/resellcodes/catalog", plugin_resellcodes_catalog)
    app.router.add_get("/api/plugins/resellcodes/catalog/{category_id}/offers", plugin_resellcodes_category_offers)
    app.router.add_get("/api/plugins/g2bulk/catalog", plugin_g2bulk_catalog)
    app.router.add_get("/api/plugins/g2bulk/steam-gifts", steam_gifts, allow_head=False)
    app.router.add_get("/api/plugins/g2bulk/steam-gifts/{appid}", steam_gifts, allow_head=False)
    app.router.add_get("/api/plugins/steamru/steam-gifts", steamru_gifts, allow_head=False)
    app.router.add_get("/api/plugins/steamru/steam-gifts/{appid}", steamru_gifts, allow_head=False)
    app.router.add_get("/api/plugins/steamru/steam-keys", steamru_keys, allow_head=False)
    app.router.add_get("/api/plugins/steamru/steam-keys/{appid}", steamru_keys, allow_head=False)
    app.router.add_post("/api/plugins/comparison/item", plugin_supplier_item)
    app.router.add_post("/api/plugins/comparison/refresh", plugin_refresh_prices)
    app.router.add_post("/api/plugins/comparison/catalog", plugin_comparison_catalog)
    app.router.add_get("/api/plugins/comparison", plugin_provider_comparison)
    from .connected_catalogue import register_connected_catalogue
    register_connected_catalogue(app, service, identity)
    register_gtd_catalogue(app, config, service, identity)
    register_bulkepin_catalogue(app, config, service, identity)
    register_resellcodes_catalogue(app, config, service, identity)
    register_topix_catalogue(app, config, service, identity)
    register_foxreload_catalogue(app, config, service, identity)
    register_g2bulk_account(app, config, service, identity, check_write_origin, json_body)
    app.router.add_post("/api/plugins/kosell/disconnect", plugin_kosell_disconnect)
    app.router.add_get("/api/plugins/operations", plugin_operations)
    app.router.add_post("/api/plugins/operations/{operation_key}/retry", plugin_operation_retry)
    app.router.add_get("/api/plugins/kosell/mappings", plugin_kosell_mappings)
    app.router.add_post("/api/plugins/kosell/mappings", plugin_kosell_mapping_add)
    app.router.add_delete("/api/plugins/kosell/mappings/{item_id}", plugin_kosell_mapping_remove)
    app.router.add_get("/api/plugins/kosell/balance", plugin_kosell_balance)
    app.router.add_get("/api/plugins/kosell/catalog", plugin_kosell_catalog)
    app.router.add_get("/api/plugins/kosell/quote", plugin_kosell_quote)
    app.router.add_post("/api/plugins/kosell/rent/preview", plugin_kosell_rent_preview)
    app.router.add_post("/api/plugins/kosell/rent", plugin_kosell_rent)
    app.router.add_post("/api/plugins/kosell/fulfillments/{deal_id}/retry", plugin_kosell_fulfillment_retry)
    app.router.add_get("/api/plugins/kosell/offline/status", plugin_kosell_offline_status)
    app.router.add_get("/api/plugins/kosell/offline/catalog", plugin_kosell_offline_catalog)
    app.router.add_get("/api/plugins/kosell/offline/library", plugin_kosell_offline_library)
    app.router.add_get("/api/plugins/kosell/offline/buyers", plugin_kosell_offline_buyers)
    app.router.add_get("/api/plugins/kosell/offline/account", plugin_kosell_offline_account)
    app.router.add_get("/api/plugins/kosell/offline/subscription/quote", plugin_kosell_offline_quote)
    app.router.add_post("/api/plugins/kosell/offline/subscription/purchase", plugin_kosell_offline_purchase)
    app.router.add_post("/api/plugins/kosell/offline/subscription/auto-renew", plugin_kosell_offline_auto_renew)
    app.router.add_get("/api/plugins/kosell/offline/mappings", plugin_kosell_offline_mappings)
    app.router.add_post("/api/plugins/kosell/offline/mappings", plugin_kosell_offline_mapping_add)
    app.router.add_delete("/api/plugins/kosell/offline/mappings/{item_id}", plugin_kosell_offline_mapping_remove)
    app.router.add_post("/api/plugins/kosell/offline/fulfillments/{deal_id}/retry", plugin_kosell_offline_fulfillment_retry)
    app.router.add_get("/api/plugins/kosell/offline/issues/{issue_id}/guard-rules", plugin_kosell_offline_guard_rules)
    app.router.add_post("/api/plugins/kosell/offline/issues/{issue_id}/guard", plugin_kosell_offline_guard)
    app.router.add_get("/api/plugins/kosell/active", plugin_kosell_active)
    app.router.add_get("/api/plugins/kosell/{rental_uid}/delivery", plugin_kosell_delivery)
    app.router.add_get("/api/plugins/kosell/{rental_uid}/credentials", plugin_kosell_credentials)
    app.router.add_get("/api/plugins/kosell/{rental_uid}/extend-quote", plugin_kosell_extend_quote)
    app.router.add_post("/api/plugins/kosell/{rental_uid}/extend/preview", plugin_kosell_extend_preview)
    app.router.add_post("/api/plugins/kosell/{rental_uid}/extend", plugin_kosell_extend)
    app.router.add_post("/api/plugins/kosell/{rental_uid}/terminate", plugin_kosell_terminate)
    app.router.add_post("/api/plugins/kosell/{rental_uid}/guard", plugin_kosell_guard)
    app.router.add_get("/api/plugins/kosell/{rental_uid}/rotate-password/status", plugin_kosell_rotate_password_status)
    app.router.add_post("/api/plugins/kosell/{rental_uid}/rotate-password", plugin_kosell_rotate_password)
    app.router.add_get("/api/plugins/kosell/{rental_uid}/full-logout/status", plugin_kosell_full_logout_status)
    app.router.add_post("/api/plugins/kosell/{rental_uid}/full-logout", plugin_kosell_full_logout)
    app.router.add_post("/api/plugins/kosell/{rental_uid}/rockstar-code", plugin_kosell_rockstar_code)
    app.router.add_get("/api/automations", automations)
    app.router.add_post("/api/automations", automation_create)
    app.router.add_post("/api/automations/workflow-preview", workflow_preview)
    app.router.add_patch("/api/automations/{task_id}", automation_change)
    app.router.add_delete("/api/automations/{task_id}", automation_delete)
    app.router.add_get("/api/automations/history", automation_history)
    app.router.add_get("/api/listing-catalog/games", listing_catalog_games)
    app.router.add_get("/api/listing-catalog/games/{game_id}/categories", listing_catalog_categories)
    app.router.add_get("/api/listing-catalog/categories/{category_id}/obtaining", listing_catalog_obtaining)
    app.router.add_get("/api/listing-catalog/categories/{category_id}/options", listing_catalog_options)
    app.router.add_get("/api/listing-catalog/categories/{category_id}/data-fields", listing_catalog_data_fields)
    app.router.add_get("/api/listing-rules", listing_rules)
    app.router.add_post("/api/listing-rules/preview", listing_rule_preview)
    app.router.add_post("/api/listing-rules/confirm", listing_rule_confirm)
    app.router.add_patch("/api/listing-rules/{task_id}", listing_rule_change)
    app.router.add_delete("/api/listing-rules/{task_id}", listing_rule_delete)
    app.router.add_get("/api/jobs/{job_id}", job_status)
    if config.mock_mode is True:
        from .procurement_sandbox import register_auto_demo
        register_auto_demo(app, config, service, identity, check_write_origin, json_body)
    elif owner_probe_enabled:
        app.router.add_post("/api/admin/procurement/yupay/roblox-check", owner_yupay_evidence)
        from .procurement_balance import register_procurement_balance
        register_procurement_balance(app, service, identity)
        from .procurement_operator import register_operator_funding
        register_operator_funding(app, config, service, identity, check_write_origin, json_body)
        from .procurement_preview import register_checkout_preview
        register_checkout_preview(app, config, service, identity, check_write_origin, json_body)
        from .procurement_evidence import register_procurement_evidence
        register_procurement_evidence(app, config, service, identity, check_write_origin, json_body)
        from .procurement_mapping import register_procurement_mapping
        register_procurement_mapping(app, config, service, identity, check_write_origin, json_body)
        from .procurement_rule_setup import register_procurement_rule_setup
        register_procurement_rule_setup(app, config, service, identity, check_write_origin, json_body)
        if credit_enabled:
            from .procurement_credit import register_manual_credit
            register_manual_credit(app, config, service, identity, check_write_origin, json_body)
    app.router.add_static("/static/", str(STATIC_DIR), show_index=False, follow_symlinks=False)
    return app


async def start_server(config: Config, service, *, force: bool = False) -> web.AppRunner | None:
    """Start the private HTTP origin when a public URL or managed tunnel is configured."""
    if not config.mini_app_url and not force:
        return None
    runner = web.AppRunner(create_app(config, service), access_log=None, handler_cancellation=True)
    await runner.setup()
    try:
        site = web.TCPSite(runner, host=config.mini_app_host, port=config.mini_app_port)
        await site.start()
    except Exception:
        await runner.cleanup()
        raise
    log.info("Mini App API started host=%s port=%s", config.mini_app_host, config.mini_app_port)
    return runner
