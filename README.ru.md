# python-backend-services

[![Tests](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml)
![Python 3.11 and 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
[![Coverage](https://img.shields.io/badge/coverage-Auth%2083%25%20%C2%B7%20Content%2098%25-237A49)](https://github.com/AlexeyKuzko/python-backend-services/actions/workflows/tests.yml)

[English version](README.md) · [Замеры поиска](docs/performance.md) · [Интеграционные тесты](tests/)

Бэкенд онлайн-кинотеатра на Python. Редактор ведёт каталог в Django, поисковый API читает его из Elasticsearch, а отдельный сервис авторизации управляет доступом к премьерам.

**Главный сценарий** — выдать зрителю доступ, открыть фильм, отозвать роль и повторить запрос с тем же токеном. Даже при заполненном кэше карточка снова возвращает `403`, а фильм исчезает из списка и поиска.

## Быстрый запуск

Нужны Docker с Compose v2.24+ и Linux-контейнерами, Make и OpenSSL. Локальный Python и аккаунт Яндекса не требуются. Команды выполняются из корня репозитория.

```sh
make demo
make check
```

При первом запуске Make генерирует локальный `.env`. Стенд применяет миграции, создаёт два фильма и две учётные записи, затем ждёт индексации. Повторный запуск сохраняет данные в томах Docker. Остановка — `make down`.

| Интерфейс | Как проверить |
|---|---|
| [Content API](http://localhost:18000/api/openapi) | Выполнить [поиск Demo](http://localhost:18000/api/v1/films/search?query=Demo). Гостю виден только *Night Train*. |
| [Auth API](http://localhost:18001/docs) | Авторизоваться через `POST /api/v1/auth/login`. Для запросов к защищённым методам использовать полученный access-токен. |
| [Django Admin](http://localhost:18080/admin/) | Войти как `admin@example.com`. В каталоге видны *Night Train* и *First Light*. |

Пароли `admin@example.com` и `viewer@example.com` находятся в локальном файле `.env` в переменных `DEMO_ADMIN_PASSWORD` и `DEMO_VIEWER_PASSWORD`. Сохраните файл между запусками. Удаление файла не меняет пароли в уже созданных базах.

### Что проверяет make check

[Сценарий через Nginx](tests/demo.py) использует рабочие API демостенда. Для фильма моложе трёх лет нужно право `films:recent:read`.

| Состояние зрителя | Карточка премьеры | Список и поиск |
|---|---|---|
| Гость | 401 | Только старый фильм |
| После входа | 403 | Только старый фильм |
| Администратор назначил роль Premieres | 200 | Оба фильма |
| Администратор отозвал роль | 403 | Только старый фильм |

Проверка временно назначает демозрителю роль и снимает её в блоке `finally`. Если у зрителя уже есть право на премьеры, сценарий прерывается до изменения ролей.

```mermaid
sequenceDiagram
    actor Admin as Администратор
    actor Viewer as Зритель
    participant Auth
    participant Content
    participant Redis
    Viewer->>Content: GET карточки премьеры
    Content->>Auth: Проверка сессии и прав
    Auth-->>Content: Только публичные фильмы
    Content-->>Viewer: 403
    Admin->>Auth: PUT назначить роль
    Auth-->>Admin: 204
    Viewer->>Content: GET с тем же токеном
    Content->>Auth: Проверка прав
    Auth-->>Content: Доступ к премьерам
    Content->>Redis: Прочитать или записать карточку
    Content-->>Viewer: 200
    Admin->>Auth: DELETE отозвать роль
    Auth-->>Admin: 204
    Viewer->>Content: GET с тем же токеном
    Content->>Auth: Проверка прав
    Auth-->>Content: Только публичные фильмы
    Content-->>Viewer: 403
    Note over Content,Redis: Карточка остаётся в кэше
```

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

| Компонент | Ключевые решения |
|---|---|
| [Auth](services/auth/auth_service/) | FastAPI, SQLAlchemy, Alembic. Ротация refresh-токенов, отзыв сессий, роли, лимиты запросов и опциональный вход через Яндекс. |
| [Admin](services/admin/movies/) | Django и PostgreSQL. Каталог, жанры и участники. [Вход через Auth](integrations/django.py) доступен суперпользователю. |
| [ETL](services/etl/main.py) | Пакетная загрузка из PostgreSQL, обработка изменений по паре `(modified, id)`, сохранение позиции после успешной записи в индекс. |
| [Content](services/content/src/) | Асинхронный FastAPI, полнотекстовый поиск, сортировка, пагинация и Redis. |
| [Интеграции](integrations/) | Nginx выдаёт идентификатор запроса. Адаптер проверяет права до чтения кэша и [фильтрует фильмы до пагинации](integrations/film_access.py). |

## Инженерные решения

- **Поиск и права.** ETL переносит дату релиза в Elasticsearch. Фильтр `bool.filter` применяется до пагинации. API сверяет с Django только текущую страницу. Если дата изменилась раньше индекса, API скрывает фильм сразу. До обновления индекса страница может быть короче. При недоступности проверки дат API возвращает `503`.
- **Кэш.** Только пользователи с доступом ко всем фильмам читают общий кэш. Анонимный поиск работает при отказе Auth. Запрос с токеном в этом случае получает `503`.
- **Повторная загрузка.** ETL сохраняет позицию после записи всей пачки. При повторе он перезаписывает документы по UUID. Если при запуске нет индекса или в нём отсутствует поле `creation_date`, ETL заново загружает каталог.

В локальном каталоге из 2 002 фильмов p95 поиска на десятой странице снизился **с 200 до 39 мс**. В [отчёте](docs/performance.md) есть все замеры и разбор промежуточной версии, в которой первая страница работала медленнее.

## Тесты

```sh
make test
```

[Скрипт](scripts/test.sh) создаёт временный проект Compose без публикации портов и удаляет его тома после проверки. Он не требует запущенного демо. На машине с небольшим объёмом памяти перед тестами можно остановить демо командой `make down`.

- [Auth](services/auth/tests/) — контракты HTTP, миграции, конкурентное обновление сессий, отзыв прав, OAuth с имитацией провайдера и отказы зависимостей.
- [Content](services/content/tests/functional/src/) — HTTP-запросы к API с тестовым индексом Elasticsearch и Redis. Проверяются поиск, пагинация, сортировка и поведение кэша.
- [ETL](tests/test_etl.py) — повторная загрузка, обновление схемы индекса, таймаут при записи, сбой сохранения позиции.
- [Сквозные проверки](tests/) — создание фильма в Django, поиск через API, рассинхронизация дат, отзыв роли при заполненном кэше и остановка Redis, Auth и Elasticsearch.

[GitHub Actions](.github/workflows/tests.yml) запускает Ruff, Gitleaks и `make test`. Бейдж покрытия показывает значения на момент релиза v1.0.0. В сводке каждого запуска есть результаты тестов и покрытие кода Auth и работающего Content API по отдельности.

## Дополнительные возможности

**Трассировка Auth.** После `make demo` можно добавить Jaeger и открыть [интерфейс трассировок](http://localhost:16686) для сервиса `auth`.

```sh
docker compose -f compose.yaml -f compose.override.yaml -f compose.tracing.yaml up -d --wait
make check
```

В Jaeger выберите операцию `DELETE /api/v1/users/{user_id}/roles/{role_id}`. Атрибут `http.request_id` связывает запрос с записью в журнале шлюза. На скриншоте виден ответ Auth при отзыве роли.

![Трассировка отзыва роли в Jaeger, Auth вернул 204](docs/jaeger.png)

Чтобы остановить стенд с Jaeger, выполните `docker compose -f compose.yaml -f compose.override.yaml -f compose.tracing.yaml down`.

**Яндекс OAuth.** Для реального входа добавьте в `.env` значения `YANDEX_CLIENT_ID`, `YANDEX_CLIENT_SECRET` и `YANDEX_REDIRECT_URI`. Используйте адрес возврата `http://localhost:18001/api/v1/auth/yandex/callback` и повторите `make demo`. Без этих параметров вход по email работает самостоятельно.

## Границы демо

- Стенд рассчитан на локальный запуск. Порты шлюза привязаны к loopback, Django использует сервер разработки. Для внешнего доступа потребуется отдельная конфигурация.
- Индексация асинхронная. ETL переносит новые и изменённые записи. Физическое удаление фильма из PostgreSQL не удаляет документ из индекса.
- Полная выдача может оставаться в кэше до пяти минут. Доступ к ней проверяется на каждый запрос. При пересоздании Redis завершаются активные сессии.

Проект вырос из индивидуальных работ курса «Мидл Python-разработчик» Яндекс Практикума. Для этой версии я объединил сервисы, подключил загрузку каталога, добавил синтетические данные и сквозную проверку прав. В репозитории нет учебных дампов и текстов заданий.
