# python-backend-services

[![Tests](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml)
![Python 3.11 and 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
[![Coverage](https://img.shields.io/badge/coverage-Auth%2083%25%20%C2%B7%20Content%2098%25-237A49)](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml)

[Русская версия](README.ru.md) · [Search benchmarks](docs/performance.md) · [Integration tests](tests/)

A Python backend for a movie catalogue. Editors publish films in Django. Viewers search the catalogue through FastAPI. A separate Auth service controls access to premieres.

**What happens when a viewer loses access to a cached film?** The next request with the same token returns `403`. The film disappears from lists and search results while its Redis entry is still alive. Run [the scenario](tests/demo.py) locally with two commands.

## Quick start

Use Docker Compose v2.24+ with Linux containers, Make and OpenSSL. Run both commands from the repository root.

```sh
make demo
make check
```

The first run generates local passwords in `.env`, applies migrations, creates two users and two films, and waits for indexing. Keep `.env` with the Docker volumes. Regenerating it does not reset database credentials. Use `make down` to stop the demo and retain the data.

| Try it locally | What to look for |
| --- | --- |
| [Content API](http://localhost:18000/api/openapi) | [Search for Demo](http://localhost:18000/api/v1/films/search?query=Demo) as a guest. Only *Night Train* is visible. |
| [Auth API](http://localhost:18001/docs) | Log in with `POST /api/v1/auth/login` as `viewer@example.com` or `admin@example.com`. Use `DEMO_VIEWER_PASSWORD` or `DEMO_ADMIN_PASSWORD` from `.env`. |
| [Django Admin](http://localhost:18080/admin/) | Sign in as `admin@example.com`. Both *Night Train* and *First Light* are in the catalogue. |

## Grant and revoke access

Films released less than three calendar years ago require `films:recent:read`. The check uses the real gateway, a single viewer token and the `Premieres` role. It removes the grant in a `finally` block and refuses to change a viewer who already has access.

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

## Architecture

```mermaid
flowchart LR
    G[Nginx] --> D[Django Admin]
    G --> C[Content API]
    G --> A[Auth API]
    D -->|login| A
    D --> P[(PostgreSQL · catalogue)]
    P --> E[ETL]
    E --> S[(Elasticsearch)]
    C -->|search| S
    C -->|verify dates| D
    C -->|check session| A
    C --> R[(Redis)]
    A --> R
    A --> U[(PostgreSQL · users)]
```

## Engineering decisions

| Decision | Benefit and trade-off |
| --- | --- |
| [Index release dates](services/etl/elastic.py) | Elasticsearch applies `bool.filter` before sorting and pagination. A deep page needs one search and at most one batch of dates from Django. |
| [Recheck the returned page](integrations/film_access.py) | A date change can restrict access before ETL catches up. The API drops stale hits, so a page may temporarily be shorter. A failed date check returns `503`. |
| [Check access before Redis](integrations/content.py) | Only unrestricted users share cached responses. Guests and restricted viewers bypass that cache. Public requests still work during an Auth outage. Requests carrying a bearer token fail closed. |
| [Checkpoint after a successful bulk write](services/etl/main.py) | ETL tracks `(modified, id)` in PostgreSQL order. Replaying a batch replaces documents by film UUID. On startup a missing index or an older mapping without `creation_date` triggers a backfill. |

**Search performance.** On a local catalogue of 2,002 films, page 10 p95 went from **200 ms to 39 ms**. [Full results, including the first iteration that hurt page 1 throughput](docs/performance.md).

## Tests and CI

```sh
make test
```

[The test script](scripts/test.sh) runs one disposable Compose project with no host ports. It removes its own volumes on exit. You can stop the demo first on a memory-constrained machine.

- [Auth](services/auth/tests/) covers sessions, concurrent refresh, access control, migrations, rate limits and OAuth with a simulated provider.
- [Content](services/content/tests/functional/src/) calls a running API with an isolated Elasticsearch index and Redis database.
- [ETL](tests/test_etl.py) exercises replay, timeouts, rejected writes, checkpoint recovery and mapping upgrades.
- [End-to-end checks](tests/) create films in Django, verify indexing and pagination, pause ETL, revoke access with a warm cache and stop Redis, Auth and Elasticsearch to check failure behaviour.

[GitHub Actions](.github/workflows/tests.yml) runs Ruff, Gitleaks and `make test`. The coverage badge records the v1.0.0 snapshot. Each run reports statement coverage for Auth and the running Content API separately in its job summary.

## Trace a role change

After `make demo`, start Jaeger, run the scenario and open [Jaeger](http://localhost:16686). Choose service `auth` and the `DELETE /api/v1/users/{user_id}/roles/{role_id}` operation. Match `http.request_id` to a gateway log entry.

```sh
docker compose -f compose.yaml -f compose.override.yaml -f compose.tracing.yaml up -d --wait
make check
```

![Jaeger trace of Auth returning HTTP 204 for the role revocation](docs/jaeger.png)

This trace covers the Auth request. Stop the demo and Jaeger with `docker compose -f compose.yaml -f compose.override.yaml -f compose.tracing.yaml down`.

## Scope

The demo binds published ports to loopback and uses Django's development server. Indexing is asynchronous and covers inserts and updates. Hard deletes are not propagated. Full-access results may be cached for five minutes. Recreating Redis ends active sessions.

For optional Yandex OAuth, set `YANDEX_CLIENT_ID`, `YANDEX_CLIENT_SECRET` and `YANDEX_REDIRECT_URI` in `.env`, register `http://localhost:18001/api/v1/auth/yandex/callback` as the callback and rerun `make demo`.

This project grew out of my individual assignments in Yandex Practicum's Middle Python Developer course. I integrated the services, connected the catalogue to search and added synthetic fixtures, end-to-end tests and reproducible benchmarks.
