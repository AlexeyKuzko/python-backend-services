"""Вход, привязка и отзыв OAuth с настоящими Redis и PostgreSQL."""

import asyncio
import base64
import hashlib
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from auth_service.models import LoginHistory, SocialAccount, User


PASSWORD = "valid password 🐍"
CALLBACK = "/api/v1/auth/yandex/callback"
SOCIAL = "/api/v1/users/me/social-accounts/yandex"


@pytest_asyncio.fixture
async def yandex(app):
    """Подменить только внешний HTTP, сохранив код OAuth и реальные БД."""
    app.state.settings = app.state.settings.model_copy(
        update={
            "yandex_client_id": "test-client",
            "yandex_client_secret": SecretStr("test-secret"),
            "yandex_redirect_uri": "http://localhost:18001" + CALLBACK,
        }
    )
    profiles = {
        "code-one": {
            "id": "1001",
            "client_id": "test-client",
            "default_email": "social@example.com",
        },
        "code-two": {
            "id": "1002",
            "client_id": "test-client",
            "default_email": "other@example.com",
        },
        "code-link": {
            "id": "1001",
            "client_id": "test-client",
            "default_email": "social@example.com",
        },
    }
    used, requests = set(), []

    def provider(request):
        """Вернуть ответ провайдера; повторный код считается отозванным."""
        requests.append(request)
        if request.url == "https://oauth.yandex.ru/token":
            assert request.method == "POST"
            data = parse_qs(request.content.decode())
            code = data["code"][0]
            if code not in profiles or code in used:
                return httpx.Response(400, json={"error": "invalid_grant"})
            used.add(code)
            return httpx.Response(
                200,
                json={
                    "access_token": "provider-token-" + code,
                    "token_type": "bearer",
                    "expires_in": 3600,
                },
            )
        if str(request.url) == "https://login.yandex.ru/info?format=json":
            assert request.method == "GET"
            code = request.headers["Authorization"].removeprefix(
                "OAuth provider-token-",
            )
            return httpx.Response(200, json=profiles[code])
        raise AssertionError("Unexpected provider endpoint")

    await app.state.yandex_http.aclose()
    app.state.yandex_http = httpx.AsyncClient(
        transport=httpx.MockTransport(provider),
        trust_env=False,
    )
    return SimpleNamespace(profiles=profiles, requests=requests)


