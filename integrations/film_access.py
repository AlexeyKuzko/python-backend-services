"""Возраст фильмов из Django и фильтрация выдачи Elasticsearch."""

import asyncio
import re
from datetime import UTC, date, datetime
from uuid import UUID

import httpx

from integrations.client import AuthError, request_id


def public_cutoff(today: date | None = None) -> date:
    """Вернуть границу трёх календарных лет по UTC, включая 29 февраля."""
    today = today or datetime.now(UTC).date()
    try:
        return today.replace(year=today.year - 3)
    except ValueError:
        return today.replace(year=today.year - 3, day=28)


class FilmCatalogue:
    """Читать даты небольшими пакетами из внутреннего API Django."""

    def __init__(self, url: str):
        """Доверять только явному адресу, не использовать прокси окружения."""
        parsed = httpx.URL(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.host
                or parsed.userinfo or parsed.query or parsed.fragment):
            raise ValueError("Invalid FILM_CATALOG_URL")
        self.url = url
        self.http = httpx.AsyncClient(
            timeout=2, follow_redirects=False, trust_env=False,
        )

    async def close(self):
        """Закрыть HTTP-пул при завершении контентного приложения."""
        await self.http.aclose()

    async def public_ids(self, ids, cutoff, correlation, traceparent):
        """Отсутствующие и неизвестные даты не делают фильм публичным."""
        headers = {"X-Request-Id": request_id(correlation)}
        if isinstance(traceparent, str) and re.fullmatch(
            r"[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}",
            traceparent,
        ):
            headers["traceparent"] = traceparent
        try:
            response = await self.http.get(
                self.url, params={"ids": ",".join(ids)}, headers=headers,
            )
            if response.status_code != 200:
                raise ValueError("Catalogue unavailable")
            dates = response.json()["dates"]
            if not isinstance(dates, dict) or not set(dates).issubset(ids):
                raise ValueError("Invalid catalogue response")
            result = set()
            for film_id, value in dates.items():
                if value is not None:
                    parsed = date.fromisoformat(value)
                    if parsed.isoformat() != value:
                        raise ValueError("Invalid film date")
                    if parsed <= cutoff:
                        result.add(film_id)
            return result
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise AuthError(503, "catalogue_unavailable") from None


class AgeFilteredElasticsearch:
    """Сохранить запросы старого API и отбирать доступные фильмы до offset."""

    def __init__(self, client, catalogue, authenticated, correlation, parent):
        """Зафиксировать права и календарную границу одного запроса."""
        self.client = client
        self.catalogue = catalogue
        self.authenticated = authenticated
        self.correlation = correlation
        self.parent = parent
        self.cutoff = public_cutoff()

    async def get(self, **kwargs):
        """Проверить возраст существующего фильма до возврата деталей."""
        document = await self.client.get(**kwargs)
        film_id = document["_source"]["id"]
        public = await self.catalogue.public_ids(
            [film_id], self.cutoff, self.correlation, self.parent,
        )
        if film_id not in public:
            raise AuthError(403 if self.authenticated else 401,
                            "permission_denied" if self.authenticated
                            else "authentication_required")
        return document

    async def search(self, **kwargs):
        """Обойти снимок малыми пакетами; ограничить длительность запроса."""
        pit_id = None
        try:
            async with asyncio.timeout(5):
                offset = kwargs.pop("from_", 0)
                size = kwargs.pop("size", 50)
                pit = await self.client.open_point_in_time(
                    index=kwargs.pop("index"), keep_alive="1m",
                )
                pit_id = pit["id"]
                selected, skipped = [], 0
                while len(selected) < size:
                    response = await self.client.search(
                        **kwargs, size=100,
                        pit={"id": pit_id, "keep_alive": "1m"},
                    )
                    pit_id = response.get("pit_id", pit_id)
                    hits = response["hits"]["hits"]
                    if not hits:
                        break
                    public = await self.catalogue.public_ids(
                        [hit["_source"]["id"] for hit in hits], self.cutoff,
                        self.correlation, self.parent,
                    )
                    for hit in hits:
                        if hit["_source"]["id"] in public:
                            if skipped >= offset:
                                selected.append(hit)
                                if len(selected) == size:
                                    break
                            skipped += 1
                    if len(hits) < 100:
                        break
                    after = hits[-1]["sort"]
                    if after == kwargs.get("search_after"):
                        raise AuthError(503, "catalogue_unavailable")
                    kwargs["search_after"] = after
                return {"hits": {"hits": selected}}
        except TimeoutError:
            raise AuthError(503, "catalogue_unavailable") from None
        finally:
            if pit_id is not None:
                try:
                    await asyncio.wait_for(
                        self.client.close_point_in_time(id=pit_id), timeout=1,
                    )
                except Exception:
                    # Неудачное закрытие не раскрывает данные; PIT истечёт сам.
                    pass


def film_dates(request):
    """Внутренний read-only endpoint; наружный шлюз закрывает этот путь."""
    from django.db import DatabaseError
    from django.http import JsonResponse
    from movies.models import FilmWork

    if request.method != "GET":
        return JsonResponse({"error": {"code": "method_not_allowed"}},
                            status=405, headers={"Allow": "GET"})
    try:
        correlation = request_id(request.headers.get("X-Request-Id"))
        values = request.GET.get("ids", "").split(",")
        if not 1 <= len(values) <= 100:
            raise ValueError("Invalid batch")
        ids = [UUID(value) for value in values]
    except ValueError:
        return JsonResponse({"error": {"code": "validation_error"}},
                            status=400)
    try:
        rows = FilmWork.objects.filter(id__in=ids).order_by().values_list(
            "id", "creation_date",
        )
        dates = {str(film_id): value.isoformat() if value else None
                 for film_id, value in rows}
        return JsonResponse({"dates": dates}, headers={
            "X-Request-Id": correlation, "Cache-Control": "no-store",
        })
    except DatabaseError:
        return JsonResponse({"error": {"code": "catalogue_unavailable"}},
                            status=503)
