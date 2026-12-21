from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from elastic_transport import ConnectionError, ConnectionTimeout
from elasticsearch import Elasticsearch
from retry import backoff

MOVIES_INDEX: dict[str, Any] = {
    "settings": {
        "refresh_interval": "1s",
        "analysis": {
            "filter": {
                "english_stop": {
                    "type": "stop",
                    "stopwords": "_english_",
                },
                "english_stemmer": {
                    "type": "stemmer",
                    "language": "english",
                },
                "english_possessive_stemmer": {
                    "type": "stemmer",
                    "language": "possessive_english",
                },
                "russian_stop": {
                    "type": "stop",
                    "stopwords": "_russian_",
                },
                "russian_stemmer": {
                    "type": "stemmer",
                    "language": "russian",
                },
            },
            "analyzer": {
                "ru_en": {
                    "tokenizer": "standard",
                    "filter": [
                        "lowercase",
                        "english_stop",
                        "english_stemmer",
                        "english_possessive_stemmer",
                        "russian_stop",
                        "russian_stemmer",
                    ],
                }
            },
        },
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "id": {"type": "keyword"},
            "imdb_rating": {"type": "float"},
            "creation_date": {"type": "date", "format": "strict_date"},
            "genres": {"type": "keyword"},
            "title": {
                "type": "text",
                "analyzer": "ru_en",
                "fields": {"raw": {"type": "keyword"}},
            },
            "description": {"type": "text", "analyzer": "ru_en"},
            "directors_names": {"type": "text", "analyzer": "ru_en"},
            "actors_names": {"type": "text", "analyzer": "ru_en"},
            "writers_names": {"type": "text", "analyzer": "ru_en"},
            "directors": {
                "type": "nested",
                "dynamic": "strict",
                "properties": {
                    "id": {"type": "keyword"},
                    "name": {"type": "text", "analyzer": "ru_en"},
                },
            },
            "actors": {
                "type": "nested",
                "dynamic": "strict",
                "properties": {
                    "id": {"type": "keyword"},
                    "name": {"type": "text", "analyzer": "ru_en"},
                },
            },
            "writers": {
                "type": "nested",
                "dynamic": "strict",
                "properties": {
                    "id": {"type": "keyword"},
                    "name": {"type": "text", "analyzer": "ru_en"},
                },
            },
        },
    },
}


class BulkLoadError(RuntimeError):
    pass


class ElasticsearchLoader:
    def __init__(
        self,
        url: str,
        *,
        timeout: float,
        index: str = "movies",
    ) -> None:
        self.index = index
        self.client = Elasticsearch(
            url,
            request_timeout=timeout,
            max_retries=0,
            retry_on_timeout=False,
        )

    @backoff(exceptions=(ConnectionError, ConnectionTimeout))
    def ensure_index(self, reset_checkpoint: Callable[[], None]) -> None:
        indices = self.client.indices
        if indices.exists(index=self.index):
            mapping = indices.get_mapping(index=self.index)[self.index]["mappings"]
            if "creation_date" in mapping["properties"]:
                return
            # Reset first so a crash between steps cannot skip the backfill.
            reset_checkpoint()
            indices.put_mapping(
                index=self.index,
                properties={
                    "creation_date": MOVIES_INDEX["mappings"]["properties"][
                        "creation_date"
                    ]
                },
            )
        else:
            reset_checkpoint()
            indices.create(
                index=self.index,
                settings=MOVIES_INDEX["settings"],
                mappings=MOVIES_INDEX["mappings"],
            )

    @backoff(exceptions=(ConnectionError, ConnectionTimeout))
    def load(
        self,
        documents: Sequence[dict[str, Any]],
        *,
        refresh: bool = False,
    ) -> None:
        if not documents:
            return

        operations: list[dict[str, Any]] = []
        for document in documents:
            operations.append(
                {
                    "index": {
                        "_index": self.index,
                        "_id": document["id"],
                    }
                }
            )
            operations.append(document)

        response = self.client.bulk(
            operations=operations,
            refresh=refresh,
        )
        if response.get("errors"):
            errors = [
                item["index"]["error"]
                for item in response["items"]
                if item["index"].get("error")
            ]
            first_error = errors[0]
            raise BulkLoadError(
                "Elasticsearch rejected "
                f"{len(errors)} documents: "
                f"{first_error.get('type')}: {first_error.get('reason')}"
            )

    def close(self) -> None:
        self.client.close()
