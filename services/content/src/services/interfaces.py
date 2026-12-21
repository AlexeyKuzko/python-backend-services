from typing import Protocol

from models.film import Film, FilmSummary


class StorageUnavailable(Exception):
    """Film storage is unavailable."""


class Cache(Protocol):
    async def get(self, key: str) -> bytes | None: ...

    async def set(self, key: str, data: str, ttl: int) -> None: ...


class FilmStorage(Protocol):
    async def get_by_id(self, film_id: str) -> Film | None: ...

    async def get_list(
        self,
        page_size: int,
        page_number: int,
        sort: str | None = "-imdb_rating",
        query: str | None = None,
    ) -> list[FilmSummary]: ...
