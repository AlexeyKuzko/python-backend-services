"""Подключение, начальная схема и операции PostgreSQL."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi import Request
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from auth_service.errors import ApiError
from auth_service.models import User
from auth_service.settings import DatabaseSettings


def create_engine(settings: DatabaseSettings):
    """Создать пул без журналирования параметров SQL."""
    return create_async_engine(
        str(settings.database_url), pool_pre_ping=True,
        hide_parameters=True, connect_args={"timeout": 5},
    )


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Выдать сессию на запрос и обработать отказ подключения."""
    try:
        async with request.app.state.session_factory() as session:
            yield session
    except (OSError, TimeoutError) as exc:
        raise ApiError(503, "dependency_unavailable",
                       "PostgreSQL недоступен") from exc
    except DBAPIError as exc:
        sqlstate = getattr(exc.orig, "sqlstate", "") or ""
        if exc.connection_invalidated or sqlstate.startswith("08"):
            raise ApiError(
                503, "dependency_unavailable", "PostgreSQL недоступен"
            ) from exc
        raise


async def create_user(
    session: AsyncSession, email: str, password_hash: str,
    *, is_superuser: bool = False,
) -> User:
    """Сохранить пользователя; уникальность проверяется самой БД."""
    user = User(email=email, password_hash=password_hash,
                is_superuser=is_superuser)
    session.add(user)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        cause = exc.orig.__cause__
        if (
            getattr(exc.orig, "sqlstate", None) == "23505"
            and getattr(cause, "constraint_name", None) == "uq_users_email"
        ):
            raise ApiError(
                409, "email_already_exists", "Email уже зарегистрирован"
            ) from exc
        raise
    return user


async def create_schema(settings: DatabaseSettings) -> None:
    """Применить миграции до последней ревизии."""
    engine = create_engine(settings)
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))

    def upgrade(connection):
        """Передать Alembic уже открытое подключение."""
        config.attributes["connection"] = connection
        command.upgrade(config, "head")

    try:
        async with engine.begin() as connection:
            await connection.run_sync(upgrade)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(create_schema(DatabaseSettings()))
