"""Проверка Bearer, действующей сессии и версии авторизации."""

import time
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from auth_service.errors import ApiError, ErrorResponse
from auth_service.permissions import Permission, get_authorization
from auth_service.security import decode_access_token
from auth_service.storage import get_session


class StoredSession(BaseModel):
    """Поля сессии, прочитанные из Redis hash."""

    user_id: UUID
    refresh_hash: str
    auth_version: int
    expires_at: int


class CurrentSession(BaseModel):
    """Подтверждённая сессия для защищённой операции."""

    user_id: UUID
    sid: UUID
    auth_version: int
    expires_at: int


bearer = HTTPBearer(auto_error=False)


async def get_current_session(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: AsyncSession = Depends(get_session),
) -> CurrentSession:
    """Проверить токен и сопоставить его с сессией и кэшем версии."""
    if credentials is None:
        if request.headers.get("authorization") is None:
            raise ApiError(
                401, "authentication_required", "Требуется Bearer-токен"
            )
        raise ApiError(401, "token_invalid", "Неверный Bearer-токен")
    claims = decode_access_token(
        credentials.credentials, request.app.state.settings
    )
    redis = request.app.state.redis
    data = await redis.hgetall(f"session:{claims.sid}")
    if not data:
        raise ApiError(401, "session_inactive", "Сессия завершена")
    stored = StoredSession.model_validate(data)
    if stored.user_id != claims.sub or stored.expires_at <= int(time.time()):
        raise ApiError(401, "session_inactive", "Сессия завершена")
    try:
        authorization = await get_authorization(session, redis, claims.sub)
    except ApiError as exc:
        if exc.code == "user_not_found":
            raise ApiError(
                401, "session_inactive", "Сессия завершена"
            ) from exc
        raise
    if authorization.auth_version != stored.auth_version:
        raise ApiError(401, "session_inactive", "Сессия завершена")
    return CurrentSession(
        user_id=claims.sub, sid=claims.sid,
        auth_version=stored.auth_version, expires_at=stored.expires_at,
    )


async def require_superuser(
    request: Request,
    current: CurrentSession = Depends(get_current_session),
    session: AsyncSession = Depends(get_session),
) -> CurrentSession:
    """Разрешить управление ролями только действующему суперпользователю."""
    authorization = await get_authorization(
        session, request.app.state.redis, current.user_id
    )
    if not authorization.is_superuser:
        raise ApiError(403, "permission_denied", "Недостаточно прав")
    return current


async def get_optional_session(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: AsyncSession = Depends(get_session),
) -> CurrentSession | None:
    """Разрешить отсутствие токена, но проверить любой переданный Bearer."""
    if request.headers.get("authorization") is None:
        return None
    return await get_current_session(request, credentials, session)


class AccessResponse(BaseModel):
    """Результат проверки известного права."""

    allowed: bool


access_router = APIRouter(prefix="/access", tags=["access"])


@access_router.get(
    "/check", response_model=AccessResponse,
    responses={code: {"model": ErrorResponse}
               for code in (401, 422, 500, 503)},
    openapi_extra={"security": [{}]},
)
async def check_access(
    permission: Permission, request: Request,
    current: CurrentSession | None = Depends(get_optional_session),
    session: AsyncSession = Depends(get_session),
) -> AccessResponse:
    """Проверить публичное право либо объединение ролей и суперпользователя."""
    if permission == "films:public:read":
        return AccessResponse(allowed=True)
    if current is None:
        return AccessResponse(allowed=False)
    authorization = await get_authorization(
        session, request.app.state.redis, current.user_id
    )
    return AccessResponse(allowed=(
        authorization.is_superuser or permission in authorization.permissions
    ))
