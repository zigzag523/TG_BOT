"""Вход в Playerok через PlayerokAPI 0.3.0.

Для OTP используется новый acc.auth_service на sapi.playerok.com. Старый
acc.auth обращается к /rest-api/public/auth и не используется. Сессия
сохраняется в зашифрованный SecretStore; email и OTP не пишутся в логи/БД.

Необязательный client_factory оставлен для совместимости со старыми тестами и
локальными адаптерами, использующими прежний HTTP-клиент.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

SESSION_MARKER = "__playerok_session_v1__"
SESSION_COOKIE_NAMES = frozenset({"token", "access", "refresh"})
_CODE_RE = re.compile(r"[^A-Za-z0-9_.\-]")


def safe_code(value: Any) -> str:
    """Оставляет только безопасный короткий код ошибки API."""
    return _CODE_RE.sub("", str(value or ""))[:64]


class AuthFlowError(Exception):
    def __init__(self, message: str = "", code: str = ""):
        super().__init__(message)
        self.code = code


class OtpSendError(AuthFlowError):
    """Playerok не принял запрос письма."""


class OtpRejected(AuthFlowError):
    """Код неверный или просрочен."""


class TwoFactorRequired(AuthFlowError):
    """Playerok запросил второй фактор."""


class AuthUnavailable(AuthFlowError):
    """Сеть, сервер, лимит или некорректный ответ сервиса авторизации."""


def _status(error: BaseException) -> int | None:
    value = getattr(error, "status_code", None)
    if value is None:
        value = getattr(getattr(error, "response", None), "status_code", None)
    return value if isinstance(value, int) else None


def _error_code(error: BaseException) -> str:
    payload = getattr(error, "payload", None)
    if isinstance(payload, dict):
        return safe_code(payload.get("code") or payload.get("errorCode"))
    return ""


def _map_error(error: BaseException, *, sending: bool) -> AuthFlowError:
    """Преобразует исключения SDK в безопасные ошибки сценария входа."""
    status = _status(error)
    code = _error_code(error)
    name = type(error).__name__

    if status == 409 and sending:
        # Сценарий обрабатывает 409 отдельно: Playerok уже отправил письмо.
        return OtpSendError("HTTP 409", code)
    if status == 429 or (status is not None and status >= 500):
        return AuthUnavailable(f"HTTP {status}", code)
    if status is not None and (status in (400, 401, 403, 404, 422)):
        return OtpSendError(f"HTTP {status}", code) if sending else OtpRejected(f"HTTP {status}", code)

    if name in {"NetworkError", "RequestTimeoutError", "ConnectError", "ConnectTimeout", "TimeoutException"}:
        return AuthUnavailable(name, code)
    if sending:
        return OtpSendError(name, code)
    return AuthUnavailable(name, code)


def _pack_sdk_session(account: Any) -> str:
    """Собирает минимальный набор сессионных cookies из SDK-клиента."""
    token = getattr(account, "token", None)
    http = getattr(account, "http", None)
    client = getattr(http, "client", None)
    jar = getattr(getattr(client, "cookies", None), "jar", None)
    cookies: list[dict[str, Any]] = []
    if jar is not None:
        for cookie in jar:
            if cookie.name not in SESSION_COOKIE_NAMES or not cookie.value:
                continue
            domain = str(cookie.domain or ".playerok.com").lower()
            if not (domain == "playerok.com" or domain.endswith(".playerok.com")):
                continue
            cookies.append({
                "name": cookie.name,
                "value": cookie.value,
                "domain": domain,
                "path": str(cookie.path or "/"),
                "secure": bool(cookie.secure),
                "expires": cookie.expires,
            })
    if not isinstance(token, str) or not token.strip():
        # В новой схеме token может отсутствовать, но SDK выставляет access как
        # рабочий token через HttpTransport.token.
        raise AuthUnavailable("SessionTokenMissing")
    if not any(row["name"] in {"token", "access"} for row in cookies):
        # Некоторые версии SDK не отдают jar через публичный API; сам token
        # всё равно достаточен для обратной совместимости.
        cookies.append({"name": "token", "value": token, "domain": ".playerok.com", "path": "/"})
    return json.dumps({SESSION_MARKER: 1, "token": token, "cookies": cookies},
                      ensure_ascii=False, separators=(",", ":"))


class SdkOtpSession:
    """Авторизационная сессия PlayerokAPI 0.3.0 (acc.auth_service)."""

    supports_two_factor = True

    def __init__(self, account: Any):
        self._account = account
        self._auth = getattr(account, "auth_service", None)
        if self._auth is None:
            raise AuthUnavailable("PlayerokAPI 0.3.0 auth_service отсутствует")
        self._email: str | None = None
        self._second_factor_result: Any = None

    async def send(self, email: str) -> str:
        try:
            await self._auth.send_otp(email)
        except Exception as error:  # SDK HTTPError может содержать URL/payload — наружу их не передаём
            if _status(error) == 409:
                self._email = email
                return "already_sent"
            raise _map_error(error, sending=True) from None
        self._email = email
        return "sent"

    async def confirm(self, code: str) -> str:
        if self._email is None:
            raise AuthUnavailable("OtpEmailMissing")
        try:
            result = await self._auth.confirm_otp(self._email, code)
        except Exception as error:
            raise _map_error(error, sending=False) from None
        if bool(getattr(result, "requires_two_factor", False)):
            self._second_factor_result = result
            raise TwoFactorRequired("TwoFactorRequired")
        return _pack_sdk_session(self._account)

    async def confirm_two_factor(self, code: str) -> str:
        if self._second_factor_result is None:
            raise AuthUnavailable("SecondFactorSessionMissing")
        try:
            token = await self._auth.confirm_second_factor(self._second_factor_result, code)
            # auth_service сам сохраняет cookie и обновляет Account.token.
            # Старый тип возвращаемого значения (str) поддержан для тестовых
            # адаптеров, но в PlayerokAPI 0.3.0 обычно возвращается SessionInfo.
            if isinstance(token, str) and token.strip():
                self._account.token = token
        except Exception as error:
            raise _map_error(error, sending=False) from None
        self._second_factor_result = None
        return _pack_sdk_session(self._account)

    async def close(self) -> None:
        try:
            await self._account.aclose()
        except Exception:  # закрытие временной сессии не должно маскировать основную ошибку
            pass


# ---------------------------------------------------------------------------
# Совместимый адаптер старого самописного HTTP-потока. Нужен только когда
# PlayerokOtpAuth(client_factory=...) явно передан извне (в старых тестах).
# В штатном запуске используется SDK выше.

AUTH_BASE = "https://sapi.playerok.com/auth/v1/auth"
AUTH_HEADERS = {
    "Origin": "https://playerok.com",
    "Referer": "https://playerok.com/profile/auth",
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
}
SEND_OK = (200, 201, 202, 204, 409)
RETRY_SAFE_ERRORS = ("ConnectError", "ConnectTimeout")


def _default_client() -> Any:
    import httpx
    return httpx.AsyncClient(headers=AUTH_HEADERS, timeout=httpx.Timeout(25.0, connect=8.0), follow_redirects=True)


def _json(response: Any) -> dict:
    try:
        data = response.json() if response.content else {}
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


class OtpSession:
    supports_two_factor = False

    def __init__(self, client: Any):
        self._client = client
        self._email: str | None = None

    async def send(self, email: str) -> str:
        response = None
        for attempt in range(2):
            try:
                response = await self._client.post(f"{AUTH_BASE}/send-otp", json={"email": email})
                break
            except Exception as error:  # noqa: BLE001
                if attempt == 0 and type(error).__name__ in RETRY_SAFE_ERRORS:
                    continue
                raise OtpSendError(type(error).__name__) from None
        if response.status_code not in SEND_OK:
            raise OtpSendError(f"HTTP {response.status_code}", safe_code(_json(response).get("code")))
        self._email = email
        return "already_sent" if response.status_code == 409 else "sent"

    async def confirm(self, code: str) -> str:
        if self._email is None:
            raise AuthUnavailable("OtpEmailMissing")
        try:
            response = await self._client.post(f"{AUTH_BASE}/confirm-otp",
                                               json={"email": self._email, "otpCode": code})
        except Exception as error:  # noqa: BLE001
            raise AuthUnavailable(type(error).__name__) from None
        data = _json(response)
        status = response.status_code
        if not 200 <= status < 300:
            error_code = safe_code(data.get("code"))
            if status >= 500 or status == 429:
                raise AuthUnavailable(f"HTTP {status}", error_code)
            raise OtpRejected(f"HTTP {status}", error_code)
        if data.get("requiresTwoFactor") is True:
            raise TwoFactorRequired("TwoFactorRequired")
        token = next((c.value for c in self._client.cookies.jar if c.name == "token" and c.value), None)
        if not token:
            raise AuthUnavailable("SessionTokenMissing")
        return token

    async def confirm_two_factor(self, code: str) -> str:
        raise AuthUnavailable("TwoFactorNotSupportedByLegacyAdapter")

    async def close(self) -> None:
        try:
            await self._client.aclose()
        except Exception:
            pass


class PlayerokOtpAuth:
    def __init__(self, client_factory: Callable[[], Any] | None = None):
        self._legacy_factory = client_factory

    def begin(self):
        if self._legacy_factory is not None:
            return OtpSession(self._legacy_factory())
        try:
            from PlayerokAPI import Account
            # OTP — неидемпотентные POST: не включаем внутренние повторы SDK.
            account = Account(headers={"Apollo-Require-Preflight": "true"}, retries=0, rate_limit=None)
        except Exception as error:
            raise AuthUnavailable(f"PlayerokSDKUnavailable:{type(error).__name__}") from None
        if not hasattr(account, "auth_service"):
            # Не используем старый acc.auth: он отправляет запрос на
            # /rest-api/public/auth/send-otp, который на текущей площадке
            # отвечает HTTP 500.
            import asyncio
            try:
                asyncio.get_running_loop().create_task(account.aclose())
            except Exception:
                pass
            raise AuthUnavailable("Требуется PlayerokAPI 0.3.0 с account.auth_service")
        return SdkOtpSession(account)
