from http import HTTPStatus
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from models.film import FilmSummary
from services.film import FilmService, get_film_service

router = APIRouter()


class FilmShort(BaseModel):
    uuid: UUID
    title: str
    imdb_rating: float | None


class FilmDetails(FilmShort):
    description: str | None


def get_pagination(
    page_size: int = Query(50, ge=1, le=100),
    page_number: int = Query(
        1,
        ge=1,
        description="page_size × page_number не больше 10000.",
    ),
) -> dict[str, int]:
    if page_size * page_number > 10000:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail="page_size * page_number must not exceed 10000",
        )
    return {"page_size": page_size, "page_number": page_number}


def _short_films(films: list[FilmSummary]) -> list[FilmShort]:
    return [
        FilmShort(uuid=film.id, title=film.title, imdb_rating=film.imdb_rating)
        for film in films
    ]


@router.get("", response_model=list[FilmShort], summary="Список фильмов")
async def film_list(
    sort: Literal["imdb_rating", "-imdb_rating", "title", "-title"] = "-imdb_rating",
    pagination: dict[str, int] = Depends(get_pagination),
    film_service: FilmService = Depends(get_film_service),
) -> list[FilmShort]:
    films = await film_service.get_list(sort=sort, **pagination)
    return _short_films(films)


@router.get("/search", response_model=list[FilmShort], summary="Поиск фильмов")
async def film_search(
    query: str = Query(..., min_length=1, max_length=200, pattern=r"\S"),
    pagination: dict[str, int] = Depends(get_pagination),
    film_service: FilmService = Depends(get_film_service),
) -> list[FilmShort]:
    films = await film_service.get_list(query=query.strip(), sort=None, **pagination)
    return _short_films(films)


@router.get(
    "/{film_id}",
    response_model=FilmDetails,
    summary="Информация о фильме",
    description="Получение фильма по его идентификатору.",
    response_description="Идентификатор, название, рейтинг и описание фильма",
)
async def film_details(
    film_id: UUID,
    film_service: FilmService = Depends(get_film_service),
) -> FilmDetails:
    film = await film_service.get_by_id(str(film_id))
    if not film:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="film not found")
    return FilmDetails(
        uuid=film.id,
        title=film.title,
        imdb_rating=film.imdb_rating,
        description=film.description,
    )
