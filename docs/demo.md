# Demo and tracing

[README](../README.md) · [Русская версия](demo.ru.md)

## Explore the catalogue

Run `make demo` from the repository root. It generates `.env`, applies migrations and waits for both films to appear in Elasticsearch. Keep `.env` with the Docker volumes. Replacing it does not reset database passwords.

| Try it locally | What to look for |
| --- | --- |
| [Content API](http://localhost:18000/api/openapi) | [Search for Demo](http://localhost:18000/api/v1/films/search?query=Demo) as a guest. Only *Night Train* is visible. |
| [Auth API](http://localhost:18001/docs) | Log in with `POST /api/v1/auth/login` as `viewer@example.com` or `admin@example.com`. Use `DEMO_VIEWER_PASSWORD` or `DEMO_ADMIN_PASSWORD` from `.env`. |
| [Django Admin](http://localhost:18080/admin/) | Sign in as `admin@example.com`. Both *Night Train* and *First Light* are in the catalogue. |

## Grant and revoke access

Films released less than three calendar years ago require `films:recent:read`. [`make check`](../tests/demo.py) sends requests through Nginx using one viewer token.

| Viewer | Premiere detail | List and search |
| --- | --- | --- |
| Guest | `401` | Night Train |
| Signed in | `403` | Night Train |
| Granted `Premieres` | `200` | Both films |
| Role revoked | `403` | Night Train |

The check verifies that the film stays in Redis after revocation and remains available to the admin. It removes the grant in a `finally` block and stops before changing a viewer who already has access.

```mermaid
sequenceDiagram
    actor Admin
    actor Viewer
    participant Auth
    participant Content
    participant Redis
    Viewer->>Content: GET premiere
    Content->>Auth: Check viewer session and permissions
    Auth-->>Content: Public films only
    Content-->>Viewer: 403
    Admin->>Auth: PUT viewer role
    Auth-->>Admin: 204
    Viewer->>Content: GET premiere with the same token
    Content->>Auth: Check permissions again
    Auth-->>Content: Premiere access
    Content->>Redis: Read or populate the film cache
    Content-->>Viewer: 200
    Admin->>Auth: DELETE viewer role
    Auth-->>Admin: 204
    Viewer->>Content: GET premiere with the same token
    Content->>Auth: Check permissions again
    Auth-->>Content: Public films only
    Content-->>Viewer: 403
    Note over Content,Redis: Cached film still exists
```

## Trace a role change

With the demo running, start Jaeger and repeat the check.

```sh
docker compose -f compose.yaml -f compose.override.yaml -f compose.tracing.yaml up -d --wait
make check
```

Open [Jaeger](http://localhost:16686), choose service `auth` and select `DELETE /api/v1/users/{user_id}/roles/{role_id}`. Match `http.request_id` to the gateway log.

![Jaeger trace of Auth returning HTTP 204 for the role revocation](jaeger.png)

Stop the demo and Jaeger with `docker compose -f compose.yaml -f compose.override.yaml -f compose.tracing.yaml down`.

## Optional Yandex OAuth

Set `YANDEX_CLIENT_ID`, `YANDEX_CLIENT_SECRET` and `YANDEX_REDIRECT_URI` in `.env`. Register `http://localhost:18001/api/v1/auth/yandex/callback` as the callback and rerun `make demo`.

## Local limits

- The gateway binds to loopback. Django runs its development server.
- Full-access results stay cached for up to five minutes. Recreating Redis ends active sessions.
- [ETL](../services/etl/elastic.py) backfills a missing index or a mapping without `creation_date`. Hard deletes do not propagate. If date verification fails, restricted reads return `503`.
