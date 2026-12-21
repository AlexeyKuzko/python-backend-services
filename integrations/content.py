"""ASGI-адаптер существующего API; запуск через create_app --factory."""

import asyncio
import importlib
import os

from fastapi.security import HTTPBearer
from starlette.requests import Request
from starlette.responses import JSONResponse

from integrations.client import AuthClient, AuthError, request_id
from integrations.film_access import AgeFilteredElasticsearch, FilmCatalogue


def auth_error_response(exc):
    """Вернуть одинаковые ошибки проверки Auth и политики возраста."""
    headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
    if exc.retry_after is not None:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse(
        {"error": {"code": exc.code}}, status_code=exc.status, headers=headers
    )


class ContentAdapter:
    """Проверять Auth перед обработчиками и кэшем исходного приложения."""

    def __init__(
        self,
        app,
        client: AuthClient,
        permission: str,
        catalogue: FilmCatalogue | None = None,
    ):
        """Выбрать требуемое право для экземпляра API при его запуске."""
        if permission not in {"films:public:read", "films:recent:read"}:
            raise ValueError("Unknown AUTH_CONTENT_PERMISSION")
        self.app = app
        self.client = client
        self.permission = permission
        self.catalogue = catalogue
        self.bearer = HTTPBearer(auto_error=False)

    async def __call__(self, scope, receive, send):
        """Публичный анонимный запрос не зависит от доступности Auth."""
        if scope["type"] == "lifespan":
            try:
                await self.app(scope, receive, send)
            finally:
                try:
                    await asyncio.to_thread(self.client.close)
                finally:
                    if self.catalogue is not None:
                        await self.catalogue.close()
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path != "/api/v1/films" and not path.startswith("/api/v1/films/"):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        try:
            correlation = request_id(request.headers.get("x-request-id"))
        except ValueError:
            response = JSONResponse(
                {"error": {"code": "invalid_request_id"}}, status_code=400
            )
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})["request_id"] = correlation

        async def correlated_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() not in {b"x-request-id", b"cache-control"}
                ] + [
                    (b"x-request-id", correlation.encode("ascii")),
                    (b"cache-control", b"no-store"),
                ]
            await send(message)

        try:
            headers = request.headers.getlist("authorization")
            if len(headers) > 1:
                raise AuthError(401, "authentication_required")
            credentials = await self.bearer(request)
            if headers and credentials is None:
                raise AuthError(401, "authentication_required")
            if credentials:
                user = await asyncio.to_thread(
                    self.client.user,
                    credentials.credentials,
                    correlation,
                    request.headers.get("traceparent"),
                    client_ip=(
                        request.client.host if request.client is not None else None
                    ),
                )
                if not user.allows(self.permission):
                    raise AuthError(403, "permission_denied")
                scope.setdefault("state", {})["auth_user"] = user
            elif self.permission != "films:public:read":
                raise AuthError(401, "authentication_required")
        except AuthError as exc:
            response = auth_error_response(exc)
            await response(scope, receive, correlated_send)
            return
        await self.app(scope, receive, correlated_send)


def create_app():
    """Импортировать API из внешнего PYTHONPATH; исходники не изменять."""
    upstream = importlib.import_module("main").app
    from fastapi import Depends
    from core.config import settings
    from db.cached import CachedFilmStorage, get_cached_film_storage
    from db.elastic import ElasticsearchFilmStorage, get_elastic
    from db.redis import get_cache

    catalogue = FilmCatalogue(
        os.getenv(
            "FILM_CATALOG_URL",
            "http://django:8000/_internal/film-dates",
        )
    )

    def storage(
        request: Request, client=Depends(get_elastic), cache=Depends(get_cache)
    ):
        user = getattr(request.state, "auth_user", None)
        unrestricted = user is not None and user.allows("films:recent:read")
        source = (
            client
            if unrestricted
            else AgeFilteredElasticsearch(
                client,
                catalogue,
                user is not None,
                request.state.request_id,
                request.headers.get("traceparent"),
            )
        )
        films = ElasticsearchFilmStorage(source, settings.elastic_index)
        # Общий кэш содержит всю выдачу; ограниченный просмотр его не читает.
        return CachedFilmStorage(cache, films) if unrestricted else films

    async def access_error(request, exc):
        return auth_error_response(exc)

    upstream.dependency_overrides[get_cached_film_storage] = storage
    upstream.add_exception_handler(AuthError, access_error)
    return ContentAdapter(
        upstream,
        AuthClient(
            os.getenv("AUTH_API_URL", "http://127.0.0.1:8001/api/v1"),
            float(os.getenv("AUTH_TIMEOUT", "2")),
        ),
        os.getenv("AUTH_CONTENT_PERMISSION", "films:public:read"),
        catalogue,
    )
