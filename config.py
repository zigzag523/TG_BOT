"""Единая конфигурация приложения.

Все значения берутся из переменных окружения (`.env` загружается в `main.py` до
вызова `Config.from_env()`). Здесь же выполняется валидация: процесс не должен
стартовать с небезопасными или противоречивыми настройками.

Секреты (`TG_BOT_TOKEN`, `PA_SECRET_ENCRYPTION_KEY`, `LICENSE_PEPPER`) в объекте
конфигурации хранятся как есть, но никогда не логируются: `__repr__` скрывает их,
а `core.logsafe` дополнительно фильтрует журналы.
"""
from __future__ import annotations

import math
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

PLAN_NAMES: tuple[str, ...] = ("START", "PRO", "ULTRA")
MAX_CONNECTIONS_PER_PLAN = 20
DEFAULT_CONNECTION_LIMITS: tuple[tuple[str, int], ...] = (("START", 1), ("PRO", 3), ("ULTRA", 5))

_TRUTHY = frozenset({"1", "true", "yes", "y", "on", "да"})
_FALSY = frozenset({"0", "false", "no", "n", "off", "нет", ""})

_SECRET_FIELD_NAMES = frozenset({"telegram_bot_token", "license_pepper", "secret_encryption_key"})


def _env_text(env: Mapping[str, str], name: str, default: str = "") -> str:
    raw = env.get(name)
    if raw is None:
        return default
    return str(raw).strip()


def _env_int(env: Mapping[str, str], name: str, default: int, *, minimum: int | None = None,
             maximum: int | None = None) -> int:
    raw = _env_text(env, name)
    if raw == "":
        return int(default)
    try:
        value = int(raw, 10)
    except (TypeError, ValueError):
        raise ValueError(f"{name} должен быть целым числом.") from None
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} должен быть не меньше {minimum}.")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} должен быть не больше {maximum}.")
    return value


def _env_float(env: Mapping[str, str], name: str, default: float, *, minimum: float | None = None) -> float:
    raw = _env_text(env, name)
    if raw == "":
        return float(default)
    try:
        value = float(raw.replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError(f"{name} должен быть числом.") from None
    if not math.isfinite(value):
        raise ValueError(f"{name} должен быть конечным числом.")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} должен быть не меньше {minimum}.")
    return value


def _env_bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = _env_text(env, name).lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    raise ValueError(f"{name} должен быть true или false.")


def parse_connection_limits(raw: str | tuple[tuple[str, int], ...]) -> tuple[tuple[str, int], ...]:
    """Разбирает `PA_CONNECTION_LIMITS` в кортеж (тариф, лимит).

    Формат: `START=1,PRO=3,ULTRA=5`. Дубли, неизвестные тарифы, пропуски и лимиты
    вне диапазона 1–20 отклоняются: ошибка конфигурации не должна молча превращаться
    в «ноль подключений» или в неограниченный доступ.
    """
    if isinstance(raw, str):
        pairs: list[tuple[str, int]] = []
        for chunk in raw.replace(";", ",").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            if "=" not in chunk:
                raise ValueError("PA_CONNECTION_LIMITS должен иметь вид START=1,PRO=3,ULTRA=5.")
            name, value = chunk.split("=", 1)
            name = name.strip().upper()
            try:
                limit = int(value.strip(), 10)
            except (TypeError, ValueError):
                raise ValueError(f"PA_CONNECTION_LIMITS: лимит для {name} должен быть целым числом.") from None
            pairs.append((name, limit))
        parsed = tuple(pairs)
    else:
        parsed = tuple((str(name).strip().upper(), int(limit)) for name, limit in raw)

    names = [name for name, _ in parsed]
    if len(set(names)) != len(names) or set(names) != set(PLAN_NAMES) or len(parsed) != len(PLAN_NAMES):
        raise ValueError("PA_CONNECTION_LIMITS: должны быть заданы ровно START, PRO и ULTRA по одному разу.")
    for name, limit in parsed:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_CONNECTIONS_PER_PLAN:
            raise ValueError(f"PA_CONNECTION_LIMITS: лимит для {name} должен быть от 1 до {MAX_CONNECTIONS_PER_PLAN}.")
    ordered = tuple(sorted(parsed, key=lambda item: PLAN_NAMES.index(item[0])))
    if ordered[0][1] > ordered[1][1] or ordered[1][1] > ordered[2][1]:
        raise ValueError("PA_CONNECTION_LIMITS: тарифы должны быть вложенными: START <= PRO <= ULTRA.")
    return ordered


