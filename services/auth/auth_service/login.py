"""Проверка учётных данных и фиксация успешного входа."""

from ipaddress import ip_address

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from auth_service.errors import ApiError, ErrorResponse
from auth_service.models import LoginHistory, User
from auth_service.permissions import get_authorization
from auth_service.rate_limit import limit_attempts
from auth_service.security import verify_password
from auth_service.sessions import TOKEN_HEADERS, TokenPair, create_session
from auth_service.storage import get_session
from auth_service.users import Registration


class Login(Registration):
    """Запрос входа допускает короткий неверный пароль для ответа 401."""

    password: str = Field(min_length=1, max_length=128)


async def login_user(
    session: AsyncSession,
    request: Request,
    data: Login,
) -> TokenPair:
    """Выдать токены после создания сессии и сохранения истории входа."""
    await limit_attempts(request, str(data.email), "login")
    async with session.begin():
        user = await session.scalar(select(User).where(User.email == data.email))
    password_hash = (
        user.password_hash
        if user and user.password_hash is not None
        else request.app.state.dummy_password_hash
    )
    valid = await run_in_threadpool(verify_password, password_hash, data.password)
    if user is None or user.password_hash is None or not valid:
        raise ApiError(401, "invalid_credentials", "Неверный email или пароль")
    user_id, original_hash, version = (
        user.id,
        user.password_hash,
        user.auth_version,
    )
    redis = request.app.state.redis
    await get_authorization(session, redis, user.id)
    address = None
    if request.client is not None:
        try:
            address = str(ip_address(request.client.host))
        except ValueError:
            pass
    tokens = await create_session(redis, user, request.app.state.settings)
    try:
        async with session.begin():
            current = await session.scalar(
                select(User)
                .where(User.id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                current is None
                or current.password_hash != original_hash
                or current.auth_version != version
                or current.email != data.email
            ):
                raise ApiError(
                    401,
                    "invalid_credentials",
                    "Неверный email или пароль",
                )
            session.add(
                LoginHistory(
                    user_id=user_id,
                    ip_address=address,
                    user_agent=request.headers.get("user-agent"),
                )
            )
    except BaseException:
        try:
            await session.rollback()
        finally:
            sid = tokens.refresh_token.split(".", 1)[0]
            try:
                await redis.delete(f"session:{sid}")
            except RedisError:
                # Не выданная клиенту сессия сохраняется только до TTL.
                pass
        raise
    return tokens


router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/login",
    response_model=TokenPair,
    responses={code: {"model": ErrorResponse} for code in (401, 422, 429, 500, 503)},
)
async def login(
    data: Login,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> TokenPair:
    """Войти в аккаунт с созданием отдельной сессии."""
    response.headers.update(TOKEN_HEADERS)
    return await login_user(session, request, data)
