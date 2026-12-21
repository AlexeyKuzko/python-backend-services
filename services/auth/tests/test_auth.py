"""Ответы регистрации, пароли, отказы и ограничения PostgreSQL."""

import asyncio
import socket
import threading
from datetime import datetime
from uuid import UUID

import pytest
from argon2 import PasswordHasher, extract_parameters
from argon2.exceptions import VerifyMismatchError
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import delete, func, inspect, select

from auth_service.main import create_app
from auth_service.models import LoginHistory, Role, User, UserRole
from auth_service.settings import Settings


@pytest.mark.asyncio
async def test_registration_persists_user(client, app):
    """Вернуть публичные поля и сохранить хеш, а не открытый пароль."""
    password = "пароль с пробелом 🐍"
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "  USER@EXAMPLE.COM  ",
            "password": password,
        },
    )
    assert response.status_code == 201
    assert set(response.json()) == {"id", "email", "created_at"}
    assert response.json()["email"] == "user@example.com"
    UUID(response.json()["id"])
    assert (
        datetime.fromisoformat(response.json()["created_at"])
        .utcoffset()
        .total_seconds()
        == 0
    )
    async with app.state.session_factory() as session:
        user = await session.scalar(select(User))
        assert str(user.id) == response.json()["id"]
        assert PasswordHasher().verify(user.password_hash, password)
        assert user.is_superuser is False
        assert user.auth_version == 0


@pytest.mark.asyncio
async def test_duplicate_email_under_concurrency(client, app):
    """Два конкурентных запроса создают ровно одну учётную запись."""
    responses = await asyncio.gather(
        *[
            client.post(
                "/api/v1/auth/register",
                json={
                    "email": email,
                    "password": "конкурентный пароль",
                },
            )
            for email in ("USER@example.com", " user@example.com ")
        ]
    )
    assert sorted(response.status_code for response in responses) == [201, 409]
    conflict = next(r for r in responses if r.status_code == 409)
    assert conflict.json()["error"]["code"] == "email_already_exists"
    assert conflict.json()["error"]["details"] == []
    async with app.state.session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(User))
        assert count == 1


@pytest.mark.parametrize("password", ["x" * 15, "🐍" * 128, " " * 15])
@pytest.mark.asyncio
async def test_password_boundaries(client, password):
    """Допустить границы длины, Unicode и пароль из пробелов."""
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "user@example.com",
            "password": password,
        },
    )
    assert response.status_code == 201


@pytest.mark.parametrize(
    "changes",
    [
        {"password": "x" * 14},
        {"password": "🐍" * 129},
        {"password": ""},
        {"password": None},
        {"password": 123456789012345},
        {"email": "invalid"},
        {"email": None},
        {"email": 123},
        {"is_superuser": True},
        {"unknown": "sensitive-value"},
    ],
)
@pytest.mark.asyncio
async def test_invalid_registration(client, app, changes):
    """Отклонить некорректные поля без сохранения пользователя."""
    payload = {"email": "user@example.com", "password": "valid password 🐍"}
    payload.update(changes)
    response = await client.post("/api/v1/auth/register", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["details"]
    assert "sensitive-value" not in response.text
    if payload["password"]:
        assert str(payload["password"]) not in response.text
    async with app.state.session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(User))
        assert count == 0


