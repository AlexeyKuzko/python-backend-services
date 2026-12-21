"""Проверка публичных прав, RBAC и приоритета проверки токена."""

import asyncio

import pytest
from redis.asyncio import Redis

from test_roles import actors, role


@pytest.mark.parametrize("permission,allowed", [
    ("films:public:read", True), ("films:recent:read", False),
])
@pytest.mark.asyncio
async def test_anonymous_access(client, permission, allowed):
    """Анонимному доступны публичные фильмы, но не недавние."""
    response = await client.get("/api/v1/access/check",
                                params={"permission": permission})
    assert response.status_code == 200
    assert response.json() == {"allowed": allowed}


@pytest.mark.parametrize("actor,permission,allowed", [
    ("member", "films:public:read", True),
    ("member", "films:recent:read", False),
    ("admin", "films:recent:read", True),
    ("admin", "films:public:read", True),
])
@pytest.mark.asyncio
async def test_authenticated_access(
        client, actors, actor, permission, allowed):
    """Суперпользователь имеет все права без ролей; обычный — публичные."""
    response = await client.get("/api/v1/access/check", params={
        "permission": permission,
    }, headers={"Authorization": "Bearer " + actors[actor]["access_token"]})
    assert response.status_code == 200
    assert response.json() == {"allowed": allowed}


@pytest.mark.asyncio
async def test_role_changes_update_access_without_new_login(
    client, actors, role,
):
    """Назначение, изменение и удаление роли меняют права активной сессии."""
    admin = {"Authorization": "Bearer " + actors["admin"]["access_token"]}
    member = {"Authorization": "Bearer " + actors["member"]["access_token"]}
    path = f"/api/v1/users/{actors['member']['id']}/roles/{role['id']}"

    async def check(expected):
        """Проверить внешний ответ сервиса с тем же access-токеном."""
        response = await client.get("/api/v1/access/check", headers=member,
                                    params={"permission": "films:recent:read"})
        assert response.status_code == 200
        assert response.json() == {"allowed": expected}

    await check(False)
    response = await client.put(path, headers=admin)
    assert response.status_code == 204
    await check(True)
    response = await client.patch(f"/api/v1/roles/{role['id']}", headers=admin,
                                  json={"permissions": []})
    assert response.status_code == 200
    await check(False)
    response = await client.patch(f"/api/v1/roles/{role['id']}", headers=admin,
                                  json={"permissions": ["films:recent:read"]})
    assert response.status_code == 200
    await check(True)
    response = await client.delete(path, headers=admin)
    assert response.status_code == 204
    await check(False)
    response = await client.put(path, headers=admin)
    assert response.status_code == 204
    response = await client.delete(
        f"/api/v1/roles/{role['id']}", headers=admin
    )
    assert response.status_code == 204
    await check(False)


@pytest.mark.parametrize("params", [{}, {"permission": "unknown"},
                                    {"permission": ""}])
@pytest.mark.asyncio
async def test_unknown_permission(client, params):
    """Отсутствующее или неизвестное право даёт 422, а не false."""
    response = await client.get("/api/v1/access/check", params=params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize("header", ["Bearer broken", "Basic user", ""])
@pytest.mark.asyncio
async def test_supplied_invalid_token_is_not_anonymous(client, header):
    """Неверный переданный токен даёт 401 даже для публичного права."""
    response = await client.get("/api/v1/access/check",
                                params={"permission": "films:public:read"},
                                headers={"Authorization": header})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_invalid"


@pytest.mark.asyncio
async def test_access_cache_read_does_not_extend_ttl(client, app, actors):
    """Проверка прав использует кэш без продления его срока."""
    key = f"authz:{actors['member']['id']}"
    before = await app.state.redis.pttl(key)
    response = await client.get("/api/v1/access/check",
                                params={"permission": "films:recent:read"},
                                headers={"Authorization": "Bearer "
                                         + actors["member"]["access_token"]})
    assert response.status_code == 200
    assert 0 < await app.state.redis.pttl(key) <= before


@pytest.mark.asyncio
async def test_logged_out_access_is_rejected(client, actors):
    """Закрытая сессия не может проверить права даже с верной подписью."""
    headers = {"Authorization": "Bearer " + actors["member"]["access_token"]}
    logout = await client.post("/api/v1/auth/logout", headers=headers)
    assert logout.status_code == 204
    response = await client.get("/api/v1/access/check", headers=headers,
                                params={"permission": "films:public:read"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "session_inactive"


@pytest.mark.parametrize("revocation", ["password", "assignment"])
@pytest.mark.asyncio
async def test_late_cache_write_cannot_restore_revoked_access(
    client, app, actors, role, monkeypatch, revocation,
):
    """Поздний SET после отзыва не возвращает старый токен или назначение."""
    member_id = actors["member"]["id"]
    admin = {"Authorization": "Bearer " + actors["admin"]["access_token"]}
    member = {"Authorization": "Bearer " + actors["member"]["access_token"]}
    assignment = f"/api/v1/users/{member_id}/roles/{role['id']}"
    if revocation == "assignment":
        assert (await client.put(assignment, headers=admin)).status_code == 204
    key = f"authz:{member_id}"
    await app.state.redis.delete(key)
    started, release = asyncio.Event(), asyncio.Event()
    original = Redis.set
    paused = False

    async def delayed_set(redis, name, *args, **kwargs):
        """Остановить одну запись уже прочитанных из PostgreSQL прав."""
        nonlocal paused
        if name == key and not paused:
            paused = True
            started.set()
            await asyncio.wait_for(release.wait(), timeout=10)
        return await original(redis, name, *args, **kwargs)

    monkeypatch.setattr(Redis, "set", delayed_set)
    pending = asyncio.create_task(client.get(
        "/api/v1/access/check", headers=member,
        params={"permission": "films:recent:read"},
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        if revocation == "password":
            response = await client.patch(
                "/api/v1/users/me", headers=member,
                json={"current_password": "valid password 🐍",
                      "password": "another password 🐍"},
            )
            assert response.status_code == 200
        else:
            response = await client.delete(assignment, headers=admin)
            assert response.status_code == 204
    finally:
        release.set()
        await pending
    response = await client.get(
        "/api/v1/access/check", headers=member,
        params={"permission": "films:recent:read"},
    )
    if revocation == "password":
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "session_inactive"
    else:
        assert response.status_code == 200
        assert response.json() == {"allowed": False}
