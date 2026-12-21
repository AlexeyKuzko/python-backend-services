"""Общие Redis-лимиты запросов и попыток до запуска Argon2id."""

import hashlib
import math
from typing import Literal

from fastapi import Request
from redis.exceptions import ConnectionError, TimeoutError

from auth_service.errors import ApiError
from auth_service.security import decode_access_token


ATTEMPT_SCRIPT = """
local retry = 0
for i, key in ipairs(KEYS) do
    if tonumber(redis.call('GET', key) or '0') >= tonumber(ARGV[i]) then
        retry = math.max(retry, 1, redis.call('PTTL', key))
    end
end
if retry > 0 then
    return retry
end
for _, key in ipairs(KEYS) do
    if redis.call('INCR', key) == 1 then
        redis.call('PEXPIRE', key, ARGV[#KEYS + 1])
    end
end
return 0
"""


async def limit_requests(request: Request) -> None:
    """Ограничить API по подписанному sub, иначе по адресу соединения."""
    settings = request.app.state.settings
    identity = request.client.host if request.client is not None else "unknown"
    scope = "ip"
    headers = request.headers.getlist("authorization")
    if len(headers) == 1:
        scheme, _, token = headers[0].partition(" ")
        if scheme.lower() == "bearer" and token:
            try:
                claims = decode_access_token(token, settings)
            except ApiError:
                pass
            else:
                scope, identity = "user", str(claims.sub)
    key = f"requests:{scope}:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
    retry_ms = await request.app.state.redis.eval(
        ATTEMPT_SCRIPT,
        1,
        key,
        getattr(settings, f"request_{scope}_limit"),
        settings.request_window_seconds * 1000,
    )
    if retry_ms:
        raise ApiError(
            429,
            "rate_limit_exceeded",
            "Слишком много запросов",
            retry_after=max(1, math.ceil(retry_ms / 1000)),
        )
    if len(headers) > 1:
        raise ApiError(401, "token_invalid", "Неверный Bearer-токен")


class RequestRateLimitMiddleware:
    """Проверять квоту до чтения тела и разрешения зависимостей FastAPI."""

    def __init__(self, app):
        """Сохранить следующее ASGI-приложение."""
        self.app = app

    async def __call__(self, scope, receive, send):
        """Учитывать все HTTP-запросы к API, включая некорректный JSON."""
        path = scope.get("path", "")
        if scope["type"] == "http" and (
            path == "/api/v1" or path.startswith("/api/v1/")
        ):
            request = Request(scope, receive)
            try:
                await limit_requests(request)
            except ApiError as exc:
                response = await request.app.exception_handlers[ApiError](
                    request,
                    exc,
                )
            except (ConnectionError, TimeoutError) as exc:
                response = await request.app.exception_handlers[ConnectionError](
                    request, exc
                )
            else:
                await self.app(scope, receive, send)
                return
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def limit_attempts(
    request: Request,
    email: str,
    operation: Literal["login", "registration"],
) -> None:
    """Атомарно проверить аккаунт и IP; отказы не продлевают окно."""
    settings = request.app.state.settings
    address = request.client.host if request.client is not None else "unknown"
    keys = [
        f"attempts:{operation}:{scope}:"
        + hashlib.sha256(value.encode("utf-8")).hexdigest()
        for scope, value in (("account", email), ("ip", address))
    ]
    retry_ms = await request.app.state.redis.eval(
        ATTEMPT_SCRIPT,
        len(keys),
        *keys,
        getattr(settings, f"{operation}_account_limit"),
        getattr(settings, f"{operation}_ip_limit"),
        getattr(settings, f"{operation}_window_seconds") * 1000,
    )
    if retry_ms:
        raise ApiError(
            429,
            "rate_limit_exceeded",
            "Слишком много попыток",
            retry_after=max(1, math.ceil(retry_ms / 1000)),
        )
