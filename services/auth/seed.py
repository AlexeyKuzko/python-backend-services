"""Create demo identities once. Never promote or reset an existing user."""

import asyncio
import os

from sqlalchemy.dialects.postgresql import insert

from auth_service.models import Role, User
from auth_service.security import hash_password
from auth_service.settings import DatabaseSettings
from auth_service.storage import create_engine, create_schema
from auth_service.users import Registration


async def prepare() -> None:
    settings = DatabaseSettings()
    await create_schema(settings)
    engine = create_engine(settings)
    try:
        async with engine.begin() as db:
            for name in ("admin", "viewer"):
                account = Registration(
                    email=f"{name}@example.com",
                    password=os.environ[f"DEMO_{name.upper()}_PASSWORD"],
                )
                await db.execute(
                    insert(User)
                    .values(
                        email=str(account.email),
                        password_hash=hash_password(account.password),
                        is_superuser=name == "admin",
                    )
                    .on_conflict_do_nothing(index_elements=[User.email])
                )
            await db.execute(
                insert(Role)
                .values(
                    name="Premieres",
                    permissions=["films:recent:read"],
                )
                .on_conflict_do_nothing(index_elements=[Role.name])
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(prepare())
