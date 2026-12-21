"""Загрузка и кратковременный кэш объединённых прав пользователя."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth_service.errors import ApiError
from auth_service.models import Role, User, UserRole


Permission = Literal["films:public:read", "films:recent:read"]


class Authorization(BaseModel):
    """Данные для последующей проверки версии и прав пользователя."""

    permissions: set[str]
    is_superuser: bool
    auth_version: int
    roles_version: int | None = None
    role_versions: dict[UUID, int] | None = None


async def get_authorization(
    session: AsyncSession,
    redis: Redis,
    user_id: UUID,
) -> Authorization:
    """Прочитать кэш без продления TTL; при промахе загрузить PostgreSQL."""
    key = f"authz:{user_id}"
    cached = await redis.get(key)
    if cached is not None:
        authorization = Authorization.model_validate_json(cached)
        versions = authorization.role_versions
        async with session.begin():
            current = (
                await session.execute(
                    select(
                        User.auth_version,
                        User.roles_version,
                        User.is_superuser,
                    ).where(User.id == user_id)
                )
            ).one_or_none()
            if current is None:
                raise ApiError(404, "user_not_found", "Пользователь не найден")
            if (
                authorization.auth_version == current.auth_version
                and authorization.roles_version == current.roles_version
                and authorization.is_superuser == current.is_superuser
                and versions is not None
            ):
                actual = (
                    dict(
                        (
                            await session.execute(
                                select(Role.id, Role.version).where(
                                    Role.id.in_(versions)
                                ),
                            )
                        ).all()
                    )
                    if versions
                    else {}
                )
                if actual == versions:
                    return authorization
    async with session.begin():
        user = await session.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True),
        )
        if user is None:
            raise ApiError(404, "user_not_found", "Пользователь не найден")
        roles = (
            await session.execute(
                select(Role.id, Role.version, Role.permissions)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(UserRole.user_id == user_id)
            )
        ).all()
        authorization = Authorization(
            permissions={right for role in roles for right in role.permissions},
            is_superuser=user.is_superuser,
            auth_version=user.auth_version,
            roles_version=user.roles_version,
            role_versions={role.id: role.version for role in roles},
        )
    await redis.set(key, authorization.model_dump_json(), ex=30)
    return authorization
