from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


class DataTransformer:
    @staticmethod
    def _people(value: Any) -> list[dict[str, str]]:
        people = {(str(person["id"]), str(person["name"])) for person in (value or [])}
        return [
            {"id": person_id, "name": name}
            for person_id, name in sorted(
                people,
                key=lambda person: (person[1], person[0]),
            )
        ]

    def transform(self, row: Mapping[str, Any]) -> dict[str, Any]:
        directors = self._people(row.get("directors"))
        actors = self._people(row.get("actors"))
        writers = self._people(row.get("writers"))

        return {
            "id": str(row["id"]),
            "imdb_rating": row.get("rating"),
            "creation_date": row["creation_date"].isoformat()
            if row["creation_date"]
            else None,
            "genres": sorted({str(genre) for genre in (row.get("genres") or [])}),
            "title": row["title"],
            "description": row.get("description"),
            "directors_names": [person["name"] for person in directors],
            "actors_names": [person["name"] for person in actors],
            "writers_names": [person["name"] for person in writers],
            "directors": directors,
            "actors": actors,
            "writers": writers,
        }

    def transform_many(
        self,
        rows: Iterable[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        return [self.transform(row) for row in rows]
