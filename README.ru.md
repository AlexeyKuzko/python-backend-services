# python-backend-services

[![Tests](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml)
![Python 3.11 and 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
[![Coverage](https://img.shields.io/badge/coverage-Auth%2083%25%20%C2%B7%20Content%2098%25-237A49)](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml)

[English version](README.md) · [Демо и трассировка Jaeger](docs/demo.ru.md) · [Замеры поиска](docs/performance.md)

Бэкенд онлайн-кинотеатра. Редактор ведёт каталог в [Django Admin](services/admin/movies/), зрители ищут фильмы через [FastAPI](services/content/src/) и Elasticsearch. Сервис [Auth](services/auth/auth_service/) управляет доступом к фильмам моложе трёх лет.

- **Отзыв роли.** После отзыва роли зритель с тем же токеном получает `403` вместо `200`. Премьера исчезает из списка и поиска, хотя её карточка остаётся в Redis.
- **Скорость поиска.** В [локальном тесте Locust на 2 002 фильмах](docs/performance.md) p95 поиска на десятой странице снизился **с 200 до 39 мс**. Пропускная способность выросла с 37,53 до 139,34 запроса в секунду.

## Быстрый запуск

Нужны Docker Compose v2.24+ с Linux-контейнерами, Make и OpenSSL. Запустите стенд и проверку из корня репозитория.

```sh
make demo
make check
```

`make demo` создаёт два фильма и две учётные записи. [`make check`](tests/demo.py) выдаёт и отзывает роль `Premieres` через Nginx и проверяет запись в Redis. Сохраните `.env` с паролями администратора и зрителя. `make down` останавливает стенд и сохраняет данные.

[Поиск от имени гостя](http://localhost:18000/api/v1/films/search?query=Demo) · [Content API](http://localhost:18000/api/openapi) · [Auth API](http://localhost:18001/docs) · [Django Admin](http://localhost:18080/admin/)

## Архитектура

```mermaid
flowchart LR
    G[Nginx] --> D[Django Admin]
    G --> C[Content API]
    G --> A[Auth API]
    D -->|вход| A
    D --> P[(PostgreSQL · каталог)]
    P --> E[ETL]
    E --> S[(Elasticsearch)]
    C -->|поиск| S
    C -->|даты выхода| D
    C -->|проверка сессии| A
    C --> R[(Redis)]
    A --> R
    A --> U[(PostgreSQL · пользователи)]
```

## Инженерные решения

- [Поиск](integrations/film_access.py) использует `bool.filter` в Elasticsearch до пагинации. API сверяет с Django даты выхода только для текущей страницы. Если редактор перенёс дату релиза, API сразу скрывает недоступный фильм. До обновления индекса страница может быть короче.
- API [проверяет права](integrations/content.py) до чтения кэша. Общим кэшем пользуются только зрители с доступом ко всему каталогу. При сбое Auth гостевой поиск работает, а запросы с токеном получают `503`.
- [Auth](services/auth/auth_service/sessions.py) поддерживает ротацию refresh-токенов и отзыв сессий. Пользователи и роли хранятся в PostgreSQL. Сервис использует SQLAlchemy для работы с данными и Alembic для миграций.
- [ETL](services/etl/main.py) сохраняет позицию `(modified, id)` после успешной записи всей партии документов в Elasticsearch. Повторная загрузка обновляет документы по UUID. В индекс попадают только новые и изменённые записи.

## Тесты и CI

```sh
make test
```

[GitHub Actions](.github/workflows/tests.yml) запускает Ruff, Gitleaks и [тесты на изолированном стенде Compose](scripts/test.sh). В [v1.0.0](https://github.com/AlexeyKuzko/python-backend-services/releases/tag/v1.0.0) прошли **343 теста**. На бейдже указано покрытие этого релиза, в сводке CI — текущие значения по сервисам.

| Сервис | Тестов | Примеры проверок |
| --- | ---: | --- |
| [Auth](services/auth/tests/) | 273 | Конкурентное обновление токенов, роли, OAuth |
| [Content](services/content/tests/functional/src/) | 67 | Поиск по HTTP, пагинация, кэш |
| [ETL](tests/test_etl.py) | 3 | Повторная загрузка, таймауты, восстановление позиции |

[Сквозные проверки](tests/) охватывают задержку индексации, изоляцию кэша и отказы Redis, Auth и Elasticsearch.

Я объединил проекты из курса «Мидл Python-разработчик» Яндекс Практикума, добавил синтетические данные, сквозные проверки и воспроизводимые замеры производительности.
