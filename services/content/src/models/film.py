from uuid import UUID

from pydantic import BaseModel


class FilmSummary(BaseModel):
    id: UUID
    title: str
    imdb_rating: float | None = None


class Film(FilmSummary):
    description: str | None = None
