"""Управление ролями и назначениями с инвалидированием кэша прав."""

from uuid import UUID

from fastapi import APIRouter, Body, Depends, Request, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from auth_service.authentication import require_superuser
from auth_service.errors import ApiError, ErrorResponse
from auth_service.models import Role, User, UserRole
from auth_service.pagination import PaginationParams
from auth_service.permissions import Permission
from auth_service.storage import get_session


class RoleCreate(BaseModel):
    """Строгие поля роли с известными системе правами."""

    model_config = ConfigDict(strict=True, extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=255)
    permissions: list[Permission]

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value):
        """Удалить крайние пробелы, сохраняя регистр имени."""
        return value.strip() if isinstance(value, str) else value

    @field_validator("permissions")
    @classmethod
    def unique_permissions(cls, value):
        """Хранить каждое право один раз в стабильном порядке."""
        return sorted(set(value)) if value is not None else value


class RoleUpdate(RoleCreate):
    """Частичное изменение; null допускается только для description."""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    permissions: list[Permission] | None = None

    @model_validator(mode="after")
    def require_changes(self):
        """Отклонить пустой PATCH и null имени или списка прав."""
        if not self.model_fields_set or any(
            getattr(self, field) is None
            for field in self.model_fields_set - {"description"}
        ):
            raise ValueError("Укажите изменяемые поля роли")
        return self


class RoleResponse(BaseModel):
    """Публичное представление роли."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    description: str | None
    permissions: list[str]


class RolePage(BaseModel):
    """Страница ролей с параметрами пагинации."""

    items: list[RoleResponse]
    limit: int
    offset: int


class EmptyRequest(BaseModel):
    """Операции без полей отклоняют дополнительный JSON."""

    model_config = ConfigDict(strict=True, extra="forbid")


async def locked_role(session: AsyncSession, role_id: UUID) -> Role:
    """Сериализовать изменения роли, её удаление и назначения."""
    role = await session.scalar(
        select(Role)
        .where(Role.id == role_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if role is None:
        raise ApiError(404, "role_not_found", "Роль не найдена")
    return role


async def commit_role(session: AsyncSession) -> None:
    """Сохранить роль; конфликт уникального имени вернуть как 409."""
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if (
            getattr(exc.orig, "sqlstate", None) == "23505"
            and getattr(exc.orig.__cause__, "constraint_name", None) == "uq_roles_name"
        ):
            raise ApiError(409, "role_already_exists", "Имя роли занято") from exc
        raise


async def invalidate_members(request: Request, user_ids: list[UUID]) -> None:
    """Удалить кэш затронутых пользователей после подтверждения БД."""
    if user_ids:
        await request.app.state.redis.delete(
            *(f"authz:{user_id}" for user_id in user_ids)
        )


router = APIRouter(
    prefix="/roles",
    tags=["roles"],
    dependencies=[Depends(require_superuser)],
)
assignment_router = APIRouter(
    prefix="/users",
    tags=["roles"],
    dependencies=[Depends(require_superuser)],
)
errors = {code: {"model": ErrorResponse} for code in (401, 403, 422, 500, 503)}


@router.post(
    "",
    status_code=201,
    response_model=RoleResponse,
    responses={**errors, 409: {"model": ErrorResponse}},
)
async def create_role(
    data: RoleCreate,
    session: AsyncSession = Depends(get_session),
) -> Role:
    """Создать роль с уникальным именем."""
    role = Role(**data.model_dump())
    session.add(role)
    await commit_role(session)
    return role


@router.get("", response_model=RolePage, responses=errors)
async def list_roles(
    pagination: PaginationParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> RolePage:
    """Просмотреть роли в порядке имени, затем UUID."""
    roles = await session.scalars(
        select(Role)
        .order_by(Role.name, Role.id)
        .limit(pagination.limit)
        .offset(pagination.offset)
    )
    return RolePage(
        items=[RoleResponse.model_validate(role) for role in roles],
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.patch(
    "/{role_id}",
    response_model=RoleResponse,
    responses={**errors, 404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def change_role(
    role_id: UUID,
    data: RoleUpdate,
    session: AsyncSession = Depends(get_session),
) -> Role:
    """Атомарно изменить роль и версию, не загружая её участников."""
    role = await locked_role(session, role_id)
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(role, field, value)
    role.version += 1
    await commit_role(session)
    return role


@router.delete(
    "/{role_id}",
    status_code=204,
    response_class=Response,
    responses={**errors, 404: {"model": ErrorResponse}},
)
async def delete_role(
    role_id: UUID,
    session: AsyncSession = Depends(get_session),
    data: EmptyRequest | None = Body(default=None),
) -> Response:
    """Удалить роль с назначениями; кэш обнаружит отсутствующую версию."""
    role = await locked_role(session, role_id)
    await session.delete(role)
    await session.commit()
    return Response(status_code=204)


async def change_assignment(
    user_id: UUID,
    role_id: UUID,
    assigned: bool,
    request: Request,
    session: AsyncSession,
) -> Response:
    """Идемпотентно изменить назначение существующих объектов."""
    user = await session.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True),
    )
    if user is None:
        raise ApiError(404, "user_not_found", "Пользователь не найден")
    await locked_role(session, role_id)
    assignment = await session.get(UserRole, (user_id, role_id))
    if assigned:
        if assignment is None:
            session.add(UserRole(user_id=user_id, role_id=role_id))
            user.roles_version += 1
    elif assignment is not None:
        await session.delete(assignment)
        user.roles_version += 1
    await session.commit()
    await invalidate_members(request, [user_id])
    return Response(status_code=204)


@assignment_router.put(
    "/{user_id}/roles/{role_id}",
    status_code=204,
    response_class=Response,
    responses={**errors, 404: {"model": ErrorResponse}},
)
async def assign_role(
    user_id: UUID,
    role_id: UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
    data: EmptyRequest | None = Body(default=None),
) -> Response:
    """Назначить роль пользователю."""
    return await change_assignment(user_id, role_id, True, request, session)


@assignment_router.delete(
    "/{user_id}/roles/{role_id}",
    status_code=204,
    response_class=Response,
    responses={**errors, 404: {"model": ErrorResponse}},
)
async def revoke_role(
    user_id: UUID,
    role_id: UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
    data: EmptyRequest | None = Body(default=None),
) -> Response:
    """Отозвать роль у пользователя."""
    return await change_assignment(user_id, role_id, False, request, session)
