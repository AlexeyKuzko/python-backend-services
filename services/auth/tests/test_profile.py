"""Изменение собственного профиля и приватная история успешных входов."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest
import pytest_asyncio
from argon2 import PasswordHasher
from sqlalchemy import delete, func, select

from auth_service.models import LoginHistory, User


@pytest_asyncio.fixture
async def account(client):
    """Зарегистрировать пользователя и выполнить один успешный вход."""
    payload = {"email": "user@example.com", "password": "valid password 🐍"}
    registered = await client.post("/api/v1/auth/register", json=payload)
    assert registered.status_code == 201
    logged_in = await client.post("/api/v1/auth/login", json=payload)
    assert logged_in.status_code == 200
    return registered.json(), logged_in.json()


@pytest.mark.parametrize(
    "changes",
    [
        {"email": "new@example.com"},
        {"password": "new password 🐍🐍"},
        {"email": "new@example.com", "password": "new password 🐍🐍"},
    ],
)
@pytest.mark.parametrize(
    "confirmation,status",
    [
        ({}, 422),
        ({"current_password": "incorrect password"}, 401),
    ],
)
@pytest.mark.asyncio
async def test_profile_requires_current_password(
    client,
    app,
    account,
    changes,
    confirmation,
    status,
):
    """Украденный access не позволяет заменить учётные данные."""
    user, tokens = account
    response = await client.patch(
        "/api/v1/users/me",
        json=changes | confirmation,
        headers={"Authorization": "Bearer " + tokens["access_token"]},
    )
    assert response.status_code == status
    async with app.state.session_factory() as session:
        stored = await session.get(User, UUID(user["id"]))
        assert stored.email == user["email"] and stored.auth_version == 0
        assert PasswordHasher().verify(
            stored.password_hash,
            "valid password 🐍",
        )
    assert "incorrect password" not in response.text


@pytest.mark.asyncio
async def test_email_change_preserves_password_and_session(
    client,
    app,
    account,
):
    """Сменить нормализованный email без изменения пароля и версии."""
    user, tokens = account
    async with app.state.session_factory() as session:
        before = await session.get(User, UUID(user["id"]))
        original_hash = before.password_hash
    response = await client.patch(
        "/api/v1/users/me",
        json={
            "current_password": "valid password 🐍",
            "email": "  NEW@EXAMPLE.COM  ",
        },
        headers={"Authorization": "Bearer " + tokens["access_token"]},
    )
    assert response.status_code == 200
    assert response.json() == {**user, "email": "new@example.com"}
    async with app.state.session_factory() as session:
        stored = await session.get(User, UUID(user["id"]))
        assert stored.password_hash == original_hash
        assert stored.auth_version == 0
    history = await client.get(
        "/api/v1/users/me/login-history",
        headers={
            "Authorization": "Bearer " + tokens["access_token"],
        },
    )
    assert history.status_code == 200
    for email, expected in (("user@example.com", 401), ("new@example.com", 200)):
        login = await client.post(
            "/api/v1/auth/login",
            json={
                "email": email,
                "password": "valid password 🐍",
            },
        )
        assert login.status_code == expected


@pytest.mark.asyncio
async def test_password_change_revokes_all_old_sessions(client, app, account):
    """Смена точного пароля отзывает все прежние пары, включая текущую."""
    user, first = account
    second = await client.post(
        "/api/v1/auth/login",
        json={
            "email": user["email"],
            "password": "valid password 🐍",
        },
    )
    assert second.status_code == 200
    password = "  Новый e\u0301 пароль 🐍  "
    response = await client.patch(
        "/api/v1/users/me",
        json={
            "current_password": "valid password 🐍",
            "password": password,
        },
        headers={"Authorization": "Bearer " + first["access_token"]},
    )
    assert response.status_code == 200
    assert response.json() == user
    assert not await app.state.redis.exists(f"authz:{user['id']}")
    async with app.state.session_factory() as session:
        stored = await session.get(User, UUID(user["id"]))
        assert stored.auth_version == 1
        assert PasswordHasher().verify(stored.password_hash, password)
        assert await session.scalar(select(func.count()).select_from(LoginHistory)) == 2
    for tokens in (first, second.json()):
        history = await client.get(
            "/api/v1/users/me/login-history",
            headers={
                "Authorization": "Bearer " + tokens["access_token"],
            },
        )
        assert history.status_code == 401
        assert history.json()["error"]["code"] == "session_inactive"
        refresh = await client.post(
            "/api/v1/auth/refresh",
            json={
                "refresh_token": tokens["refresh_token"],
            },
        )
        assert refresh.status_code == 401
    for candidate, expected in (
        ("valid password 🐍", 401),
        (password.strip(), 401),
        (password, 200),
    ):
        login = await client.post(
            "/api/v1/auth/login",
            json={
                "email": user["email"],
                "password": candidate,
            },
        )
        assert login.status_code == expected


@pytest.mark.asyncio
async def test_combined_profile_update(client, account):
    """Один PATCH изменяет email и пароль вместе."""
    user, tokens = account
    response = await client.patch(
        "/api/v1/users/me",
        json={
            "current_password": "valid password 🐍",
            "email": "new@example.com",
            "password": "new password 🐍🐍",
        },
        headers={"Authorization": "Bearer " + tokens["access_token"]},
    )
    assert response.status_code == 200
    assert response.json() == {**user, "email": "new@example.com"}
    login = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "new@example.com",
            "password": "new password 🐍🐍",
        },
    )
    assert login.status_code == 200


@pytest.mark.asyncio
async def test_duplicate_email_rolls_back_password_change(
    client,
    app,
    account,
):
    """Конфликт email не применяет пароль, версию или сброс кэша."""
    user, tokens = account
    registered = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "occupied@example.com",
            "password": "valid password 🐍",
        },
    )
    assert registered.status_code == 201
    original_cache = await app.state.redis.get(f"authz:{user['id']}")
    response = await client.patch(
        "/api/v1/users/me",
        json={
            "current_password": "valid password 🐍",
            "email": " OCCUPIED@example.com ",
            "password": "new password 🐍🐍",
        },
        headers={"Authorization": "Bearer " + tokens["access_token"]},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_already_exists"
    assert "new password" not in response.text
    async with app.state.session_factory() as session:
        stored = await session.get(User, UUID(user["id"]))
        assert stored.email == "user@example.com"
        assert stored.auth_version == 0
        assert PasswordHasher().verify(stored.password_hash, "valid password 🐍")
    assert await app.state.redis.get(f"authz:{user['id']}") == original_cache
    refresh = await client.post(
        "/api/v1/auth/refresh",
        json={
            "refresh_token": tokens["refresh_token"],
        },
    )
    assert refresh.status_code == 200


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"email": None},
        {"password": None},
        {"email": "bad-email"},
        {"email": 123},
        {"password": "x" * 14},
        {"password": "🐍" * 129},
        {"password": 123456789012345},
        {"is_superuser": True},
        {"auth_version": 42},
        {"id": "another-user"},
    ],
)
@pytest.mark.asyncio
async def test_invalid_profile_update(client, app, account, payload):
    """Пустой PATCH, null, неверные типы и служебные поля дают 422."""
    user, tokens = account
    response = await client.patch(
        "/api/v1/users/me",
        json={"current_password": "valid password 🐍"} | payload,
        headers={"Authorization": "Bearer " + tokens["access_token"]},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    async with app.state.session_factory() as session:
        stored = await session.get(User, UUID(user["id"]))
        assert stored.email == user["email"] and stored.auth_version == 0
        assert PasswordHasher().verify(stored.password_hash, "valid password 🐍")


@pytest.mark.parametrize("password", ["x" * 15, "🐍" * 128, " " * 15])
@pytest.mark.asyncio
async def test_new_password_boundaries(client, account, password):
    """Новый пароль допускает границы длины, Unicode и пробелы."""
    user, tokens = account
    response = await client.patch(
        "/api/v1/users/me",
        json={
            "current_password": "valid password 🐍",
            "password": password,
        },
        headers={"Authorization": "Bearer " + tokens["access_token"]},
    )
    assert response.status_code == 200
    login = await client.post(
        "/api/v1/auth/login",
        json={
            "email": user["email"],
            "password": password,
        },
    )
    assert login.status_code == 200


@pytest.mark.asyncio
async def test_password_hashing_is_off_event_loop(
    client,
    account,
    monkeypatch,
):
    """Хеширование при PATCH выполняется вне потока event loop."""
    from auth_service import users

    original = users.hash_password
    thread_ids = []

    def capture_thread(password):
        """Наблюдать поток настоящего Argon2id."""
        thread_ids.append(threading.get_ident())
        return original(password)

    monkeypatch.setattr(users, "hash_password", capture_thread)
    response = await client.patch(
        "/api/v1/users/me",
        json={
            "current_password": "valid password 🐍",
            "password": "new password 🐍🐍",
        },
        headers={"Authorization": "Bearer " + account[1]["access_token"]},
    )
    assert response.status_code == 200
    assert thread_ids and thread_ids[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_concurrent_password_change_cannot_reuse_revoked_session(
    client,
    app,
    account,
    monkeypatch,
):
    """После первой смены пароля второй PATCH прежней сессии отклоняется."""
    from auth_service import users

    original = users.hash_password
    barrier = threading.Barrier(2)

    def synchronize_hash(password):
        """Допустить оба авторизованных запроса к блокировке строки."""
        value = original(password)
        barrier.wait(timeout=5)
        return value

    monkeypatch.setattr(users, "hash_password", synchronize_hash)
    await app.state.redis.delete(f"authz:{account[0]['id']}")
    responses = await asyncio.gather(
        *[
            client.patch(
                "/api/v1/users/me",
                json={
                    "password": password,
                    "current_password": "valid password 🐍",
                },
                headers={
                    "Authorization": "Bearer " + account[1]["access_token"],
                },
            )
            for password in ("first password 🐍", "second password 🐍")
        ]
    )
    assert sorted(response.status_code for response in responses) == [200, 401]
    async with app.state.session_factory() as session:
        stored = await session.get(User, UUID(account[0]["id"]))
        assert stored.auth_version == 1


@pytest.mark.asyncio
async def test_history_is_private_ordered_and_paginated(client, app, account):
    """Отбирать владельца и сортировать совпадения времени по UUID."""
    user, tokens = account
    stamp = datetime(2026, 1, 2, 3, tzinfo=timezone(timedelta(hours=3)))
    async with app.state.session_factory() as session:
        await session.execute(delete(LoginHistory))
        other = User(email="other@example.com", password_hash="unused")
        session.add(other)
        await session.flush()
        session.add(LoginHistory(user_id=other.id, user_agent="private"))
        for number, time in ((1, stamp - timedelta(days=1)), (2, stamp), (3, stamp)):
            session.add(
                LoginHistory(
                    id=UUID(int=number),
                    user_id=UUID(user["id"]),
                    occurred_at=time,
                    ip_address="2001:db8::1",
                    user_agent="browser",
                )
            )
        await session.commit()
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    response = await client.get("/api/v1/users/me/login-history", headers=headers)
    assert response.status_code == 200
    page = response.json()
    assert page["limit"] == 20 and page["offset"] == 0
    assert [item["id"] for item in page["items"]] == [
        str(UUID(int=3)),
        str(UUID(int=2)),
        str(UUID(int=1)),
    ]
    entry = page["items"][0]
    assert set(entry) == {"id", "occurred_at", "ip_address", "user_agent"}
    assert entry["occurred_at"] == "2026-01-02T00:00:00Z"
    assert entry["ip_address"] == "2001:db8::1"
    response = await client.get(
        "/api/v1/users/me/login-history",
        headers=headers,
        params={"limit": 1, "offset": 1},
    )
    assert response.status_code == 200
    assert response.json() == {
        "items": [page["items"][1]],
        "limit": 1,
        "offset": 1,
    }
    response = await client.get(
        "/api/v1/users/me/login-history",
        headers=headers,
        params={"limit": 100, "offset": 3},
    )
    assert response.status_code == 200
    assert response.json() == {"items": [], "limit": 100, "offset": 3}


@pytest.mark.asyncio
async def test_history_default_limit_and_nullable_fields(client, app, account):
    """Вернуть не более 20 записей и допустимые null для IP и User-Agent."""
    async with app.state.session_factory() as session:
        await session.execute(delete(LoginHistory))
        for number in range(25):
            session.add(
                LoginHistory(
                    user_id=UUID(account[0]["id"]),
                    occurred_at=datetime(2026, 1, 1, tzinfo=UTC)
                    + timedelta(seconds=number),
                )
            )
        await session.commit()
    response = await client.get(
        "/api/v1/users/me/login-history",
        headers={
            "Authorization": "Bearer " + account[1]["access_token"],
        },
    )
    assert response.status_code == 200
    page = response.json()
    assert len(page["items"]) == 20
    assert all(
        item["ip_address"] is None and item["user_agent"] is None
        for item in page["items"]
    )
    assert page["items"][0]["occurred_at"] == "2026-01-01T00:00:24Z"


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": -1},
        {"limit": "wrong"},
        {"offset": -1},
        {"offset": "1.5"},
        {"offset": 9223372036854775808},
        {"offset": 10**100},
    ],
)
@pytest.mark.asyncio
async def test_invalid_history_pagination(client, account, params):
    """Отклонить неверные границы и типы пагинации общим ответом 422."""
    response = await client.get(
        "/api/v1/users/me/login-history",
        params=params,
        headers={"Authorization": "Bearer " + account[1]["access_token"]},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_history_pagination_accepts_maximum_offset(client, account):
    """Максимальный bigint допустим и возвращает пустую историю."""
    response = await client.get(
        "/api/v1/users/me/login-history",
        params={"offset": 9223372036854775807},
        headers={"Authorization": "Bearer " + account[1]["access_token"]},
    )
    assert response.status_code == 200
    assert response.json() == {
        "items": [],
        "limit": 20,
        "offset": 9223372036854775807,
    }


@pytest.mark.parametrize(
    "method,path",
    [
        ("PATCH", "/api/v1/users/me"),
        ("GET", "/api/v1/users/me/login-history"),
    ],
)
@pytest.mark.parametrize(
    "authorization,code",
    [
        (None, "authentication_required"),
        ("Bearer broken", "token_invalid"),
    ],
)
@pytest.mark.asyncio
async def test_profile_endpoints_require_authentication(
    client,
    method,
    path,
    authorization,
    code,
):
    """Изменение профиля и чтение истории требуют действующего Bearer."""
    headers = {"Authorization": authorization} if authorization else {}
    kwargs = (
        {"json": {"email": "new@example.com", "current_password": "valid password 🐍"}}
        if method == "PATCH"
        else {}
    )
    response = await client.request(method, path, headers=headers, **kwargs)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == code
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_profile_email_conflict_under_concurrency(client, account):
    """Два пользователя не могут одновременно занять один email."""
    payload = {"email": "other@example.com", "password": "valid password 🐍"}
    registration = await client.post("/api/v1/auth/register", json=payload)
    assert registration.status_code == 201
    other = await client.post("/api/v1/auth/login", json=payload)
    assert other.status_code == 200
    responses = await asyncio.gather(
        *[
            client.patch(
                "/api/v1/users/me",
                json={
                    "current_password": "valid password 🐍",
                    "email": "shared@example.com",
                },
                headers={"Authorization": "Bearer " + tokens["access_token"]},
            )
            for tokens in (account[1], other.json())
        ]
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    failed = next(response for response in responses if response.status_code == 409)
    assert failed.json()["error"]["code"] == "email_already_exists"


@pytest.mark.asyncio
async def test_cache_failure_after_password_commit(client, app, account, monkeypatch):
    """Сбой сброса кэша даёт 503, но подтверждённый пароль уже изменён."""
    from redis.asyncio import Redis
    from redis.exceptions import ConnectionError

    user, tokens = account
    original = Redis.delete

    async def failed_cache_delete(redis, *keys):
        """Имитировать отказ только при сбросе кэша после COMMIT."""
        if keys == (f"authz:{user['id']}",):
            raise ConnectionError("temporary cache deletion failure")
        return await original(redis, *keys)

    monkeypatch.setattr(Redis, "delete", failed_cache_delete)
    response = await client.patch(
        "/api/v1/users/me",
        json={
            "current_password": "valid password 🐍",
            "password": "new password 🐍🐍",
        },
        headers={"Authorization": "Bearer " + tokens["access_token"]},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dependency_unavailable"
    assert "new password" not in response.text
    async with app.state.session_factory() as session:
        stored = await session.get(User, UUID(user["id"]))
        assert stored.auth_version == 1
        assert PasswordHasher().verify(stored.password_hash, "new password 🐍🐍")
    refresh = await client.post(
        "/api/v1/auth/refresh",
        json={
            "refresh_token": tokens["refresh_token"],
        },
    )
    assert refresh.status_code == 401


@pytest.mark.parametrize(
    "dependency,method,path",
    [
        (dependency, method, path)
        for dependency in ("redis", "postgres")
        for method, path in (
            ("PATCH", "/api/v1/users/me"),
            ("GET", "/api/v1/users/me/login-history"),
        )
    ],
)
@pytest.mark.asyncio
async def test_profile_dependency_unavailable(
    app,
    account,
    settings,
    dependency,
    method,
    path,
):
    """Реальный отказ подключения даёт 503, не изменяя пользователя."""
    import socket
    from httpx import ASGITransport, AsyncClient
    from pydantic import PostgresDsn, RedisDsn
    from auth_service.main import create_app

    await app.state.redis.delete(f"authz:{account[0]['id']}")
    with socket.socket() as reserved_port:
        reserved_port.bind(("127.0.0.1", 0))
        port = reserved_port.getsockname()[1]
        if dependency == "redis":
            update = {"redis_url": RedisDsn(f"redis://127.0.0.1:{port}/15")}
        else:
            update = {
                "database_url": PostgresDsn(
                    f"postgresql+asyncpg://auth_test@127.0.0.1:{port}/auth_test_down"
                )
            }
        failed_app = create_app(settings.model_copy(update=update))
        async with failed_app.router.lifespan_context(failed_app):
            async with AsyncClient(
                headers={"X-Request-Id": "test-request"},
                transport=ASGITransport(
                    app=failed_app,
                    raise_app_exceptions=False,
                ),
                base_url="http://test",
            ) as client:
                kwargs = (
                    {
                        "json": {
                            "email": "new@example.com",
                            "current_password": "valid password 🐍",
                        }
                    }
                    if method == "PATCH"
                    else {}
                )
                response = await client.request(
                    method,
                    path,
                    headers={
                        "Authorization": "Bearer " + account[1]["access_token"],
                    },
                    **kwargs,
                )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dependency_unavailable"
    assert "127.0.0.1" not in response.text
    async with app.state.session_factory() as session:
        stored = await session.get(User, UUID(account[0]["id"]))
        assert stored.email == account[0]["email"] and stored.auth_version == 0