async def begin(client, headers=None):
    """Начать вход либо привязку через публичный HTTP-контракт."""
    if headers is None:
        response = await client.get("/api/v1/auth/yandex/authorize")
        assert response.status_code == 302
        url = response.headers["location"]
    else:
        response = await client.post(SOCIAL + "/authorize", headers=headers)
        assert response.status_code == 200
        url = response.json()["authorization_url"]
    query = parse_qs(urlsplit(url).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["login:info login:email"]
    return query["state"][0]


async def finish(client, state, code="code-one", **kwargs):
    """Завершить конкретную попытку, сохранив cookie браузера."""
    return await client.get(
        CALLBACK,
        params={"state": state, "code": code},
        **kwargs,
    )


async def local_account(client, email="local@example.com"):
    """Зарегистрировать локальную учётную запись и получить её сессию."""
    payload = {"email": email, "password": PASSWORD}
    registered = await client.post("/api/v1/auth/register", json=payload)
    assert registered.status_code == 201
    login = await client.post("/api/v1/auth/login", json=payload)
    assert login.status_code == 200
    return registered.json(), login.json()


@pytest.mark.asyncio
async def test_yandex_login_creates_own_session(client, app, yandex):
    """OAuth выдаёт токены Auth, сохраняет связь и историю успешного входа."""
    started = await client.get("/api/v1/auth/yandex/authorize")
    assert started.status_code == 302
    query = parse_qs(urlsplit(started.headers["location"]).query)
    state = query["state"][0]
    response = await finish(client, state)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Pragma"] == "no-cache"
    tokens = response.json()
    assert "provider-token" not in response.text
    exchange = yandex.requests[0]
    assert exchange.headers["Authorization"] == (
        "Basic dGVzdC1jbGllbnQ6dGVzdC1zZWNyZXQ="
    )
    data = parse_qs(exchange.content.decode())
    assert data["grant_type"] == ["authorization_code"]
    assert data["redirect_uri"] == [
        "http://localhost:18001/api/v1/auth/yandex/callback",
    ]
    challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(
                data["code_verifier"][0].encode(),
            ).digest()
        )
        .decode()
        .rstrip("=")
    )
    assert query["code_challenge"] == [challenge]
    profile = await client.get(
        "/api/v1/users/me",
        headers={
            "Authorization": "Bearer " + tokens["access_token"],
        },
    )
    assert profile.status_code == 200
    assert profile.json()["email"] == "social@example.com"
    async with app.state.session_factory() as session:
        user_id = UUID(profile.json()["id"])
        assert (await session.get(User, user_id)).password_hash is None
        assert (
            await session.get(SocialAccount, (user_id, "yandex"))
        ).provider_user_id == "1001"
        assert (
            await session.scalar(
                select(func.count()).select_from(
                    LoginHistory,
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_profile_for_another_oauth_client_is_rejected(
    client,
    app,
    yandex,
):
    """Профиль другого приложения Yandex не создаёт пользователя Auth."""
    yandex.profiles["code-one"]["client_id"] = "foreign-client"
    response = await finish(client, await begin(client))
    assert response.status_code == 503
    async with app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(User),
            )
            == 0
        )


@pytest.mark.parametrize("foreign_cookie", [False, True])
@pytest.mark.asyncio
async def test_foreign_or_missing_cookie_cannot_consume_state(
    client,
    app,
    yandex,
    foreign_cookie,
):
    """Чужой браузер не может израсходовать state владельца."""
    state = await begin(client)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Request-Id": "foreign-browser"},
    ) as stranger:
        if foreign_cookie:
            await begin(stranger)
            foreign = next(iter(stranger.cookies.jar)).value
            headers = {
                "Cookie": "; ".join(
                    f"{cookie.name}={foreign}" for cookie in client.cookies.jar
                )
            }
        else:
            headers = {}
        response = await finish(stranger, state, headers=headers)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "oauth_state_invalid"
    assert not yandex.requests
    assert (await finish(client, state)).status_code == 200


@pytest.mark.asyncio
async def test_invalid_callback_keeps_valid_attempt(client, yandex):
    """Ошибочный callback не стирает привязку другой действующей попытки."""
    state = await begin(client)
    assert (await finish(client, "invalid-state")).status_code == 400
    assert (await finish(client, state)).status_code == 200