@pytest.mark.parametrize("body", ["{}", "[]", "null", '{"password":"secret'])
@pytest.mark.asyncio
async def test_invalid_json(client, body):
    """Вернуть общий формат 422 для пропущенных полей и неверного JSON."""
    response = await client.post(
        "/api/v1/auth/register",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "secret" not in response.text


@pytest.mark.asyncio
async def test_password_bytes_salts_and_parameters(client, app):
    """Не изменять пароль; использовать разные соли и заданные параметры."""
    password = "  ПаРоЛь e\u0301 🐍  "
    for email in ("one@example.com", "two@example.com"):
        response = await client.post(
            "/api/v1/auth/register",
            json={
                "email": email,
                "password": password,
            },
        )
        assert response.status_code == 201
    async with app.state.session_factory() as session:
        hashes = list(await session.scalars(select(User.password_hash)))
    assert hashes[0] != hashes[1]
    for password_hash in hashes:
        assert PasswordHasher().verify(password_hash, password)
        for changed in (password.strip(), password.replace("e\u0301", "é")):
            with pytest.raises(VerifyMismatchError):
                PasswordHasher().verify(password_hash, changed)
        params = extract_parameters(password_hash)
        assert password_hash.startswith("$argon2id$v=19$")
        assert (params.memory_cost, params.time_cost, params.parallelism) == (
            19456,
            2,
            1,
        )
        assert (params.salt_len, params.hash_len) == (16, 32)


@pytest.mark.asyncio
async def test_hashing_runs_outside_event_loop(client, monkeypatch):
    """Дорогое хеширование выполняется в другом потоке."""
    from auth_service import users

    original = users.hash_password
    thread_ids = []

    def capture_thread(password):
        """Измерить поток без подмены настоящего хеширования."""
        thread_ids.append(threading.get_ident())
        return original(password)

    monkeypatch.setattr(users, "hash_password", capture_thread)
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "user@example.com",
            "password": "valid password 🐍",
        },
    )
    assert response.status_code == 201
    assert thread_ids and thread_ids[0] != threading.get_ident()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/auth/register",
        "/api/v1/auth/login",
    ],
)
async def test_database_unavailable(settings, path):
    """Отказ реального подключения возвращает безопасный 503."""
    with socket.socket() as reserved_port:
        reserved_port.bind(("127.0.0.1", 0))
        port = reserved_port.getsockname()[1]
        app = create_app(
            Settings(
                database_url=(
                    f"postgresql+asyncpg://auth_test@127.0.0.1:{port}/auth_test_down"
                ),
                redis_url=settings.redis_url,
                jwt_secret=settings.jwt_secret,
            )
        )
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                headers={"X-Request-Id": "test-request"},
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                response = await client.post(
                    path,
                    json={
                        "email": "user@example.com",
                        "password": "valid password 🐍",
                    },
                )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dependency_unavailable"
    assert "127.0.0.1" not in response.text


@pytest.mark.asyncio
async def test_internal_error_hides_details(client, monkeypatch):
    """Не передавать внутренние сведения при неожиданном сбое."""
    from auth_service import users

    def failing_hash(password):
        """Имитировать независимый от клиентского ввода сбой библиотеки."""
        raise RuntimeError("internal-secret")

    monkeypatch.setattr(users, "hash_password", failing_hash)
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "user@example.com",
            "password": "valid password 🐍",
        },
    )
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "internal-secret" not in response.text


@pytest.mark.asyncio
async def test_schema_constraints(app):
    """Проверить фактические таблицы, индексы и внешние ключи PostgreSQL."""
    async with app.state.session_factory() as session:
        connection = await session.connection()

        def read_schema(sync_connection):
            """Прочитать фактическую схему, а не ORM-описание."""
            schema = inspect(sync_connection)
            return {
                "tables": schema.get_table_names(),
                "users": schema.get_columns("users"),
                "unique": schema.get_unique_constraints("users"),
                "pk": schema.get_pk_constraint("user_roles"),
                "fks": schema.get_foreign_keys("user_roles"),
                "roles": schema.get_indexes("user_roles"),
                "history": schema.get_indexes("login_history"),
            }

        schema = await connection.run_sync(read_schema)
    assert set(schema["tables"]) == {
        "users",
        "roles",
        "user_roles",
        "login_history",
        "alembic_version",
        "social_accounts",
    }
    assert any(item["column_names"] == ["email"] for item in schema["unique"])
    columns = {column["name"]: column for column in schema["users"]}
    assert columns["email"]["type"].length == 254
    assert {name for name, column in columns.items() if column["nullable"]} == {
        "password_hash"
    }
    assert columns["created_at"]["type"].timezone is True
    assert set(schema["pk"]["constrained_columns"]) == {"user_id", "role_id"}
    assert all(fk["options"]["ondelete"] == "CASCADE" for fk in schema["fks"])
    assert any(i["column_names"] == ["role_id"] for i in schema["roles"])
    history_index = next(
        i
        for i in schema["history"]
        if i["column_names"] == ["user_id", "occurred_at", "id"]
    )
    assert history_index["column_sorting"] == {
        "occurred_at": ("desc",),
        "id": ("desc",),
    }


