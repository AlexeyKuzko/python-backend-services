"""Фабрика приложения и жизненный цикл пула PostgreSQL."""

import secrets
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.concurrency import run_in_threadpool

from auth_service.authentication import access_router
from auth_service.errors import ErrorResponse, install_handlers
from auth_service.login import router as login_router
from auth_service.oauth import (
    profile_router as social_router,
    router as oauth_router,
)
from auth_service.rate_limit import RequestRateLimitMiddleware
from auth_service.roles import assignment_router, router as roles_router
from auth_service.security import hash_password
from auth_service.sessions import router as sessions_router
from auth_service.settings import Settings
from auth_service.storage import create_engine
from auth_service.tracing import RequestTracingMiddleware, configure_tracing
from auth_service.users import profile_router, router


def create_app(settings: Settings | None = None) -> FastAPI:
    """Создать приложение без автоматического изменения схемы БД."""
    settings = settings if settings is not None else Settings()
    tracing = configure_tracing(settings)
    engine = create_engine(settings)
    redis = Redis.from_url(
        str(settings.redis_url),
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    yandex_http = httpx.AsyncClient(
        timeout=3,
        follow_redirects=False,
        trust_env=False,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Подготовить фиктивный хеш и закрыть оба пула при завершении."""
        try:
            app.state.dummy_password_hash = await run_in_threadpool(
                hash_password, secrets.token_urlsafe(32)
            )
            yield
        finally:
            try:
                await yandex_http.aclose()
            finally:
                try:
                    await redis.aclose()
                finally:
                    try:
                        await engine.dispose()
                    finally:
                        await run_in_threadpool(tracing.shutdown)

    app = FastAPI(
        title="Auth",
        version="0.8.0",
        lifespan=lifespan,
        responses={
            429: {"model": ErrorResponse, "description": "Превышен лимит запросов"}
        },
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "auto_configure": False,
        },
    )
    app.state.settings = settings
    app.state.redis = redis
    app.state.yandex_http = yandex_http
    app.state.session_factory = async_sessionmaker(engine, expire_on_commit=False)
    install_handlers(app)
    app.add_middleware(RequestRateLimitMiddleware)
    app.add_middleware(
        RequestTracingMiddleware,
        tracer=tracing.get_tracer("auth.http"),
        get_schema=app.openapi,
    )
    app.include_router(router, prefix="/api/v1")
    app.include_router(login_router, prefix="/api/v1")
    app.include_router(sessions_router, prefix="/api/v1")
    app.include_router(profile_router, prefix="/api/v1")
    app.include_router(roles_router, prefix="/api/v1")
    app.include_router(assignment_router, prefix="/api/v1")
    app.include_router(access_router, prefix="/api/v1")
    app.include_router(oauth_router, prefix="/api/v1")
    app.include_router(social_router, prefix="/api/v1")
    return app
