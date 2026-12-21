from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import psycopg2
from psycopg2 import InterfaceError, OperationalError
from psycopg2.extensions import connection
from psycopg2.extras import RealDictCursor, register_uuid
from retry import backoff

register_uuid()


Entity = Literal["film_work", "person", "genre"]

ENTITY_TABLES: dict[Entity, str] = {
    "film_work": "content.film_work",
    "person": "content.person",
    "genre": "content.genre",
}


@dataclass(frozen=True, order=True)
class Cursor:
    modified: datetime
    id: UUID

    @classmethod
    def initial(cls) -> Cursor:
        return cls(
            modified=datetime.fromisoformat("1970-01-01T00:00:00"),
            id=UUID(int=0),
        )

    @classmethod
    def from_state(cls, value: Mapping[str, str] | None) -> Cursor:
        if not value:
            return cls.initial()
        return cls(
            modified=datetime.fromisoformat(value["modified"]),
            id=UUID(value["id"]),
        )

    def to_state(self) -> dict[str, str]:
        return {
            "modified": self.modified.isoformat(),
            "id": str(self.id),
        }


class PostgresExtractor:
    def __init__(self, connection_parameters: Mapping[str, Any]) -> None:
        self.connection_parameters = dict(connection_parameters)
        self._connection: connection | None = None

    def _get_connection(self) -> connection:
        if self._connection is None or self._connection.closed:
            self._connection = psycopg2.connect(**self.connection_parameters)
            self._connection.autocommit = True
        return self._connection

    @backoff(exceptions=(OperationalError, InterfaceError))
    def _fetch_all(
        self,
        query: str,
        parameters: Sequence[Any],
    ) -> list[dict[str, Any]]:
        try:
            database = self._get_connection()
            with database.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(query, parameters)
                return [dict(row) for row in cursor.fetchall()]
        except (OperationalError, InterfaceError):
            self.close()
            raise

    def fetch_changed(
        self,
        entity: Entity,
        cursor: Cursor,
        limit: int,
    ) -> list[Cursor]:
        try:
            table = ENTITY_TABLES[entity]
        except KeyError as error:
            raise ValueError(f"Unsupported ETL entity: {entity}") from error

        rows = self._fetch_all(
            f"""
            SELECT id, modified
            FROM {table}
            WHERE (modified, id) > (%s, %s)
            ORDER BY modified, id
            LIMIT %s
            """,
            (cursor.modified, cursor.id, limit),
        )
        return [Cursor(modified=row["modified"], id=row["id"]) for row in rows]

    def fetch_related_film_ids(
        self,
        entity: Entity,
        source_ids: Sequence[UUID],
        after_id: UUID,
        limit: int,
    ) -> list[UUID]:
        if entity == "film_work":
            return sorted(
                (source_id for source_id in source_ids if source_id > after_id),
            )[:limit]

        relations = {
            "person": ("content.person_film_work", "person_id"),
            "genre": ("content.genre_film_work", "genre_id"),
        }
        try:
            relation_table, source_column = relations[entity]
        except KeyError as error:
            raise ValueError(f"Unsupported ETL entity: {entity}") from error

        rows = self._fetch_all(
            f"""
            SELECT DISTINCT film_work_id
            FROM {relation_table}
            WHERE {source_column} = ANY(%s::uuid[])
              AND film_work_id > %s
            ORDER BY film_work_id
            LIMIT %s
            """,
            ([str(source_id) for source_id in source_ids], after_id, limit),
        )
        return [row["film_work_id"] for row in rows]

    def fetch_movies(self, film_ids: Sequence[UUID]) -> list[dict[str, Any]]:
        if not film_ids:
            return []
        identifiers = [str(film_id) for film_id in film_ids]
        return self._fetch_all(
            """
            WITH genres AS (
                SELECT
                    gfw.film_work_id,
                    array_agg(DISTINCT g.name ORDER BY g.name) AS genres
                FROM content.genre_film_work AS gfw
                JOIN content.genre AS g ON g.id = gfw.genre_id
                WHERE gfw.film_work_id = ANY(%s::uuid[])
                GROUP BY gfw.film_work_id
            ),
            persons AS (
                SELECT
                    pfw.film_work_id,
                    jsonb_agg(
                        DISTINCT jsonb_build_object(
                            'id', p.id,
                            'name', p.full_name
                        )
                    ) FILTER (WHERE pfw.role = 'director') AS directors,
                    jsonb_agg(
                        DISTINCT jsonb_build_object(
                            'id', p.id,
                            'name', p.full_name
                        )
                    ) FILTER (WHERE pfw.role = 'actor') AS actors,
                    jsonb_agg(
                        DISTINCT jsonb_build_object(
                            'id', p.id,
                            'name', p.full_name
                        )
                    ) FILTER (WHERE pfw.role = 'writer') AS writers
                FROM content.person_film_work AS pfw
                JOIN content.person AS p ON p.id = pfw.person_id
                WHERE pfw.film_work_id = ANY(%s::uuid[])
                GROUP BY pfw.film_work_id
            )
            SELECT
                fw.id,
                fw.rating,
                fw.creation_date,
                fw.title,
                fw.description,
                COALESCE(g.genres, ARRAY[]::text[]) AS genres,
                COALESCE(p.directors, '[]'::jsonb) AS directors,
                COALESCE(p.actors, '[]'::jsonb) AS actors,
                COALESCE(p.writers, '[]'::jsonb) AS writers
            FROM content.film_work AS fw
            LEFT JOIN genres AS g ON g.film_work_id = fw.id
            LEFT JOIN persons AS p ON p.film_work_id = fw.id
            WHERE fw.id = ANY(%s::uuid[])
            ORDER BY fw.id
            """,
            (identifiers, identifiers, identifiers),
        )

    def close(self) -> None:
        if self._connection is not None and not self._connection.closed:
            self._connection.close()
        self._connection = None
