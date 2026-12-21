"""CRUD ролей, права администратора и атомарность назначений."""

import asyncio
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from auth_service.models import Role, User, UserRole


@pytest_asyncio.fixture
async def actors(client, app):
    """Создать администратора и обычного пользователя с сессиями."""
    result = {}
    for name in ("admin", "member"):
        payload = {"email": f"{name}@example.com",
                   "password": "valid password 🐍"}
        registered = await client.post("/api/v1/auth/register", json=payload)
        assert registered.status_code == 201
        user = registered.json()
        if name == "admin":
            async with app.state.session_factory() as session:
                stored = await session.get(User, UUID(user["id"]))
                stored.is_superuser = True
                await session.commit()
        logged_in = await client.post("/api/v1/auth/login", json=payload)
        assert logged_in.status_code == 200
        result[name] = {**user, **logged_in.json()}
    return result


@pytest_asyncio.fixture
async def role(client, actors):
    """Создать роль доступа к недавним фильмам через настоящий API."""
    response = await client.post("/api/v1/roles", json={
        "name": "subscribers", "description": "Подписчики",
        "permissions": ["films:recent:read"],
    }, headers={"Authorization": "Bearer " + actors["admin"]["access_token"]})
    assert response.status_code == 201
    return response.json()


@pytest.mark.asyncio
async def test_role_crud_and_cache_invalidation(client, app, actors, role):
    """Назначения сбрасывают кэш; изменение и удаление роли меняют права."""
    headers = {"Authorization": "Bearer " + actors["admin"]["access_token"]}
    member = actors["member"]["id"]
    member_headers = {
        "Authorization": "Bearer " + actors["member"]["access_token"],
    }
    path = f"/api/v1/users/{member}/roles/{role['id']}"
    assert set(role) == {"id", "name", "description", "permissions"}
    for _ in range(2):
        assigned = await client.put(path, headers=headers)
        assert assigned.status_code == 204 and assigned.content == b""
    assert not await app.state.redis.exists(f"authz:{member}")
    async with app.state.session_factory() as session:
        assert await session.scalar(
            select(func.count()).select_from(UserRole)
        ) == 1
    response = await client.get("/api/v1/access/check", headers=member_headers,
                                params={"permission": "films:recent:read"})
    assert response.json() == {"allowed": True}
    patched = await client.patch(
        f"/api/v1/roles/{role['id']}", headers=headers,
        json={"permissions": [], "description": None},
    )
    assert patched.status_code == 200
    assert patched.json()["permissions"] == []
    assert patched.json()["description"] is None
    response = await client.get("/api/v1/access/check", headers=member_headers,
                                params={"permission": "films:recent:read"})
    assert response.json() == {"allowed": False}
    listing = await client.get("/api/v1/roles", headers=headers)
    assert listing.status_code == 200
    assert listing.json() == {
        "items": [patched.json()], "limit": 20, "offset": 0}
    for _ in range(2):
        revoked = await client.delete(path, headers=headers)
        assert revoked.status_code == 204
    assigned = await client.put(path, headers=headers)
    assert assigned.status_code == 204
    response = await client.get("/api/v1/access/check", headers=member_headers,
                                params={"permission": "films:recent:read"})
    assert response.json() == {"allowed": False}
    deleted = await client.delete(
        f"/api/v1/roles/{role['id']}", headers=headers
    )
    assert deleted.status_code == 204 and deleted.content == b""
    response = await client.get("/api/v1/access/check", headers=member_headers,
                                params={"permission": "films:recent:read"})
    assert response.json() == {"allowed": False}
    async with app.state.session_factory() as session:
        assert await session.scalar(
            select(func.count()).select_from(UserRole)
        ) == 0
        assert await session.get(Role, UUID(role["id"])) is None


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/v1/roles"), ("GET", "/api/v1/roles"),
    ("PATCH", f"/api/v1/roles/{uuid4()}"),
    ("DELETE", f"/api/v1/roles/{uuid4()}"),
    ("PUT", f"/api/v1/users/{uuid4()}/roles/{uuid4()}"),
    ("DELETE", f"/api/v1/users/{uuid4()}/roles/{uuid4()}"),
])
@pytest.mark.asyncio
async def test_role_operations_require_superuser(client, actors, method, path):
    """Обычный пользователь получает 403 до поиска целевых объектов."""
    response = await client.request(method, path, headers={
        "Authorization": "Bearer " + actors["member"]["access_token"],
    }, json={"name": "role", "permissions": []})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"


