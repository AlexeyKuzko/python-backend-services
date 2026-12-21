from elasticsearch import (
    AsyncElasticsearch,
    ConnectionError,
    ConnectionTimeout,
    NotFoundError,
)
from fastapi import Depends

from core.config import settings
from models.film import Film, FilmSummary
from services.interfaces import FilmStorage, StorageUnavailable

es: AsyncElasticsearch | None = None


async def get_elastic() -> AsyncElasticsearch:
    return es


class ElasticsearchFilmStorage:
    def __init__(self, client: AsyncElasticsearch, index: str):
        self.client = client
        self.index = index

    async def get_by_id(self, film_id: str) -> Film | None:
        try:
            doc = await self.client.get(index=self.index, id=film_id)
        except NotFoundError as exc:
            if isinstance(exc.body, dict) and exc.body.get("found") is False:
                return None
            raise StorageUnavailable from exc
        except (ConnectionError, ConnectionTimeout) as exc:
            raise StorageUnavailable from exc
        return Film.model_validate(doc["_source"])

    async def get_list(
        self,
        page_size: int,
        page_number: int,
        sort: str | None = "-imdb_rating",
        query: str | None = None,
    ) -> list[FilmSummary]:
        search_query = {"match_all": {}}
        if query is not None:
            search_query = {
                "multi_match": {"query": query, "fields": ["title^2", "description"]},
            }
        sort_field = sort.lstrip("-") if sort else "_score"
        if sort_field == "title":
            sort_field = "title.raw"
        sort_order = "desc" if not sort or sort.startswith("-") else "asc"

        try:
            response = await self.client.search(
                index=self.index,
                query=search_query,
                sort=[{sort_field: sort_order}, {"id": "asc"}],
                from_=(page_number - 1) * page_size,
                size=page_size,
                source_includes=["id", "title", "imdb_rating"],
                track_total_hits=False,
            )
        except (ConnectionError, ConnectionTimeout, NotFoundError) as exc:
            raise StorageUnavailable from exc
        return [
            FilmSummary.model_validate(hit["_source"])
            for hit in response["hits"]["hits"]
        ]


def get_film_storage(
    client: AsyncElasticsearch = Depends(get_elastic),
) -> FilmStorage:
    return ElasticsearchFilmStorage(client, settings.elastic_index)
