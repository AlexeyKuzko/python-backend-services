"""Консольное создание суперпользователя без раскрытия пароля."""

import asyncio
from uuid import UUID

import pytest
from argon2 import PasswordHasher
from sqlalchemy import func, select

from auth_service.models import User


@pytest.mark.asyncio
async def test_cli_creates_superuser_and_admin_can_login(
    app,
    client,
    settings,
    monkeypatch,
    capsys,
):
    """CLI требует только PostgreSQL и создаёт администратора с хешем."""
    from auth_service import superuser

    monkeypatch.setenv("DATABASE_URL", str(settings.database_url))
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.setattr(superuser, "getpass", lambda prompt: "valid password 🐍")
    result = await asyncio.to_thread(superuser.main, ["--email", " ADMIN@EXAMPLE.COM "])
    assert result == 0
    assert "valid password" not in capsys.readouterr().out
    async with app.state.session_factory() as session:
        user = await session.scalar(select(User))
        assert user.email == "admin@example.com" and user.is_superuser
        assert user.auth_version == 0
        assert PasswordHasher().verify(user.password_hash, "valid password 🐍")
    login = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "admin@example.com",
            "password": "valid password 🐍",
        },
    )
    assert login.status_code == 200
    response = await client.post(
        "/api/v1/roles",
        json={
            "name": "subscribers",
            "permissions": ["films:recent:read"],
        },
        headers={"Authorization": "Bearer " + login.json()["access_token"]},
    )
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_cli_does_not_promote_existing_user(
    app,
    client,
    settings,
    monkeypatch,
    capsys,
):
    """Занятый email даёт отказ без смены пароля или повышения привилегий."""
    from auth_service import superuser

    registered = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "user@example.com",
            "password": "original password 🐍",
        },
    )
    assert registered.status_code == 201
    monkeypatch.setenv("DATABASE_URL", str(settings.database_url))
    monkeypatch.setattr(superuser, "getpass", lambda prompt: "replacement password 🐍")
    result = await asyncio.to_thread(superuser.main, ["--email", "USER@example.com"])
    assert result == 1
    assert "replacement password" not in str(capsys.readouterr())
    async with app.state.session_factory() as session:
        user = await session.get(User, UUID(registered.json()["id"]))
        assert not user.is_superuser
        assert PasswordHasher().verify(user.password_hash, "original password 🐍")


@pytest.mark.parametrize(
    "email,password",
    [
        ("bad-email", "valid password 🐍"),
        ("user@example.com", "x" * 14),
        ("user@example.com", "🐍" * 129),
    ],
)
@pytest.mark.asyncio
async def test_cli_rejects_invalid_input(
    app,
    settings,
    monkeypatch,
    capsys,
    email,
    password,
):
    """CLI применяет ограничения регистрации, не печатая исходные значения."""
    from auth_service import superuser

    monkeypatch.setenv("DATABASE_URL", str(settings.database_url))
    monkeypatch.setattr(superuser, "getpass", lambda prompt: password)
    result = await asyncio.to_thread(superuser.main, ["--email", email])
    assert result == 1
    assert password not in str(capsys.readouterr())
    async with app.state.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 0


@pytest.mark.asyncio
async def test_cli_password_confirmation(app, settings, monkeypatch):
    """Несовпавшее подтверждение не создаёт учётную запись."""
    from auth_service import superuser

    monkeypatch.setenv("DATABASE_URL", str(settings.database_url))
    answers = iter(["first password 🐍", "different password 🐍"])
    monkeypatch.setattr(superuser, "getpass", lambda prompt: next(answers))
    result = await asyncio.to_thread(superuser.main, ["--email", "admin@example.com"])
    assert result == 1
    async with app.state.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 0


@pytest.mark.asyncio
async def test_cli_requires_hidden_password_input(app, settings, monkeypatch):
    """CLI не переходит к открытому вводу при отсутствии терминала."""
    from auth_service import superuser
    from getpass import GetPassWarning

    monkeypatch.setenv("DATABASE_URL", str(settings.database_url))

    def unavailable_terminal(prompt):
        """Сигнализировать невозможность скрытого ввода."""
        raise GetPassWarning("no terminal")

    monkeypatch.setattr(superuser, "getpass", unavailable_terminal)
    result = await asyncio.to_thread(superuser.main, ["--email", "admin@example.com"])
    assert result == 1


@pytest.mark.asyncio
async def test_cli_postgresql_failure(settings, monkeypatch, capsys):
    """Недоступная PostgreSQL даёт код 1 без раскрытия DSN и пароля."""
    import socket
    from auth_service import superuser

    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        monkeypatch.setenv(
            "DATABASE_URL",
            (
                f"postgresql+asyncpg://user:fake-secret@127.0.0.1:{port}"
                "/auth_test_unavailable"
            ),
        )
        monkeypatch.setattr(superuser, "getpass", lambda prompt: "valid password 🐍")
        result = await asyncio.to_thread(
            superuser.main, ["--email", "admin@example.com"]
        )
    assert result == 1
    output = str(capsys.readouterr())
    assert "fake-secret" not in output and "valid password" not in output
