"""Регистрация, изменение собственного профиля и чтение истории."""

from datetime import UTC, datetime
import time
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    IPvAnyAddress,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from auth_service.authentication import CurrentSession, get_current_session
from auth_service.errors import ApiError, ErrorResponse
from auth_service.models import LoginHistory, User
from auth_service.pagination import PaginationParams
from auth_service.permissions import Permission, get_authorization
from auth_service.rate_limit import limit_attempts
from auth_service.security import hash_password, verify_password
from auth_service.storage import create_user, get_session


class Registration(BaseModel):
    """Строгий запрос регистрации с нормализацией только email."""

    model_config = ConfigDict(extra="forbid", strict=True)
    email: EmailStr = Field(max_length=254)
    password: str = Field(min_length=15, max_length=128)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value):
        """Удалить крайние пробелы и привести email к нижнему регистру."""
        return value.strip().lower() if isinstance(value, str) else value


class UserResponse(BaseModel):
    """Публичные данные пользователя без хеша и служебных флагов."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    email: str
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        """Передавать время в UTC независимо от настроек PostgreSQL."""
        return value.astimezone(UTC)


async def register_user(session: AsyncSession, data: Registration) -> User:
    """Хешировать вне event loop и сохранить учётную запись."""
    password_hash = await run_in_threadpool(hash_password, data.password)
    return await create_user(session, str(data.email), password_hash)


router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    status_code=201,
    response_model=UserResponse,
    responses={code: {"model": ErrorResponse} for code in (409, 422, 429, 500, 503)},
)
async def register(
    data: Registration,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> User:
    """Зарегистрировать пользователя без выдачи токенов."""
    await limit_attempts(request, str(data.email), "registration")
    return await register_user(session, data)


class ProfileUpdate(Registration):
    """Частичный запрос с прежними ограничениями email и нового пароля."""

    email: EmailStr | None = Field(default=None, max_length=254)
    password: str | None = Field(default=None, min_length=15, max_length=128)
    current_password: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def require_changes(self):
        """Разрешить пропуск поля, но не пустой PATCH или явный null."""
        changes = self.model_fields_set - {"current_password"}
        if not changes or any(getattr(self, name) is None for name in changes):
            raise ValueError("Укажите email и/или password без null")
        return self


class HistoryResponse(BaseModel):
    """Публичные поля одного успешного входа."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    occurred_at: datetime
    ip_address: IPvAnyAddress | None
    user_agent: str | None

    @field_validator("occurred_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        """Передавать время входа в UTC."""
        return value.astimezone(UTC)


class HistoryPage(BaseModel):
    """Страница собственной истории с параметрами выборки."""

    items: list[HistoryResponse]
    limit: int
    offset: int


async def update_profile(
    session: AsyncSession,
    request: Request,
    current: CurrentSession,
    data: ProfileUpdate,
) -> User:
    """Атомарно изменить профиль и отозвать версии при смене пароля."""
    original_hash = await session.scalar(
        select(User.password_hash).where(User.id == current.user_id)
    )
    await session.rollback()
    if original_hash is not None:
        if data.current_password is None:
            raise ApiError(422, "validation_error", "Укажите текущий пароль")
        if not await run_in_threadpool(
            verify_password,
            original_hash,
            data.current_password,
        ):
            raise ApiError(401, "invalid_credentials", "Неверный текущий пароль")
    else:
        if data.password is None:
            raise ApiError(
                409, "password_required", "Сначала установите локальный пароль"
            )
        authenticated_at = await request.app.state.redis.hget(
            f"session:{current.sid}",
            "oauth_authenticated_at",
        )
        if (
            authenticated_at is None
            or not 0 <= int(time.time()) - int(authenticated_at) <= 300
        ):
            raise ApiError(
                401, "oauth_reauthentication_required", "Повторите вход через Yandex"
            )
    password_hash = None
    if data.password is not None:
        password_hash = await run_in_threadpool(hash_password, data.password)
    user = await session.scalar(
        select(User)
        .where(User.id == current.user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        user is None
        or user.auth_version != current.auth_version
        or user.password_hash != original_hash
    ):
        raise ApiError(401, "session_inactive", "Сессия завершена")
    if data.email is not None:
        user.email = str(data.email)
    if password_hash is not None:
        user.password_hash = password_hash
        user.auth_version += 1
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if (
            getattr(exc.orig, "sqlstate", None) == "23505"
            and getattr(exc.orig.__cause__, "constraint_name", None) == "uq_users_email"
        ):
            raise ApiError(
                409, "email_already_exists", "Email уже зарегистрирован"
            ) from exc
        raise
    if password_hash is not None:
        await request.app.state.redis.delete(f"authz:{current.user_id}")
    return user


profile_router = APIRouter(prefix="/users", tags=["users"])


class CurrentUserResponse(UserResponse):
    """Идентичность и права владельца проверенной сессии для интеграций."""

    is_superuser: bool
    permissions: list[Permission]


@profile_router.get(
    "/me",
    response_model=CurrentUserResponse,
    responses={code: {"model": ErrorResponse} for code in (401, 422, 500, 503)},
)
async def current_user(
    request: Request,
    current: CurrentSession = Depends(get_current_session),
    session: AsyncSession = Depends(get_session),
) -> CurrentUserResponse:
    """Вернуть данные только после проверки токена, сессии и её версии."""
    user = await session.get(User, current.user_id)
    if user is None:
        raise ApiError(401, "session_inactive", "Сессия завершена")
    profile = UserResponse.model_validate(user)
    is_superuser = user.is_superuser
    await session.rollback()
    authorization = await get_authorization(
        session,
        request.app.state.redis,
        current.user_id,
    )
    return CurrentUserResponse(
        **profile.model_dump(),
        is_superuser=is_superuser,
        permissions=sorted(authorization.permissions),
    )


@profile_router.patch(
    "/me",
    response_model=UserResponse,
    responses={code: {"model": ErrorResponse} for code in (401, 409, 422, 500, 503)},
)
async def change_profile(
    data: ProfileUpdate,
    request: Request,
    current: CurrentSession = Depends(get_current_session),
    session: AsyncSession = Depends(get_session),
) -> User:
    """Изменить email и/или пароль владельца действующей сессии."""
    return await update_profile(session, request, current, data)


@profile_router.get(
    "/me/login-history",
    response_model=HistoryPage,
    responses={code: {"model": ErrorResponse} for code in (401, 422, 500, 503)},
)
async def login_history(
    pagination: PaginationParams = Depends(),
    current: CurrentSession = Depends(get_current_session),
    session: AsyncSession = Depends(get_session),
) -> HistoryPage:
    """Прочитать только свою историю в порядке времени и UUID по убыванию."""
    rows = await session.scalars(
        select(LoginHistory)
        .where(LoginHistory.user_id == current.user_id)
        .order_by(LoginHistory.occurred_at.desc(), LoginHistory.id.desc())
        .limit(pagination.limit)
        .offset(pagination.offset)
    )
    return HistoryPage(
        items=[HistoryResponse.model_validate(row) for row in rows],
        limit=pagination.limit,
        offset=pagination.offset,
    )
