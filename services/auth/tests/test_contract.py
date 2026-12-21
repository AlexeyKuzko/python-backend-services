"""Полный OpenAPI-контракт и ошибки защищённых операций."""

from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError


ROLE_ID = str(uuid4())
USER_ID = str(uuid4())
ROLE_OPERATIONS = [
    ("POST", "/api/v1/roles"),
    ("GET", "/api/v1/roles"),
    ("PATCH", f"/api/v1/roles/{ROLE_ID}"),
    ("DELETE", f"/api/v1/roles/{ROLE_ID}"),
    ("PUT", f"/api/v1/users/{USER_ID}/roles/{ROLE_ID}"),
    ("DELETE", f"/api/v1/users/{USER_ID}/roles/{ROLE_ID}"),
]


@pytest.mark.asyncio
async def test_full_openapi_contract(app):
    """Документировать все 18 операций, ошибки и Bearer-безопасность."""
    paths = app.openapi()["paths"]
    expected = {
        ("post", "/api/v1/auth/register"): {201, 409, 422, 429, 500, 503},
        ("post", "/api/v1/auth/login"): {200, 401, 422, 429, 500, 503},
        ("post", "/api/v1/auth/refresh"): {200, 401, 422, 500, 503},
        ("post", "/api/v1/auth/logout"): {204, 401, 422, 500, 503},
        ("patch", "/api/v1/users/me"): {200, 401, 409, 422, 500, 503},
        ("get", "/api/v1/users/me"): {200, 401, 422, 500, 503},
        ("get", "/api/v1/users/me/login-history"): {200, 401, 422, 500, 503},
        ("post", "/api/v1/roles"): {201, 401, 403, 409, 422, 500, 503},
        ("get", "/api/v1/roles"): {200, 401, 403, 422, 500, 503},
        ("patch", "/api/v1/roles/{role_id}"): {
            200,
            401,
            403,
            404,
            409,
            422,
            500,
            503,
        },
        ("delete", "/api/v1/roles/{role_id}"): {
            204,
            401,
            403,
            404,
            422,
            500,
            503,
        },
        ("put", "/api/v1/users/{user_id}/roles/{role_id}"): {
            204,
            401,
            403,
            404,
            422,
            500,
            503,
        },
        ("delete", "/api/v1/users/{user_id}/roles/{role_id}"): {
            204,
            401,
            403,
            404,
            422,
            500,
            503,
        },
        ("get", "/api/v1/access/check"): {200, 401, 422, 500, 503},
        ("get", "/api/v1/auth/yandex/authorize"): {302, 500, 503},
        ("get", "/api/v1/auth/yandex/callback"): {
            200,
            400,
            401,
            409,
            422,
            500,
            503,
        },
        ("post", "/api/v1/users/me/social-accounts/yandex/authorize"): {
            200,
            401,
            422,
            500,
            503,
        },
        ("delete", "/api/v1/users/me/social-accounts/yandex"): {
            204,
            401,
            404,
            409,
            422,
            500,
            503,
        },
    }
    assert {
        (method, path) for path, operations in paths.items() for method in operations
    } == set(expected)
    for (method, path), statuses in expected.items():
        statuses = statuses | {429}
        operation = paths[path][method]
        assert {int(code) for code in operation["responses"]} == statuses
        for code in statuses - {200, 201, 204, 302}:
            schema = operation["responses"][str(code)]["content"]["application/json"][
                "schema"
            ]
            assert schema["$ref"].endswith("/ErrorResponse")
        if 204 in statuses:
            assert "content" not in operation["responses"]["204"]
    assert {} in paths["/api/v1/access/check"]["get"]["security"]
    for method, path in ROLE_OPERATIONS:
        template = path.replace(ROLE_ID, "{role_id}").replace(USER_ID, "{user_id}")
        assert paths[template][method.lower()]["security"] == [{"HTTPBearer": []}]


@pytest.mark.parametrize("method,path", ROLE_OPERATIONS)
@pytest.mark.asyncio
async def test_role_operations_reject_missing_token(client, method, path):
    """Любая операция с ролями без токена возвращает общий 401."""
    response = await client.request(
        method, path, json={"name": "role", "permissions": []}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_required"


@pytest.mark.parametrize(
    "method,path", ROLE_OPERATIONS + [("GET", "/api/v1/access/check")]
)
@pytest.mark.parametrize(
    "failure,status,code",
    [
        (ConnectionError, 503, "dependency_unavailable"),
        (RuntimeError, 500, "internal_error"),
    ],
)
@pytest.mark.asyncio
async def test_new_endpoints_dependency_and_internal_errors(
    client,
    actors,
    monkeypatch,
    method,
    path,
    failure,
    status,
    code,
):
    """Общий формат 500/503 не раскрывает внутренний текст на новых ручках."""

    async def failed_read(redis, key):
        """Имитировать сбой при фактическом чтении текущей сессии."""
        raise failure("internal-secret")

    monkeypatch.setattr(Redis, "hgetall", failed_read)
    response = await client.request(
        method,
        path,
        headers={
            "Authorization": "Bearer " + actors["admin"]["access_token"],
        },
        json={"name": "role", "permissions": []},
        params={"permission": "films:recent:read"},
    )
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert "internal-secret" not in response.text


@pytest.mark.parametrize(
    "method,path",
    [
        ("DELETE", f"/api/v1/roles/{ROLE_ID}"),
        ("PUT", f"/api/v1/users/{USER_ID}/roles/{ROLE_ID}"),
        ("DELETE", f"/api/v1/users/{USER_ID}/roles/{ROLE_ID}"),
    ],
)
@pytest.mark.asyncio
async def test_no_field_operations_reject_extra_json(client, actors, method, path):
    """Операции без полей запроса не принимают произвольный JSON."""
    response = await client.request(
        method,
        path,
        json={"extra": True},
        headers={"Authorization": "Bearer " + actors["admin"]["access_token"]},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
