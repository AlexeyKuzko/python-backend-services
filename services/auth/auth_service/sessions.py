"""Создание, ротация и закрытие сессий Redis."""

import hashlib
import hmac
import re
import secrets
import time
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from redis.exceptions import ConnectionError, TimeoutError, WatchError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth_service.authentication import (
    CurrentSession, StoredSession, get_current_session,
)
from auth_service.errors import ApiError, ErrorResponse
from auth_service.models import User
from auth_service.security import create_access_token
from auth_service.settings import Settings
from auth_service.storage import get_session


TOKEN_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class TokenPair(BaseModel):
    """Токены и срок действия access для ответа входа или обновления."""

    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


async def create_session(
    redis: Redis, user: User, settings: Settings,
    *, oauth_authenticated_at: int | None = None,
) -> TokenPair:
    """Атомарно сохранить данные сессии и срок её удаления."""
    sid = uuid4()
    expires_at = int(time.time()) + 604800
    refresh = f"{sid}.{secrets.token_urlsafe(32)}"
    access, expires_in = create_access_token(
        user.id, sid, expires_at, settings
    )
    async with redis.pipeline(transaction=True) as pipeline:
        mapping = {
            "user_id": str(user.id), "auth_version": user.auth_version,
            "refresh_hash": hashlib.sha256(refresh.encode()).hexdigest(),
            "expires_at": expires_at,
        }
        if oauth_authenticated_at is not None:
            mapping["oauth_authenticated_at"] = oauth_authenticated_at
        pipeline.hset(f"session:{sid}", mapping=mapping)
        pipeline.expireat(f"session:{sid}", expires_at)
        await pipeline.execute()
    return TokenPair(
        access_token=access, refresh_token=refresh, expires_in=expires_in
    )


class RefreshRequest(BaseModel):
    """Строгий JSON-запрос обновления токенов."""

    model_config = ConfigDict(strict=True, extra="forbid")
    refresh_token: str = Field(min_length=1)


class LogoutRequest(BaseModel):
    """Logout не принимает дополнительных JSON-полей."""

    model_config = ConfigDict(strict=True, extra="forbid")


async def rotate_refresh(
    redis: Redis, session: AsyncSession, refresh: str, settings: Settings,
) -> TokenPair:
    """Однократно заменить refresh, проверив текущую версию PostgreSQL."""
    try:
        raw_sid, secret = refresh.split(".")
        sid = UUID(raw_sid)
        if (
            str(sid) != raw_sid
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret)
        ):
            raise ValueError("Некорректный формат refresh")
    except ValueError as exc:
        raise ApiError(
            401, "refresh_invalid", "Неверный refresh-токен"
        ) from exc
    key = f"session:{sid}"
    try:
        async with redis.pipeline(transaction=True) as pipeline:
            await pipeline.watch(key)
            data = await pipeline.hgetall(key)
            if not data:
                raise ApiError(
                    401, "refresh_invalid", "Неверный refresh-токен"
                )
            stored = StoredSession.model_validate(data)
            digest = hashlib.sha256(refresh.encode()).hexdigest()
            if (
                stored.expires_at <= int(time.time())
                or not hmac.compare_digest(stored.refresh_hash, digest)
            ):
                raise ApiError(
                    401, "refresh_invalid", "Неверный refresh-токен"
                )
            version = await session.scalar(
                select(User.auth_version).where(User.id == stored.user_id)
            )
            if version is None or version != stored.auth_version:
                raise ApiError(
                    401, "refresh_invalid", "Неверный refresh-токен"
                )
            refresh = f"{sid}.{secrets.token_urlsafe(32)}"
            try:
                access, expires_in = create_access_token(
                    stored.user_id, sid, stored.expires_at, settings
                )
            except ApiError as exc:
                raise ApiError(
                    401, "refresh_invalid", "Неверный refresh-токен"
                ) from exc
            pipeline.multi()
            pipeline.hset(key, "refresh_hash", hashlib.sha256(
                refresh.encode()
            ).hexdigest())
            await pipeline.execute()
    except WatchError as exc:
        # redis-py оборачивает также сбой соединения во время WATCH.
        cause = exc.__cause__ or exc.__context__
        if isinstance(cause, (ConnectionError, TimeoutError)):
            raise cause
        raise ApiError(
            401, "refresh_invalid", "Неверный refresh-токен"
        ) from exc
    return TokenPair(
        access_token=access, refresh_token=refresh, expires_in=expires_in
    )


router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/refresh", response_model=TokenPair,
    responses={code: {"model": ErrorResponse}
               for code in (401, 422, 500, 503)},
)
async def refresh_tokens(
    data: RefreshRequest, request: Request, response: Response,
    session: AsyncSession = Depends(get_session),
) -> TokenPair:
    """Обновить пару токенов без изменения срока и истории сессии."""
    response.headers.update(TOKEN_HEADERS)
    return await rotate_refresh(
        request.app.state.redis, session, data.refresh_token,
        request.app.state.settings,
    )


@router.post(
    "/logout", status_code=204, response_class=Response,
    responses={code: {"model": ErrorResponse}
               for code in (401, 422, 500, 503)},
)
async def logout(
    request: Request,
    current: CurrentSession = Depends(get_current_session),
    data: LogoutRequest | None = Body(default=None),
) -> Response:
    """Удалить только действующую сессию, указанную в access-токене."""
    deleted = await request.app.state.redis.delete(f"session:{current.sid}")
    if not deleted:
        raise ApiError(401, "session_inactive", "Сессия завершена")
    return Response(status_code=204)