@pytest.mark.asyncio
async def test_denied_flow_does_not_cancel_another_attempt(client, yandex):
    """Отказ провайдера завершает только свою попытку входа."""
    denied, valid = await begin(client), await begin(client)
    response = await client.get(
        CALLBACK,
        params={
            "state": denied,
            "error": "access_denied",
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "oauth_denied"
    assert (await finish(client, valid)).status_code == 200


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.asyncio
async def test_parallel_flows_finish_independently(client, yandex, reverse):
    """Два входа одного браузера завершаются в любом порядке."""
    attempts = [(await begin(client), "code-one"), (await begin(client), "code-two")]
    if reverse:
        attempts.reverse()
    for state, code in attempts:
        response = await finish(client, state, code)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_state_cannot_be_replayed_with_original_cookie(
    client,
    app,
    yandex,
):
    """Возврат исходной cookie не позволяет повторно использовать state."""
    state = await begin(client)
    cookies = "; ".join(
        f"{cookie.name}={cookie.value}" for cookie in client.cookies.jar
    )
    assert (await finish(client, state)).status_code == 200
    response = await finish(client, state, headers={"Cookie": cookies})
    assert response.status_code == 400
    async with app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(
                    LoginHistory,
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_concurrent_callbacks_consume_state_once(client, app, yandex):
    """Из двух callback с одним state только один создаёт сессию."""
    state = await begin(client)
    cookies = "; ".join(
        f"{cookie.name}={cookie.value}" for cookie in client.cookies.jar
    )
    responses = await asyncio.gather(
        *[finish(client, state, headers={"Cookie": cookies}) for _ in range(2)]
    )
    assert sorted(response.status_code for response in responses) == [200, 400]
    async with app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(
                    LoginHistory,
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_reused_provider_code_cannot_create_another_session(
    client,
    yandex,
):
    """Свежий state не делает уже использованный код провайдера пригодным."""
    assert (await finish(client, await begin(client))).status_code == 200
    response = await finish(client, await begin(client))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "oauth_code_invalid"


@pytest.mark.asyncio
async def test_matching_email_does_not_link_accounts(client, app, yandex):
    """Совпавший email не разрешает захват локального аккаунта."""
    await local_account(client, "social@example.com")
    response = await finish(client, await begin(client))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "social_identity_conflict"
    async with app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(
                    SocialAccount,
                )
            )
            == 0
        )


@pytest.mark.asyncio
async def test_link_unlink_revokes_access_even_after_late_cache_write(
    client,
    app,
    yandex,
):
    """Привязка сохраняет владельца; открепление отзывает прежние сессии."""
    user, tokens = await local_account(client)
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    response = await finish(client, await begin(client, headers))
    assert response.status_code == 200
    assert response.json() == {"provider": "yandex", "provider_user_id": "1001"}
    key = "authz:" + user["id"]
    stale = await app.state.redis.get(key)
    response = await client.request(
        "DELETE", SOCIAL, headers=headers, json={"current_password": PASSWORD}
    )
    assert response.status_code == 204
    await app.state.redis.set(key, stale, ex=30)
    assert (await client.get("/api/v1/users/me", headers=headers)).status_code == 401
    response = await client.post(
        "/api/v1/auth/refresh",
        json={
            "refresh_token": tokens["refresh_token"],
        },
    )
    assert response.status_code == 401
    response = await client.post(
        "/api/v1/auth/login",
        json={
            "email": user["email"],
            "password": PASSWORD,
        },
    )
    assert response.status_code == 200
    async with app.state.session_factory() as session:
        assert (
            await session.get(
                SocialAccount,
                (UUID(user["id"]), "yandex"),
            )
            is None
        )


@pytest.mark.asyncio
async def test_social_only_account_keeps_last_login_method(client, yandex):
    """Нельзя открепить единственный способ входа без локального пароля."""
    tokens = (await finish(client, await begin(client))).json()
    response = await client.request(
        "DELETE",
        SOCIAL,
        headers={
            "Authorization": "Bearer " + tokens["access_token"],
        },
        json={"current_password": PASSWORD},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "last_login_method"


@pytest.mark.asyncio
async def test_social_identity_cannot_be_linked_to_another_user(
    client,
    app,
    yandex,
):
    """Один ID Yandex не может принадлежать двум пользователям Auth."""
    assert (await finish(client, await begin(client))).status_code == 200
    user, tokens = await local_account(client)
    response = await finish(
        client,
        await begin(
            client,
            {
                "Authorization": "Bearer " + tokens["access_token"],
            },
        ),
        "code-link",
    )
    assert response.status_code == 409
    async with app.state.session_factory() as session:
        owner = await session.scalar(select(SocialAccount.user_id))
        assert str(owner) != user["id"]
        assert (
            await session.scalar(
                select(func.count()).select_from(
                    SocialAccount,
                )
            )
            == 1
        )


@pytest.mark.parametrize("revocation", ["logout", "password"])
@pytest.mark.asyncio
async def test_revoked_source_session_cannot_finish_link(
    client,
    app,
    yandex,
    revocation,
):
    """Callback привязки повторно проверяет сессию и версию пользователя."""
    user, tokens = await local_account(client)
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    state = await begin(client, headers)
    if revocation == "logout":
        response = await client.post("/api/v1/auth/logout", headers=headers)
        assert response.status_code == 204
    else:
        response = await client.patch(
            "/api/v1/users/me",
            headers=headers,
            json={"current_password": PASSWORD, "password": "another password 🐍"},
        )
        assert response.status_code == 200
    response = await finish(client, state)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "session_inactive"
    async with app.state.session_factory() as session:
        assert (
            await session.get(
                SocialAccount,
                (UUID(user["id"]), "yandex"),
            )
            is None
        )
