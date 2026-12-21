"""HTTP-клиент Auth с ограниченным ожиданием и автоматическим прерывателем."""

import math
import re
import threading
import time
from dataclasses import dataclass
from ipaddress import ip_address
from uuid import UUID, uuid4

import httpx


class AuthError(Exception):
    """Безопасный результат отказа Auth для приложения-потребителя."""

    def __init__(self, status: int, code: str, retry_after: int | None = None):
        """Не сохранять тело ответа, токен или учётные данные."""
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class AuthUser:
    """Минимальная идентичность пользователя из проверенной Auth-сессии."""

    id: UUID
    email: str
    is_superuser: bool
    permissions: frozenset[str]

    def allows(self, permission: str) -> bool:
        """Публичное право не требует назначения роли."""
        return (
            permission == "films:public:read"
            or self.is_superuser
            or permission in self.permissions
        )


def request_id(value: str | None = None) -> str:
    """Создать идентификатор либо проверить переданный до сетевых запросов."""
    if value is None:
        return str(uuid4())
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value):
        raise ValueError("Invalid X-Request-Id")
    return value


class AuthClient:
    """Потокобезопасный клиент; не повторять запросы входа автоматически."""

    def __init__(self, url: str, timeout: float = 2.0):
        """Ограничить ожидание и доверять только явному адресу Auth."""
        parsed = httpx.URL(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.host
            or parsed.userinfo
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Invalid AUTH_API_URL")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("AUTH_TIMEOUT must be positive and finite")
        self.http = httpx.Client(
            base_url=url.rstrip("/") + "/",
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )
        self.lock = threading.Lock()
        self.failures = 0
        self.open_until = 0.0
        self.probing = False

    def close(self) -> None:
        """Освободить соединения при завершении приложения."""
        self.http.close()

    def _before(self) -> None:
        with self.lock:
            if self.open_until:
                if time.monotonic() < self.open_until or self.probing:
                    raise AuthError(503, "auth_unavailable")
                self.probing = True

    def _failure(self) -> AuthError:
        with self.lock:
            self.failures += 1
            self.probing = False
            if self.failures >= 3:
                self.open_until = time.monotonic() + 5.0
        return AuthError(503, "auth_unavailable")

    def _healthy(self) -> None:
        with self.lock:
            self.failures = 0
            self.open_until = 0.0
            self.probing = False

    def _request(
        self,
        method,
        path,
        *,
        token=None,
        data=None,
        correlation=None,
        traceparent=None,
        client_ip=None,
        expected=200,
    ):
        if token is not None and (
            not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]+", token)
        ):
            raise AuthError(401, "authentication_required")
        headers = {"X-Request-Id": request_id(correlation)}
        if client_ip is not None:
            headers["X-Forwarded-For"] = str(ip_address(client_ip))
        if isinstance(traceparent, str) and re.fullmatch(
            r"[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}",
            traceparent,
        ):
            headers["traceparent"] = traceparent
        if token:
            headers["Authorization"] = "Bearer " + token
        self._before()
        try:
            response = self.http.request(
                method,
                path,
                json=data,
                headers=headers,
            )
        except httpx.HTTPError:
            raise self._failure() from None
        except Exception:
            with self.lock:
                self.probing = False
            raise
        if response.status_code >= 500 or 300 <= response.status_code < 400:
            raise self._failure()
        if response.status_code != expected:
            if response.status_code not in {401, 403, 422, 429}:
                raise self._failure()
            self._healthy()
            code = {
                401: "authentication_required",
                403: "permission_denied",
                422: "validation_error",
                429: "rate_limit_exceeded",
            }
            retry = response.headers.get("Retry-After", "")
            retry_after = (
                int(retry)
                if response.status_code == 429
                and re.fullmatch(r"[0-9]{1,10}", retry)
                and int(retry) > 0
                else None
            )
            raise AuthError(
                response.status_code, code[response.status_code], retry_after
            )
        if expected == 204:
            self._healthy()
            return {}
        try:
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError
        except ValueError:
            raise self._failure() from None
        return result

    def user(
        self,
        token: str,
        correlation: str | None = None,
        traceparent: str | None = None,
        client_ip: str | None = None,
    ) -> AuthUser:
        """Проверить токен через Auth и разобрать данные пользователя."""
        data = self._request(
            "GET",
            "users/me",
            token=token,
            correlation=correlation,
            traceparent=traceparent,
            client_ip=client_ip,
        )
        try:
            if (
                type(data["is_superuser"]) is not bool
                or not isinstance(data["email"], str)
                or not data["email"]
                or not isinstance(data["permissions"], list)
                or not all(isinstance(p, str) for p in data["permissions"])
            ):
                raise ValueError
            user = AuthUser(
                UUID(data["id"]),
                data["email"],
                data["is_superuser"],
                frozenset(data["permissions"]),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise self._failure() from None
        self._healthy()
        return user

    def login(
        self,
        email: str,
        password: str,
        correlation: str | None = None,
        traceparent: str | None = None,
        client_ip: str | None = None,
    ):
        """Вернуть только access-токен и срок для серверной Django-сессии."""
        data = self._request(
            "POST",
            "auth/login",
            correlation=correlation,
            traceparent=traceparent,
            client_ip=client_ip,
            data={"email": email, "password": password},
        )
        if (
            not isinstance(data.get("access_token"), str)
            or not data["access_token"]
            or type(data.get("expires_in")) is not int
            or data["expires_in"] <= 0
        ):
            raise self._failure()
        self._healthy()
        return data["access_token"], min(data["expires_in"], 900)

    def revoke(
        self,
        token: str,
        correlation: str | None = None,
        traceparent: str | None = None,
        client_ip: str | None = None,
    ) -> None:
        """Отозвать только сессию, использованную для входа в Django."""
        self._request(
            "POST",
            "auth/logout",
            token=token,
            correlation=correlation,
            traceparent=traceparent,
            client_ip=client_ip,
            expected=204,
        )
