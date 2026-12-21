# python-backend-services

[![Tests](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml)
![Python 3.11 and 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
[![Coverage](https://img.shields.io/badge/coverage-Auth%2083%25%20%C2%B7%20Content%2098%25-237A49)](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml)

[Русская версия](README.ru.md) · [Demo & Jaeger trace](docs/demo.md) · [Benchmarks](docs/performance.md)

Movie catalogue with [Django Admin](services/admin/movies/), [FastAPI](services/content/src/) and Elasticsearch. Auth controls access to films released in the last three years.

- **Role revocation.** After the admin revokes access, a request with the same token returns `403` instead of `200`. The film disappears from lists and search results but remains cached in Redis.
- **Search latency.** On page 10, p95 fell from **200 ms to 39 ms** and throughput rose from 37.53 to 139.34 RPS in a [local Locust test with 2,002 films](docs/performance.md).

## Quick start

Run from the repository root with Docker Compose v2.24+ (Linux containers), Make and OpenSSL.

```sh
make demo
make check
```

`make demo` creates two users and two films. [`make check`](tests/demo.py) grants and revokes the `Premieres` role through Nginx and verifies the cache entry. Keep the generated `.env` for the admin and viewer passwords. `make down` stops the demo without deleting data.

[Try a guest search](http://localhost:18000/api/v1/films/search?query=Demo) · [Content API](http://localhost:18000/api/openapi) · [Auth API](http://localhost:18001/docs) · [Django Admin](http://localhost:18080/admin/)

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

- [Search](integrations/film_access.py) uses Elasticsearch `bool.filter` before pagination. The API checks only the returned page against Django. The API hides newly restricted films even when the index lags. Pages may temporarily be shorter.
- [Access control](integrations/content.py) runs before cache reads. Only unrestricted viewers share cached results. If Auth fails, guest search still works and requests with a token return `503`.
- [Auth](services/auth/auth_service/sessions.py) rotates refresh tokens and supports session revocation. It uses SQLAlchemy with PostgreSQL and Alembic for migrations.
- [ETL](services/etl/main.py) saves `(modified, id)` after a successful bulk write. Retries replace documents by film UUID. Indexing covers inserts and updates only.

## Tests and CI

```sh
make test
```

[GitHub Actions](.github/workflows/tests.yml) runs Ruff, Gitleaks and [isolated Compose tests](scripts/test.sh). **343 tests passed** in [v1.0.0](https://github.com/AlexeyKuzko/python-backend-services/releases/tag/v1.0.0). The badge shows release coverage. Each run reports current coverage per service.

| Suite | Tests | Examples |
| --- | ---: | --- |
| [Auth](services/auth/tests/) | 273 | Concurrent token refresh, roles, OAuth |
| [Content](services/content/tests/functional/src/) | 67 | HTTP search, pagination, caching |
| [ETL](tests/test_etl.py) | 3 | Replay, retries, checkpoint recovery |

[End-to-end checks](tests/) cover stale dates, cache isolation and outages of Redis, Auth and Elasticsearch.

I combined projects from my Yandex Practicum Python course into one backend and added synthetic data, end-to-end tests and reproducible benchmarks.
