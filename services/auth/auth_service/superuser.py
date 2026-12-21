"""Консольное создание суперпользователя с безопасным вводом пароля."""

import argparse
import asyncio
from getpass import GetPassWarning, getpass
import sys
import warnings

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.concurrency import run_in_threadpool

from auth_service.errors import ApiError
from auth_service.security import hash_password
from auth_service.settings import DatabaseSettings
from auth_service.storage import create_engine, create_user
from auth_service.users import Registration


async def create_superuser(settings: DatabaseSettings, data: Registration):
    """Создать новую учётную запись; существующих пользователей не менять."""
    engine = create_engine(settings)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            password_hash = await run_in_threadpool(
                hash_password, data.password
            )
            return await create_user(
                session, str(data.email), password_hash, is_superuser=True
            )
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Прочитать email и скрытый пароль; вернуть код завершения команды."""
    parser = argparse.ArgumentParser(
        description="Создать суперпользователя Auth")
    parser.add_argument("--email", required=True,
                        help="Email новой учётной записи")
    args = parser.parse_args(argv)
    try:
        settings = DatabaseSettings()
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("Пароль: ")
            confirmation = getpass("Повторите пароль: ")
        if password != confirmation:
            print("Пароли не совпадают", file=sys.stderr)
            return 1
        data = Registration(email=args.email, password=password)
        asyncio.run(create_superuser(settings, data))
    except ValidationError:
        print("Проверьте DATABASE_URL, email и длину пароля (15–128 символов)",
              file=sys.stderr)
        return 1
    except GetPassWarning:
        print("Для скрытого ввода пароля нужен терминал", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("Создание отменено", file=sys.stderr)
        return 1
    except ApiError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    except (OSError, TimeoutError, DBAPIError):
        print("Не удалось сохранить пользователя в PostgreSQL",
              file=sys.stderr)
        return 1
    print("Суперпользователь создан")
    return 0


if __name__ == "__main__":
    sys.exit(main())
