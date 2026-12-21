"""Check the real gateway and revoke access while the same token is in use."""

import os
from uuid import UUID

import httpx
from redis import Redis

AUTH = "http://gateway:8001/api/v1"
FILMS = "http://gateway:8000/api/v1/films"
OLD = str(UUID(int=1))
RECENT = str(UUID(int=2))


def request(client, method, url, status=200, token=None, **kwargs):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    response = client.request(method, url, headers=headers, **kwargs)
    if response.status_code != status or not response.headers.get("X-Request-Id"):
        raise AssertionError(
            f"{method} {url}: expected {status} with X-Request-Id, "
            f"got {response.status_code} (id={response.headers.get('X-Request-Id')})"
        )
    if response.status_code == 200:
        return response.json()


def login(client, name):
    return request(
        client,
        "POST",
        f"{AUTH}/auth/login",
        json={
            "email": f"{name}@example.com",
            "password": os.environ[f"DEMO_{name.upper()}_PASSWORD"],
        },
    )["access_token"]


def catalogue(client, token, expected):
    for path in ("", "/search?query=Demo"):
        items = request(client, "GET", FILMS + path, token=token)
        actual = {item["uuid"] for item in items}
        assert actual & {OLD, RECENT} == expected, (path, actual, expected)


def check(client):
    request(client, "GET", "http://gateway:8080/_internal/film-dates", 404)
    assert request(client, "GET", f"{FILMS}/{OLD}")["uuid"] == OLD
    request(client, "GET", f"{FILMS}/{RECENT}", 401)
    catalogue(client, None, {OLD})
    print("Guest: public film available, premiere hidden (401)")

    admin = login(client, "admin")
    viewer = login(client, "viewer")
    user = request(client, "GET", f"{AUTH}/users/me", token=viewer)
    roles = request(client, "GET", f"{AUTH}/roles", token=admin)["items"]
    role = next(r for r in roles if r["name"] == "Premieres")
    grant = f"{AUTH}/users/{user['id']}/roles/{role['id']}"
    if "films:recent:read" in user["permissions"]:
        raise RuntimeError(
            "Remove the viewer's existing premiere access before this check"
        )

    request(client, "GET", f"{FILMS}/{RECENT}", 403, viewer)
    catalogue(client, viewer, {OLD})
    print("Viewer: premiere denied (403)")
    request(client, "PUT", grant, 204, admin)
    try:
        for _ in range(2):
            film = request(client, "GET", f"{FILMS}/{RECENT}", token=viewer)
            assert film["uuid"] == RECENT
        catalogue(client, viewer, {OLD, RECENT})
        key = f"films:detail:{RECENT}"
        with Redis(host="redis", db=1, socket_timeout=2) as cache:
            assert 0 < cache.ttl(key) <= 300, "Premiere was not cached"
        request(client, "GET", f"{FILMS}/{RECENT}", 401)
        catalogue(client, None, {OLD})
        print("Role granted: premiere available (200), cache warmed")
    finally:
        request(client, "DELETE", grant, 204, admin)
    request(client, "GET", f"{FILMS}/{RECENT}", 403, viewer)
    catalogue(client, viewer, {OLD})
    with Redis(host="redis", db=1, socket_timeout=2) as cache:
        assert cache.exists(key), "Expected the cached premiere to outlive the grant"
    assert request(client, "GET", f"{FILMS}/{RECENT}", token=admin)["uuid"] == RECENT
    catalogue(client, admin, {OLD, RECENT})
    print("Role revoked: same token denied (403), list and search filtered")


if __name__ == "__main__":
    with httpx.Client(timeout=10, trust_env=False) as client:
        check(client)
