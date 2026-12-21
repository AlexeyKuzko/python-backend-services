# Демо и трассировка

[README](../README.ru.md) · [English version](demo.md)

## Каталог

Запустите `make demo` из корня репозитория. Команда создаёт `.env`, применяет миграции и ждёт индексации двух фильмов. Сохраните `.env` вместе с томами Docker. Замена файла не меняет пароли в существующих базах.

| Интерфейс | Как проверить |
|---|---|
| [Content API](http://localhost:18000/api/openapi) | Выполнить [поиск Demo](http://localhost:18000/api/v1/films/search?query=Demo). Гостю виден только *Night Train*. |
| [Auth API](http://localhost:18001/docs) | Авторизоваться через `POST /api/v1/auth/login`. Для запросов к защищённым методам использовать полученный access-токен. |
| [Django Admin](http://localhost:18080/admin/) | Войти как `admin@example.com`. В каталоге видны *Night Train* и *First Light*. |

Пароли `admin@example.com` и `viewer@example.com` лежат в `.env` в переменных `DEMO_ADMIN_PASSWORD` и `DEMO_VIEWER_PASSWORD`.

## Выдача и отзыв роли

Для фильмов моложе трёх календарных лет нужно право `films:recent:read`. [`make check`](../tests/demo.py) отправляет запросы через Nginx с одним и тем же токеном зрителя.

| Зритель | Карточка премьеры | Список и поиск |
| --- | --- | --- |
| Гость | `401` | Night Train |
| После входа | `403` | Night Train |
| Получил роль `Premieres` | `200` | Оба фильма |
| После отзыва роли | `403` | Night Train |

После отзыва роли сценарий проверяет, что запись осталась в Redis, а администратор по-прежнему видит премьеру. Скрипт снимает роль в блоке `finally`. Если у зрителя уже есть доступ к премьерам, проверка завершается до изменения прав.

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

## Трассировка отзыва роли

На запущенном стенде подключите Jaeger и повторите проверку.

```sh
docker compose -f compose.yaml -f compose.override.yaml -f compose.tracing.yaml up -d --wait
make check
```

Откройте [Jaeger](http://localhost:16686), выберите сервис `auth` и операцию `DELETE /api/v1/users/{user_id}/roles/{role_id}`. Найдите запрос в журнале шлюза по атрибуту `http.request_id`.

![Трассировка отзыва роли в Jaeger, Auth вернул 204](jaeger.png)

Чтобы остановить стенд с Jaeger, выполните `docker compose -f compose.yaml -f compose.override.yaml -f compose.tracing.yaml down`.

## Яндекс OAuth

Для входа через Яндекс задайте `YANDEX_CLIENT_ID`, `YANDEX_CLIENT_SECRET` и `YANDEX_REDIRECT_URI` в `.env`. Укажите адрес возврата `http://localhost:18001/api/v1/auth/yandex/callback` и повторите `make demo`.

## Ограничения стенда

- Порты шлюза доступны только локально. Django использует сервер разработки.
- Кэш полной выдачи живёт до пяти минут. Пересоздание Redis завершает активные сессии.
- Если при запуске нет индекса или поля `creation_date`, [ETL](../services/etl/elastic.py) загружает каталог заново. Удаление фильма из PostgreSQL не удаляет его из индекса. При сбое проверки дат запросы с ограниченным доступом получают `503`.
