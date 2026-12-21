"""Изоляция API-проверок в явно указанной тестовой PostgreSQL."""

import os
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url

from auth_service.models import User


@pytest.fixture
def settings():
    """Разрешить очистку только БД с префиксом auth_test_."""
    from auth_service.settings import Settings

    dsn = os.environ.get("AUTH_TEST_DATABASE_URL")
    if not dsn or not (make_url(dsn).database or "").startswith("auth_test_"):
        pytest.fail(
            "Задайте AUTH_TEST_DATABASE_URL для отдельной auth_test_* БД")
    redis_url = os.environ.get("AUTH_TEST_REDIS_URL")
    if not redis_url or make_url(redis_url).database != "15":
        pytest.fail("Задайте AUTH_TEST_REDIS_URL для отдельной Redis БД 15")
    return Settings(
        database_url=dsn, redis_url=redis_url,
        jwt_secret=os.environ["AUTH_TEST_JWT_SECRET"],
    )


@pytest_asyncio.fixture
async def app(settings):
    """Создать схему и очистить таблицы только тестовой БД."""
    from auth_service.main import create_app
    from auth_service.storage import create_schema

    await create_schema(settings)
    application = create_app(settings)
    async with application.router.lifespan_context(application):
        for pattern in ("session:*", "authz:*", "attempts:*", "requests:*"):
            keys = [key async for key in application.state.redis.scan_iter(
                match=pattern
            )]
            if keys:
                await application.state.redis.delete(*keys)
        async with application.state.session_factory() as session:
            await session.execute(
                text(
                    "TRUNCATE users, roles, user_roles, login_history CASCADE"
                )
            )
            await session.commit()
        yield application


@pytest_asyncio.fixture
async def client(app):
    """Обращаться к настоящему приложению с обработкой серверных ошибок."""
    async with AsyncClient(
        headers={"X-Request-Id": "test-request"},
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as connection:
        yield connection


@pytest_asyncio.fixture
async def actors(client, app):
    """Создать администратора и обычного пользователя с сессиями."""
    result = {}
    for name in ("admin", "member"):
        payload = {"email": f"{name}@example.com",
                   "password": "valid password 🐍"}
        registered = await client.post("/api/v1/auth/register", json=payload)
        assert registered.status_code == 201
        user = registered.json()
        if name == "admin":
            async with app.state.session_factory() as session:
                stored = await session.get(User, UUID(user["id"]))
                stored.is_superuser = True
                await session.commit()
        logged_in = await client.post("/api/v1/auth/login", json=payload)
        assert logged_in.status_code == 200
        result[name] = {**user, **logged_in.json()}
    return result


@pytest_asyncio.fixture
async def role(client, actors):
    """Создать роль доступа к недавним фильмам через настоящий API."""
    response = await client.post("/api/v1/roles", json={
        "name": "subscribers", "description": "Подписчики",
        "permissions": ["films:recent:read"],
    }, headers={"Authorization": "Bearer " + actors["admin"]["access_token"]})
    assert response.status_code == 201
    return response.json()
