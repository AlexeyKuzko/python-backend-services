"""Миграции PostgreSQL через asyncpg без DSN в конфигурационном файле."""

import asyncio

from alembic import context

from auth_service.models import Base
from auth_service.settings import DatabaseSettings
from auth_service.storage import create_engine


def run_migrations(connection):
    """Применить ревизии в транзакции переданного подключения."""
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations():
    """Создать и закрыть пул для отдельной команды Alembic."""
    engine = create_engine(DatabaseSettings())
    try:
        async with engine.connect() as connection:
            await connection.run_sync(run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(
        url=str(DatabaseSettings().database_url),
        target_metadata=Base.metadata, literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()
elif context.config.attributes.get("connection") is not None:
    run_migrations(context.config.attributes["connection"])
else:
    asyncio.run(run_async_migrations())
