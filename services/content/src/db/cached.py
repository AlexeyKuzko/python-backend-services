import json
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

from fastapi import Depends
from pydantic import TypeAdapter, ValidationError

from db.elastic import get_film_storage
from db.redis import get_cache
from models.film import Film, FilmSummary
from services.interfaces import Cache, FilmStorage

FILM_CACHE_EXPIRE_IN_SECONDS = 60 * 5
film_adapter = TypeAdapter(Film | None)
film_list_adapter = TypeAdapter(list[FilmSummary])
logger = logging.getLogger(__name__)
T = TypeVar("T")


class CachedFilmStorage:
    def __init__(self, cache: Cache, storage: FilmStorage):
        self.cache = cache
        self.storage = storage

    async def _get_or_load(
        self,
        key: str,
        adapter: TypeAdapter[T],
        load: Callable[[], Awaitable[T]],
    ) -> T:
        data = await self.cache.get(key)
        if data is not None:
            try:
                value = adapter.validate_json(data)
                if value is not None:
                    return value
            except ValidationError:
                logger.warning("Invalid film cache entry", exc_info=True)

        value = await load()
        if value is not None:
            await self.cache.set(
                key,
                adapter.dump_json(value).decode(),
                FILM_CACHE_EXPIRE_IN_SECONDS,
            )
        return value

    async def get_by_id(self, film_id: str) -> Film | None:
        return await self._get_or_load(
            f"films:detail:{film_id}",
            film_adapter,
            lambda: self.storage.get_by_id(film_id),
        )

    async def get_list(
        self,
        page_size: int,
        page_number: int,
        sort: str | None = "-imdb_rating",
        query: str | None = None,
    ) -> list[FilmSummary]:
        key = "films:list:" + json.dumps([sort, query, page_size, page_number])
        return await self._get_or_load(
            key,
            film_list_adapter,
            lambda: self.storage.get_list(page_size, page_number, sort, query),
        )


def get_cached_film_storage(
    cache: Cache = Depends(get_cache),
    storage: FilmStorage = Depends(get_film_storage),
) -> FilmStorage:
    return CachedFilmStorage(cache, storage)
