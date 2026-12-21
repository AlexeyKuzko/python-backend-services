"""Вход через Yandex, явная привязка и безопасное открепление аккаунта."""

import base64
import hashlib
import re
import secrets
import time
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Body, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    ValidationError,
    field_validator,
)
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from auth_service.authentication import (
    CurrentSession,
    StoredSession,
    get_current_session,
)
from auth_service.errors import ApiError, ErrorResponse
from auth_service.models import LoginHistory, SocialAccount, User
from auth_service.security import verify_password
from auth_service.sessions import (
    TOKEN_HEADERS,
    LogoutRequest,
    TokenPair,
    create_session,
)
from auth_service.storage import get_session


CALLBACK_PATH = "/api/v1/auth/yandex/callback"
FLOW_COOKIE = "auth_yandex_flow"
CONSUME_STATE = """
local value = redis.call('GET', KEYS[1])
if not value or cjson.decode(value).browser_hash ~= ARGV[1] then
    return nil
end
redis.call('DEL', KEYS[1])
return value
"""
PRIVATE_HEADERS = {**TOKEN_HEADERS, "Referrer-Policy": "no-referrer"}


class PendingFlow(BaseModel):
    """Одноразовое состояние сервера; идентичность не приходит от клиента."""

    browser_hash: str
    verifier: str
    action: Literal["login", "link"]
    user_id: UUID | None = None
    sid: UUID | None = None
    auth_version: int | None = None


class YandexProfile(BaseModel):
    """Только необходимые данные из ответа API Яндекс ID."""

    model_config = ConfigDict(strict=True)
    id: str = Field(pattern=r"^[0-9]{1,64}$")
    client_id: str
    default_email: EmailStr | None = Field(default=None, max_length=254)

    @field_validator("default_email", mode="before")
    @classmethod
    def normalize_email(cls, value):
        """Использовать ту же нормализацию, что у локальной регистрации."""
        return value.strip().lower() if isinstance(value, str) else value


class AuthorizationResponse(BaseModel):
    """Адрес для продолжения привязки в том же браузере."""

    authorization_url: str


class SocialAccountResponse(BaseModel):
    """Подтверждённая связь без токенов провайдера."""

    model_config = ConfigDict(from_attributes=True)
    provider: Literal["yandex"]
    provider_user_id: str


class UnlinkRequest(BaseModel):
    """Подтверждение открепления оставшимся локальным способом входа."""

    model_config = ConfigDict(extra="forbid", strict=True)
    current_password: str = Field(min_length=1, max_length=128)


def configured(request: Request):
    """Отказаться от OAuth без полного набора настроек приложения."""
    settings = request.app.state.settings
    if not all(
        (
            settings.yandex_client_id,
            settings.yandex_client_secret,
            settings.yandex_redirect_uri,
        )
    ):
        raise ApiError(503, "oauth_not_configured", "Yandex OAuth не настроен")
    return settings