@pytest.mark.parametrize("changes", [
    {"name": ""}, {"name": " "}, {"name": "x" * 65},
    {"permissions": ["unknown:right"]}, {"permissions": "films:recent:read"},
    {"description": "x" * 256}, {"is_superuser": True},
])
@pytest.mark.asyncio
async def test_invalid_role_fields(client, actors, changes):
    """Отклонить неверные поля, неизвестные права и лишний JSON."""
    data = {"name": "subscribers", "permissions": []}
    data.update(changes)
    response = await client.post("/api/v1/roles", json=data, headers={
        "Authorization": "Bearer " + actors["admin"]["access_token"],
    })
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize("patch", [{}, {"name": None}, {"permissions": None}])
@pytest.mark.asyncio
async def test_invalid_role_patch(client, actors, role, patch):
    """Пустой PATCH и null обязательных полей роли дают 422."""
    response = await client.patch(f"/api/v1/roles/{role['id']}", json=patch,
                                  headers={"Authorization": "Bearer "
                                           + actors["admin"]["access_token"]})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_duplicate_role_create_and_update(client, actors, role):
    """Уникальность имени действует при конкурентном создании и PATCH."""
    headers = {"Authorization": "Bearer " + actors["admin"]["access_token"]}
    responses = await asyncio.gather(*[
        client.post("/api/v1/roles", json={"name": "other", "permissions": []},
                    headers=headers) for _ in range(2)
    ])
    assert sorted(response.status_code for response in responses) == [201, 409]
    duplicate = await client.patch(
        f"/api/v1/roles/{role['id']}", headers=headers,
        json={"name": "other", "permissions": []},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "role_already_exists"
    listing = await client.get("/api/v1/roles", headers=headers,
                               params={"limit": 1, "offset": 1})
    assert listing.status_code == 200
    assert listing.json()["items"] == [role]


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize("missing", ["user", "role"])
@pytest.mark.asyncio
async def test_assignment_missing_target(
        client, actors, role, method, missing):
    """Назначение и отзыв требуют существующих пользователя и роли."""
    user_id = uuid4() if missing == "user" else actors["member"]["id"]
    role_id = uuid4() if missing == "role" else role["id"]
    response = await client.request(
        method, f"/api/v1/users/{user_id}/roles/{role_id}",
        headers={"Authorization": "Bearer " + actors["admin"]["access_token"]},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == f"{missing}_not_found"


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.asyncio
async def test_role_missing(client, actors, method):
    """Изменение и удаление отсутствующей роли возвращают 404."""
    kwargs = {"json": {"name": "new"}} if method == "PATCH" else {}
    response = await client.request(
        method, f"/api/v1/roles/{uuid4()}",
        headers={"Authorization": "Bearer " + actors["admin"]["access_token"]},
        **kwargs,
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "role_not_found"


@pytest.mark.parametrize("params", [
    {"limit": 0}, {"limit": 101}, {"limit": "bad"}, {"offset": -1},
    {"offset": 9223372036854775808}, {"offset": 10**100},
])
@pytest.mark.asyncio
async def test_role_pagination_validation(client, actors, params):
    """Список ролей отклоняет неверные границы и типы query."""
    response = await client.get("/api/v1/roles", params=params, headers={
        "Authorization": "Bearer " + actors["admin"]["access_token"],
    })
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_role_pagination_accepts_maximum_offset(client, actors, role):
    """Максимальный bigint допустим и возвращает пустую страницу."""
    response = await client.get("/api/v1/roles", params={
        "offset": 9223372036854775807,
    }, headers={"Authorization": "Bearer " + actors["admin"]["access_token"]})
    assert response.status_code == 200
    assert response.json() == {
        "items": [], "limit": 20, "offset": 9223372036854775807,
    }


@pytest.mark.asyncio
async def test_role_permissions_are_normalized(client, actors):
    """Убрать повторы прав и крайние пробелы имени, сохранив регистр."""
    response = await client.post("/api/v1/roles", json={
        "name": "  Subscribers  ",
        "permissions": ["films:recent:read", "films:public:read",
                        "films:recent:read"],
    }, headers={"Authorization": "Bearer " + actors["admin"]["access_token"]})
    assert response.status_code == 201
    assert response.json()["name"] == "Subscribers"
    assert response.json()["permissions"] == [
        "films:public:read", "films:recent:read",
    ]


@pytest.mark.asyncio
async def test_concurrent_assignment_is_idempotent(client, app, actors, role):
    """Параллельные PUT возвращают 204 и оставляют одно назначение."""
    path = f"/api/v1/users/{actors['member']['id']}/roles/{role['id']}"
    responses = await asyncio.gather(*[
        client.put(path, headers={
            "Authorization": "Bearer " + actors["admin"]["access_token"],
        }) for _ in range(2)
    ])
    assert [response.status_code for response in responses] == [204, 204]
    async with app.state.session_factory() as session:
        assert await session.scalar(
            select(func.count()).select_from(UserRole)
        ) == 1


@pytest.mark.parametrize("method,status", [("PATCH", 200), ("DELETE", 204)])
@pytest.mark.asyncio
async def test_role_cache_failure_after_commit(
    client, app, actors, role, monkeypatch, method, status,
):
    """Смена и удаление роли не зависят от массового удаления Redis-ключей."""
    from redis.asyncio import Redis
    from redis.exceptions import ConnectionError

    member = actors["member"]["id"]
    admin = {"Authorization": "Bearer " + actors["admin"]["access_token"]}
    response = await client.put(
        f"/api/v1/users/{member}/roles/{role['id']}", headers=admin
    )
    assert response.status_code == 204
    response = await client.get("/api/v1/access/check", params={
        "permission": "films:recent:read",
    }, headers={"Authorization": "Bearer " + actors["member"]["access_token"]})
    assert response.json() == {"allowed": True}
    original = Redis.delete

    async def failed_delete(redis, *keys):
        """Имитировать отказ только при инвалидировании целевого кэша."""
        if f"authz:{member}" in keys:
            raise ConnectionError("temporary cache failure")
        return await original(redis, *keys)

    monkeypatch.setattr(Redis, "delete", failed_delete)
    response = await client.request(
        method, f"/api/v1/roles/{role['id']}", headers=admin,
        **({"json": {"permissions": []}} if method == "PATCH" else {}),
    )
    assert response.status_code == status
    response = await client.get("/api/v1/access/check", params={
        "permission": "films:recent:read",
    }, headers={"Authorization": "Bearer " + actors["member"]["access_token"]})
    assert response.status_code == 200
    assert response.json() == {"allowed": False}


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.asyncio
async def test_stale_role_cache_cannot_restore_revoked_rights(
    client, app, actors, role, method,
):
    """Поздняя запись прежнего кэша не возвращает отозванные права роли."""
    member_id = actors["member"]["id"]
    admin = {"Authorization": "Bearer " + actors["admin"]["access_token"]}
    member = {"Authorization": "Bearer " + actors["member"]["access_token"]}
    response = await client.put(
        f"/api/v1/users/{member_id}/roles/{role['id']}", headers=admin,
    )
    assert response.status_code == 204
    response = await client.get("/api/v1/access/check", headers=member,
                                params={"permission": "films:recent:read"})
    assert response.json() == {"allowed": True}
    key = f"authz:{member_id}"
    stale_cache = await app.state.redis.get(key)
    response = await client.request(
        method, f"/api/v1/roles/{role['id']}", headers=admin,
        **({"json": {"permissions": []}} if method == "PATCH" else {}),
    )
    assert response.status_code in (200, 204)
    await app.state.redis.set(key, stale_cache, ex=30)
    response = await client.get("/api/v1/access/check", headers=member,
                                params={"permission": "films:recent:read"})
    assert response.status_code == 200
    assert response.json() == {"allowed": False}