def parse_feature_list(raw: str) -> frozenset[str]:
    values = frozenset(part.strip() for part in str(raw or "").replace(";", ",").split(",") if part.strip())
    return values


def _is_loopback(host: str) -> bool:
    return host in {"127.0.0.1", "::1", "localhost"}


def _normalize_origin(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme.lower() != "https":
        raise ValueError("PA_MINI_APP_URL должен начинаться с https://.")
    if not parts.hostname:
        raise ValueError("PA_MINI_APP_URL должен содержать домен.")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("PA_MINI_APP_URL должен быть корнем домена без пути, параметров и фрагмента.")
    return f"https://{parts.netloc.lower()}"


def _load_encryption_key(env: Mapping[str, str]) -> tuple[str, Path | None]:
    """Reads PA_SECRET_ENCRYPTION_KEY_FILE (preferred) or legacy PA_SECRET_ENCRYPTION_KEY.

    The key file must be a regular private file (0600/0400) outside shared/group-readable
    storage; legacy env/.env key remains supported so existing installs keep working.
    """
    key_file = _env_text(env, "PA_SECRET_ENCRYPTION_KEY_FILE")
    if not key_file:
        return _env_text(env, "PA_SECRET_ENCRYPTION_KEY"), None
    path = Path(key_file).expanduser()
    try:
        info = path.stat()
    except OSError:
        raise ValueError("PA_SECRET_ENCRYPTION_KEY_FILE не найден или недоступен.") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("PA_SECRET_ENCRYPTION_KEY_FILE должен быть обычным файлом.")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("PA_SECRET_ENCRYPTION_KEY_FILE должен иметь права 0600 или 0400.")
    if info.st_size > 4096:
        raise ValueError("PA_SECRET_ENCRYPTION_KEY_FILE слишком большой.")
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise ValueError("PA_SECRET_ENCRYPTION_KEY_FILE не читается как UTF-8.") from None
    if not value:
        raise ValueError("PA_SECRET_ENCRYPTION_KEY_FILE пуст.")
    return value, path


@dataclass(frozen=True)
class Config:
    """Неизменяемая конфигурация процесса. Проверяется в `__post_init__`."""

    db_path: Path
    owner_telegram_id: int
    license_pepper: str
    secret_store_path: Path = Path("secret_store")
    backup_dir: Path = Path("backups/db")
    backup_keep: int = 14
    telegram_bot_token: str = ""
    secret_encryption_key: str = ""
    secret_encryption_key_file: Path | None = None
    connection_limits: tuple[tuple[str, int], ...] = DEFAULT_CONNECTION_LIMITS
    disabled_features: frozenset[str] = frozenset()
    trial_days: int = 0
    first_purchase_bonus_pro_days: int = 0
    first_purchase_bonus_ultra_days: int = 0
    rate_limit_requests: int = 20
    rate_limit_window_seconds: int = 10
    playerok_min_request_interval: float = 1.0
    playerok_global_min_interval: float = 0.25
    mock_mode: bool = False
    mini_app_url: str = ""
    mini_app_host: str = "127.0.0.1"
    mini_app_port: int = 8090
    mini_app_cloudflare: bool = False
    mini_app_notification_links: bool = False
    mini_app_auth_max_age_seconds: int = 3600
    connect_timeout_seconds: float = 20.0
    connect_retries: int = 3
    activation_max_failures: int = 5
    activation_window_seconds: int = 900
    manual_procurement_credit: bool = False
    yupay_live_purchase: bool = False
    _limits_map: dict[str, int] = field(default_factory=dict, init=False, repr=False, compare=False)

    # --- проверка значений -------------------------------------------------
    def __post_init__(self) -> None:
        object.__setattr__(self, "db_path", Path(self.db_path))
        object.__setattr__(self, "secret_store_path", Path(self.secret_store_path))
        object.__setattr__(self, "backup_dir", Path(self.backup_dir))
        if self.secret_encryption_key_file is not None:
            object.__setattr__(self, "secret_encryption_key_file", Path(self.secret_encryption_key_file).expanduser())
        object.__setattr__(self, "mini_app_url", _normalize_origin(self.mini_app_url))

        if not isinstance(self.owner_telegram_id, int) or isinstance(self.owner_telegram_id, bool) \
                or self.owner_telegram_id <= 0:
            raise ValueError("OWNER_TELEGRAM_ID должен быть положительным целым числом.")
        if not isinstance(self.license_pepper, str) or not self.license_pepper.strip():
            raise ValueError("LICENSE_PEPPER не задан: без него нельзя проверить лицензионные коды.")

        limits = parse_connection_limits(self.connection_limits)
        object.__setattr__(self, "connection_limits", limits)
        object.__setattr__(self, "_limits_map", dict(limits))

        if not isinstance(self.disabled_features, frozenset):
            object.__setattr__(self, "disabled_features", frozenset(self.disabled_features or ()))

        self._require_range("rate_limit_requests", self.rate_limit_requests, 1, 100_000)
        self._require_range("rate_limit_window_seconds", self.rate_limit_window_seconds, 1, 86_400)
        self._require_range("backup_keep", self.backup_keep, 1, 10_000)
        self._require_range("connect_retries", self.connect_retries, 1, 20)
        self._require_range("activation_max_failures", self.activation_max_failures, 1, 1_000_000)
        self._require_range("activation_window_seconds", self.activation_window_seconds, 1, 31_536_000)
        self._require_range("trial_days", self.trial_days, 0, 3660)
        self._require_range("first_purchase_bonus_pro_days", self.first_purchase_bonus_pro_days, 0, 3660)
        self._require_range("first_purchase_bonus_ultra_days", self.first_purchase_bonus_ultra_days, 0, 3660)
        self._require_range("mini_app_port", self.mini_app_port, 1, 65_535)
        self._require_range("mini_app_auth_max_age_seconds", self.mini_app_auth_max_age_seconds, 60, 86_400)
        self._require_interval("playerok_min_request_interval", self.playerok_min_request_interval)
        self._require_interval("playerok_global_min_interval", self.playerok_global_min_interval)
        self._require_interval("connect_timeout_seconds", self.connect_timeout_seconds)
        if not isinstance(self.mini_app_host, str) or not self.mini_app_host.strip():
            raise ValueError("PA_MINI_APP_HOST не должен быть пустым.")
        if self.mini_app_cloudflare and not _is_loopback(self.mini_app_host):
            raise ValueError("Quick Tunnel требует PA_MINI_APP_HOST=127.0.0.1: сервер не должен быть доступен напрямую.")

    @staticmethod
    def _require_range(name: str, value: int, minimum: int, maximum: int) -> None:
        if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
            raise ValueError(f"{name} должен быть целым числом от {minimum} до {maximum}.")

    @staticmethod
    def _require_interval(name: str, value: float) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} должен быть положительным конечным числом.")

    # --- доступ к производным значениям ------------------------------------
    def connection_limit(self, plan_name: str | None, is_owner: bool = False) -> int:
        """Сколько аккаунтов Playerok можно подключить.

        Владелец получает максимум доступного тарифа. Пользователь без подписки —
        уровень START: иначе нельзя добавить первый аккаунт для пробного периода.
        """
        if is_owner:
            return self._limits_map["ULTRA"]
        name = (plan_name or "START").strip().upper()
        return self._limits_map.get(name, self._limits_map["START"])

    def __repr__(self) -> str:                       # секреты не попадают в журналы и трейсбеки
        parts: list[str] = []
        for key in self.__dataclass_fields__:        # type: ignore[attr-defined]
            if key.startswith("_") or key in _SECRET_FIELD_NAMES:
                continue
            value = getattr(self, key)
            if key.endswith("_path") or key == "backup_dir":
                value = str(value)
            parts.append(f"{key}={value!r}")
        return f"Config({', '.join(parts)})"

    # --- построение из окружения -------------------------------------------
    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if environ is None else environ

        owner_raw = _env_text(env, "OWNER_TELEGRAM_ID")
        if not owner_raw:
            raise ValueError("Не задан OWNER_TELEGRAM_ID.")
        try:
            owner = int(owner_raw, 10)
        except (TypeError, ValueError):
            raise ValueError("OWNER_TELEGRAM_ID должен быть целым числом.") from None

        pepper = _env_text(env, "LICENSE_PEPPER")
        if not pepper:
            raise ValueError("Не задан LICENSE_PEPPER.")

        db_path = _env_text(env, "PA_DB_PATH", "assistant.db")
        if not db_path:
            raise ValueError("PA_DB_PATH не должен быть пустым.")

        disabled = parse_feature_list(_env_text(env, "DISABLED_FEATURES"))
        encryption_key, encryption_key_file = _load_encryption_key(env)
        if disabled:
            from core.permissions import Feature          # локальный импорт: модуль импортирует Config

            unknown = sorted(disabled - {feature.value for feature in Feature})
            if unknown:
                raise ValueError("DISABLED_FEATURES содержит неизвестные функции: " + ", ".join(unknown))

        return cls(
            db_path=Path(db_path).expanduser(),
            owner_telegram_id=owner,
            license_pepper=pepper,
            secret_store_path=Path(_env_text(env, "PA_SECRET_STORE_PATH", "secret_store")).expanduser(),
            backup_dir=Path(_env_text(env, "PA_BACKUP_DIR", "backups/db")).expanduser(),
            backup_keep=_env_int(env, "PA_BACKUP_KEEP", 14, minimum=1),
            telegram_bot_token=_env_text(env, "TG_BOT_TOKEN"),
            secret_encryption_key=encryption_key,
            secret_encryption_key_file=encryption_key_file,
            connection_limits=parse_connection_limits(_env_text(env, "PA_CONNECTION_LIMITS")
                                                      or "START=1,PRO=3,ULTRA=5"),
            disabled_features=disabled,
            trial_days=_env_int(env, "TRIAL_DAYS", 0, minimum=0),
            first_purchase_bonus_pro_days=_env_int(env, "FIRST_PURCHASE_BONUS_PRO_DAYS", 0, minimum=0),
            first_purchase_bonus_ultra_days=_env_int(env, "FIRST_PURCHASE_BONUS_ULTRA_DAYS", 0, minimum=0),
            rate_limit_requests=_env_int(env, "PA_RATE_LIMIT_REQUESTS", 20, minimum=1),
            rate_limit_window_seconds=_env_int(env, "PA_RATE_LIMIT_WINDOW", 10, minimum=1),
            playerok_min_request_interval=_env_float(env, "PLAYEROK_MIN_REQUEST_INTERVAL", 1.0, minimum=0.0),
            playerok_global_min_interval=_env_float(env, "PLAYEROK_GLOBAL_MIN_INTERVAL", 0.25, minimum=0.0),
            mock_mode=_env_bool(env, "PA_MOCK_MODE", False),
            manual_procurement_credit=_env_bool(env, "PA_MANUAL_PROCUREMENT_CREDIT", False),
            yupay_live_purchase=_env_bool(env, "PA_YUPAY_LIVE_PURCHASE", False),
            mini_app_url=_env_text(env, "PA_MINI_APP_URL"),
            mini_app_host=_env_text(env, "PA_MINI_APP_HOST", "127.0.0.1"),
            mini_app_port=_env_int(env, "PA_MINI_APP_PORT", 8090, minimum=1, maximum=65_535),
            mini_app_cloudflare=_env_bool(env, "PA_MINI_APP_CLOUDFLARE", False),
            mini_app_notification_links=_env_bool(env, "PA_MINI_APP_NOTIFICATION_LINKS", False),
            mini_app_auth_max_age_seconds=_env_int(env, "PA_MINI_APP_AUTH_MAX_AGE", 3600, minimum=60),
        )
