from fastapi import Depends

from db.cached import get_cached_film_storage
from models.film import Film, FilmSummary
from services.interfaces import FilmStorage


class FilmService:
    def __init__(self, storage: FilmStorage):
        self.storage = storage

    async def get_by_id(self, film_id: str) -> Film | None:
        return await self.storage.get_by_id(film_id)

    async def get_list(
        self,
        page_size: int,
        page_number: int,
        sort: str | None = "-imdb_rating",
        query: str | None = None,
    ) -> list[FilmSummary]:
        return await self.storage.get_list(page_size, page_number, sort, query)


def get_film_service(
    storage: FilmStorage = Depends(get_cached_film_storage),
) -> FilmService:
    return FilmService(storage)