@pytest.mark.asyncio
async def test_schema_has_migration_revision(app):
    """Подготовка БД применяет версионированную схему Alembic."""
    async with app.state.session_factory() as session:
        connection = await session.connection()
        tables = await connection.run_sync(
            lambda c: inspect(c).get_table_names(),
        )
    assert "alembic_version" in tables


@pytest.mark.asyncio
async def test_schema_upgrade_preserves_existing_data(app, settings):
    """Обновить исходную схему с данными; повторный запуск идемпотентен."""
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from auth_service.storage import create_schema

    async with app.state.session_factory() as session:
        user = User(email="existing@example.com", password_hash="existing")
        role = Role(name="existing", permissions=["films:recent:read"])
        session.add_all([user, role])
        await session.flush()
        session.add_all(
            [
                UserRole(user_id=user.id, role_id=role.id),
                LoginHistory(user_id=user.id, user_agent="existing browser"),
            ]
        )
        await session.commit()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    engine = app.state.session_factory.kw["bind"]

    def previous_revision(connection):
        """Вернуть только схему ролей; исходные строки сохраняются."""
        config.attributes["connection"] = connection
        command.downgrade(config, "0001")

    async with engine.begin() as connection:
        await connection.run_sync(previous_revision)
    await create_schema(settings)
    await create_schema(settings)
    async with app.state.session_factory() as session:
        connection = await session.connection()
        columns = await connection.run_sync(
            lambda c: inspect(c).get_columns("roles"),
        )
        assert "version" in {column["name"] for column in columns}
        assert await session.scalar(text("SELECT version FROM roles")) == 0
        assert (
            await session.scalar(
                text(
                    "SELECT roles_version FROM users",
                )
            )
            == 0
        )
        assert await session.scalar(text("SELECT email FROM users")) == (
            "existing@example.com"
        )
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM user_roles",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                text(
                    "SELECT user_agent FROM login_history",
                )
            )
            == "existing browser"
        )


@pytest.mark.parametrize("model", [User, Role])
@pytest.mark.asyncio
async def test_assignment_cascade(app, model):
    """Удаление пользователя или роли удаляет назначение роли."""
    async with app.state.session_factory() as session:
        user = User(email="user@example.com", password_hash="unused")
        role = Role(name="subscribers", permissions=["films:recent:read"])
        session.add_all([user, role])
        await session.flush()
        session.add(UserRole(user_id=user.id, role_id=role.id))
        await session.commit()
        await session.execute(delete(model))
        await session.commit()
        count = await session.scalar(select(func.count()).select_from(UserRole))
        assert count == 0


def test_settings_from_environment(monkeypatch):
    """Настройки читаются из окружения и не раскрывают DSN в repr."""
    dsn = "postgresql+asyncpg://user:fake-secret@localhost/auth"
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/15")
    monkeypatch.setenv("JWT_SECRET", "unit-test-signing-key-32-bytes-long")
    assert str(Settings().database_url) == dsn
    assert "fake-secret" not in repr(Settings())


@pytest.mark.parametrize(
    "dsn",
    [
        "sqlite:///auth.db",
        "postgresql://localhost/auth",
    ],
)
def test_settings_reject_wrong_driver(dsn):
    """Не разрешать неподдерживаемую БД или синхронный драйвер."""
    with pytest.raises(ValidationError):
        Settings(database_url=dsn)