async def begin_flow(
    request: Request,
    current: CurrentSession | None = None,
) -> Response:
    """Связать случайные state и PKCE с HttpOnly-cookie браузера на 5 минут."""
    settings = configured(request)
    state, browser, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    pending = PendingFlow(
        browser_hash=hashlib.sha256(browser.encode()).hexdigest(),
        verifier=verifier,
        action="link" if current else "login",
        user_id=current.user_id if current else None,
        sid=current.sid if current else None,
        auth_version=current.auth_version if current else None,
    )
    await request.app.state.redis.set(
        "oauth:yandex:state:" + hashlib.sha256(state.encode()).hexdigest(),
        pending.model_dump_json(),
        ex=300,
    )
    challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest(),
        )
        .decode()
        .rstrip("=")
    )
    url = "https://oauth.yandex.ru/authorize?" + urlencode(
        {
            "response_type": "code",
            "client_id": settings.yandex_client_id,
            "redirect_uri": settings.yandex_redirect_uri,
            "scope": "login:info login:email",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    response = (
        JSONResponse({"authorization_url": url})
        if current
        else RedirectResponse(url, status_code=302)
    )
    response.headers.update(PRIVATE_HEADERS)
    response.set_cookie(
        f"{FLOW_COOKIE}_{state}",
        browser,
        max_age=300,
        httponly=True,
        samesite="lax",
        secure=urlsplit(settings.yandex_redirect_uri).scheme == "https",
        path=CALLBACK_PATH,
    )
    return response


async def consume_flow(request: Request, state: str | None) -> PendingFlow:
    """Не расходовать чужой state; принять свой ровно один раз через Redis."""
    if (
        not isinstance(state, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", state)
        or len(request.query_params.getlist("state")) != 1
    ):
        raise ApiError(400, "oauth_state_invalid", "Неверное состояние OAuth")
    browser = request.cookies.get(f"{FLOW_COOKIE}_{state}", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", browser):
        raise ApiError(400, "oauth_state_invalid", "Неверное состояние OAuth")
    value = await request.app.state.redis.eval(
        CONSUME_STATE,
        1,
        "oauth:yandex:state:" + hashlib.sha256(state.encode()).hexdigest(),
        hashlib.sha256(browser.encode()).hexdigest(),
    )
    if value is None:
        raise ApiError(400, "oauth_state_invalid", "Состояние OAuth истекло")
    return PendingFlow.model_validate_json(value)


async def yandex_profile(
    request: Request,
    code: str,
    verifier: str,
) -> YandexProfile:
    """Обменять код с PKCE; передать токен только в заголовке API Яндекса."""
    settings = configured(request)
    try:
        response = await request.app.state.yandex_http.post(
            "https://oauth.yandex.ru/token",
            auth=httpx.BasicAuth(
                settings.yandex_client_id,
                settings.yandex_client_secret.get_secret_value(),
            ),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": settings.yandex_redirect_uri,
            },
        )
        data = response.json()
        if (
            response.status_code == 400
            and isinstance(data, dict)
            and data.get("error") == "invalid_grant"
        ):
            raise ApiError(401, "oauth_code_invalid", "Код OAuth недействителен")
        if (
            response.status_code != 200
            or not isinstance(data, dict)
            or not isinstance(data.get("access_token"), str)
            or not re.fullmatch(r"[A-Za-z0-9._~-]{1,4096}", data["access_token"])
            or data.get("token_type", "").lower() != "bearer"
        ):
            raise ValueError("Invalid token response")
        response = await request.app.state.yandex_http.get(
            "https://login.yandex.ru/info",
            params={"format": "json"},
            headers={"Authorization": "OAuth " + data["access_token"]},
        )
        if response.status_code != 200:
            raise ValueError("Invalid profile response")
        profile = YandexProfile.model_validate(response.json())
        if profile.client_id != settings.yandex_client_id:
            raise ValueError("Unexpected OAuth client")
        return profile
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        raise ApiError(
            503, "oauth_provider_unavailable", "Yandex OAuth недоступен"
        ) from None


async def resolve_user(
    session: AsyncSession,
    profile: YandexProfile,
) -> User:
    """Входить по ID провайдера; не связывать аккаунты по совпадению email."""
    try:
        async with session.begin():
            identity = await session.scalar(
                select(SocialAccount).where(
                    SocialAccount.provider == "yandex",
                    SocialAccount.provider_user_id == profile.id,
                )
            )
            if identity is not None:
                return await session.get(User, identity.user_id)
            if profile.default_email is None:
                raise ApiError(
                    400, "oauth_email_required", "Разрешите доступ к email в Yandex"
                )
            user = User(email=str(profile.default_email), password_hash=None)
            session.add(user)
            await session.flush()
            session.add(
                SocialAccount(
                    user_id=user.id, provider="yandex", provider_user_id=profile.id
                )
            )
        return user
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise ApiError(
            409,
            "social_identity_conflict",
            "Войдите в существующий аккаунт и привяжите Yandex",
        ) from None


async def social_login(
    request: Request,
    session: AsyncSession,
    profile: YandexProfile,
) -> TokenPair:
    """Выдать собственную сессию и проверить связь перед фиксацией входа."""
    user = await resolve_user(session, profile)
    user_id, version = user.id, user.auth_version
    redis = request.app.state.redis
    tokens = await create_session(
        redis,
        user,
        request.app.state.settings,
        oauth_authenticated_at=int(time.time()),
    )
    try:
        async with session.begin():
            current = await session.scalar(
                select(User)
                .where(User.id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True),
            )
            identity = await session.scalar(
                select(SocialAccount).where(
                    SocialAccount.provider == "yandex",
                    SocialAccount.provider_user_id == profile.id,
                )
            )
            if (
                current is None
                or current.auth_version != version
                or identity is None
                or identity.user_id != user_id
            ):
                raise ApiError(401, "session_inactive", "Сессия завершена")
            address = None
            if request.client is not None:
                try:
                    address = str(ip_address(request.client.host))
                except ValueError:
                    pass
            session.add(
                LoginHistory(
                    user_id=user_id,
                    ip_address=address,
                    user_agent=request.headers.get("user-agent"),
                )
            )
    except BaseException:
        await session.rollback()
        try:
            await redis.delete("session:" + tokens.refresh_token.split(".")[0])
        except RedisError:
            pass
        raise
    return tokens


async def link_account(
    request: Request,
    session: AsyncSession,
    flow: PendingFlow,
    profile: YandexProfile,
) -> SocialAccountResponse:
    """Повторно проверить исходную Auth-сессию перед добавлением связи."""
    try:
        async with session.begin():
            user = await session.scalar(
                select(User)
                .where(
                    User.id == flow.user_id,
                )
                .with_for_update()
            )
            if user is None or user.auth_version != flow.auth_version:
                raise ApiError(401, "session_inactive", "Сессия завершена")
            data = await request.app.state.redis.hgetall(f"session:{flow.sid}")
            try:
                stored = StoredSession.model_validate(data)
            except ValidationError:
                raise ApiError(401, "session_inactive", "Сессия завершена") from None
            if (
                stored.user_id != flow.user_id
                or stored.auth_version != flow.auth_version
                or stored.expires_at <= int(time.time())
            ):
                raise ApiError(401, "session_inactive", "Сессия завершена")
            own = await session.get(SocialAccount, (user.id, "yandex"))
            if own is not None and own.provider_user_id != profile.id:
                raise ApiError(409, "social_identity_conflict", "Yandex уже привязан")
            if own is None:
                own = SocialAccount(
                    user_id=user.id, provider="yandex", provider_user_id=profile.id
                )
                session.add(own)
                await session.flush()
            result = SocialAccountResponse.model_validate(own)
        return result
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise ApiError(
            409,
            "social_identity_conflict",
            "Этот Yandex уже привязан к другому аккаунту",
        ) from None


router = APIRouter(prefix="/auth/yandex", tags=["oauth"])
profile_router = APIRouter(prefix="/users/me/social-accounts", tags=["oauth"])


@router.get(
    "/authorize",
    status_code=302,
    response_class=RedirectResponse,
    responses={code: {"model": ErrorResponse} for code in (500, 503)},
)
async def authorize(request: Request) -> Response:
    """Начать вход через Yandex в браузере; callback вернёт токены Auth."""
    return await begin_flow(request)


@router.get(
    "/callback",
    response_model=TokenPair | SocialAccountResponse,
    responses={
        code: {"model": ErrorResponse} for code in (400, 401, 409, 422, 500, 503)
    },
)
async def callback(
    request: Request,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Принять код и вернуть свою сессию либо результат привязки."""
    settings = configured(request)
    flow = None
    try:
        flow = await consume_flow(request, state)
        if error is not None:
            raise ApiError(400, "oauth_denied", "Доступ через Yandex отменён")
        if (
            not code
            or len(code) > 2048
            or len(request.query_params.getlist("code")) != 1
        ):
            raise ApiError(400, "oauth_code_invalid", "Отсутствует код OAuth")
        profile = await yandex_profile(request, code, flow.verifier)
        result = (
            await social_login(request, session, profile)
            if flow.action == "login"
            else await link_account(request, session, flow, profile)
        )
        response = JSONResponse(result.model_dump(mode="json"))
    except ApiError as exc:
        response = await request.app.exception_handlers[ApiError](request, exc)
    response.headers.update(PRIVATE_HEADERS)
    if flow is not None:
        response.delete_cookie(
            f"{FLOW_COOKIE}_{state}",
            path=CALLBACK_PATH,
            httponly=True,
            samesite="lax",
            secure=urlsplit(settings.yandex_redirect_uri).scheme == "https",
        )
    return response


@profile_router.post(
    "/yandex/authorize",
    response_model=AuthorizationResponse,
    responses={code: {"model": ErrorResponse} for code in (401, 422, 500, 503)},
)
async def authorize_link(
    request: Request,
    current: CurrentSession = Depends(get_current_session),
    data: LogoutRequest | None = Body(default=None),
) -> Response:
    """Начать явную привязку из действующей Auth-сессии в том же браузере."""
    return await begin_flow(request, current)


@profile_router.delete(
    "/yandex",
    status_code=204,
    response_class=Response,
    responses={
        code: {"model": ErrorResponse} for code in (401, 404, 409, 422, 500, 503)
    },
)
async def unlink(
    data: UnlinkRequest,
    request: Request,
    current: CurrentSession = Depends(get_current_session),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Проверить пароль, убрать связь и отозвать прежние Auth-сессии."""
    original_hash = await session.scalar(
        select(User.password_hash).where(
            User.id == current.user_id,
        )
    )
    await session.rollback()
    if original_hash is None:
        raise ApiError(409, "last_login_method", "Сначала установите локальный пароль")
    if not await run_in_threadpool(
        verify_password,
        original_hash,
        data.current_password,
    ):
        raise ApiError(401, "invalid_credentials", "Неверный текущий пароль")
    async with session.begin():
        user = await session.scalar(
            select(User)
            .where(
                User.id == current.user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            user is None
            or user.auth_version != current.auth_version
            or user.password_hash != original_hash
        ):
            raise ApiError(401, "session_inactive", "Сессия завершена")
        identity = await session.get(SocialAccount, (user.id, "yandex"))
        if identity is None:
            raise ApiError(404, "social_account_not_found", "Yandex не привязан")
        await session.delete(identity)
        user.auth_version += 1
    await request.app.state.redis.delete(f"authz:{current.user_id}")
    return Response(status_code=204)