@pytest.mark.asyncio
async def test_openapi_registration_contract(app):
    """Документировать реализованную регистрацию и её ответы."""
    operation = app.openapi()["paths"]["/api/v1/auth/register"]["post"]
    assert set(operation["responses"]) == {
        "201",
        "409",
        "422",
        "429",
        "500",
        "503",
    }


@pytest.mark.parametrize(
    "operation,first_status",
    [
        ("login", 401),
        ("register", 201),
    ],
)
@pytest.mark.asyncio
async def test_auth_rate_limit_precedes_argon2(
    client,
    app,
    monkeypatch,
    operation,
    first_status,
):
    """Третья попытка даёт 429 без дорогостоящей проверки или хеширования."""
    from auth_service import login, users

    app.state.settings = app.state.settings.model_copy(
        update={
            "login_account_limit": 2,
            "login_ip_limit": 10,
            "registration_account_limit": 2,
            "registration_ip_limit": 10,
        }
    )
    module = login if operation == "login" else users
    name = "verify_password" if operation == "login" else "hash_password"
    original = getattr(module, name)
    calls = []

    def measure_hash(*args):
        """Посчитать настоящие операции Argon2id."""
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(module, name, measure_hash)
    path = f"/api/v1/auth/{operation}"
    payload = {"email": "user@example.com", "password": "valid password 🐍"}
    first = await client.post(path, json=payload)
    assert first.status_code == first_status
    second = await client.post(
        path,
        json={
            **payload,
            "email": " USER@EXAMPLE.COM ",
        },
    )
    assert second.status_code == (401 if operation == "login" else 409)
    response = await client.post(path, json=payload)
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limit_exceeded"
    assert int(response.headers["Retry-After"]) > 0
    assert len(calls) == 2


@pytest.mark.parametrize("operation", ["login", "register"])
@pytest.mark.asyncio
async def test_rate_limit_shared_by_workers_and_client_ip(
    app,
    operation,
):
    """Счётчик IP общий между приложениями; X-Forwarded-For не обходит его."""
    from httpx import ASGITransport, AsyncClient

    settings = app.state.settings.model_copy(
        update={
            "login_ip_limit": 2,
            "registration_ip_limit": 2,
        }
    )
    app.state.settings = settings
    other = create_app(settings)
    async with other.router.lifespan_context(other):
        async with (
            AsyncClient(
                headers={"X-Request-Id": "test-request"},
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as first,
            AsyncClient(
                headers={"X-Request-Id": "test-request"},
                transport=ASGITransport(app=other),
                base_url="http://test",
            ) as second,
        ):
            for number, client in enumerate((first, second, first)):
                response = await client.post(
                    f"/api/v1/auth/{operation}",
                    json={
                        "email": f"user{number}@example.com",
                        "password": "valid password 🐍",
                    },
                    headers={"X-Forwarded-For": f"192.0.2.{number}"},
                )
                expected = 401 if operation == "login" else 201
                assert response.status_code == (expected if number < 2 else 429)


@pytest.mark.parametrize("operation", ["login", "register"])
@pytest.mark.asyncio
async def test_rate_limit_is_atomic_and_expires(client, app, operation):
    """Конкурентные попытки не превышают лимит; окно истекает без продления."""
    import asyncio

    app.state.settings = app.state.settings.model_copy(
        update={
            "login_account_limit": 2,
            "registration_account_limit": 2,
            "login_window_seconds": 1,
            "registration_window_seconds": 1,
        }
    )
    payload = {"email": "user@example.com", "password": "valid password 🐍"}
    path = f"/api/v1/auth/{operation}"
    responses = await asyncio.gather(
        *[client.post(path, json=payload) for _ in range(6)]
    )
    assert sum(response.status_code == 429 for response in responses) == 4
    await asyncio.sleep(1.05)
    response = await client.post(path, json=payload)
    assert response.status_code == (401 if operation == "login" else 409)
