from uuid import UUID

import pytest

from tests.functional.settings import settings

pytestmark = pytest.mark.asyncio(loop_scope="session")
FILMS = "/api/v1/films"
UNKNOWN_ID = "ffffffff-ffff-ffff-ffff-ffffffffffff"


async def test_film_list(movies, make_get_request):
    response = await make_get_request(FILMS)

    assert response.status == 200
    assert [item["title"] for item in response.body] == [
        "Star Adventure",
        "Star Odyssey",
        "Silver Moon",
        "Космический рейс",
        "Ocean",
        "Untitled",
    ]
    assert all(set(item) == {"uuid", "title", "imdb_rating"} for item in response.body)
    assert response.body[0] == {
        "uuid": "00000000-0000-0000-0000-000000000001",
        "title": "Star Adventure",
        "imdb_rating": 9.5,
    }
    assert response.body[-1]["imdb_rating"] is None


@pytest.mark.parametrize(
    ("sort", "titles"),
    [
        (
            "imdb_rating",
            [
                "Ocean",
                "Космический рейс",
                "Star Odyssey",
                "Silver Moon",
                "Star Adventure",
                "Untitled",
            ],
        ),
        (
            "title",
            [
                "Ocean",
                "Silver Moon",
                "Star Adventure",
                "Star Odyssey",
                "Untitled",
                "Космический рейс",
            ],
        ),
        (
            "-title",
            [
                "Космический рейс",
                "Untitled",
                "Star Odyssey",
                "Star Adventure",
                "Silver Moon",
                "Ocean",
            ],
        ),
    ],
)
async def test_film_sorting(movies, make_get_request, sort, titles):
    response = await make_get_request(FILMS, {"sort": sort})

    assert response.status == 200
    assert [item["title"] for item in response.body] == titles


async def test_film_pagination(movies, make_get_request):
    pages = [
        await make_get_request(FILMS, {"page_size": 2, "page_number": page})
        for page in (1, 2, 3, 4)
    ]

    assert all(response.status == 200 for response in pages)
    assert [[item["title"] for item in response.body] for response in pages] == [
        ["Star Adventure", "Star Odyssey"],
        ["Silver Moon", "Космический рейс"],
        ["Ocean", "Untitled"],
        [],
    ]


async def test_default_page_size(es_write_data, make_get_request):
    await es_write_data(
        [
            {
                "id": str(UUID(int=100 + number)),
                "title": f"Film {number}",
                "imdb_rating": 5.0,
            }
            for number in range(55)
        ]
    )

    default = await make_get_request(FILMS)
    last_page = await make_get_request(FILMS, {"page_number": 2})
    maximum = await make_get_request(FILMS, {"page_size": 100})

    assert (default.status, last_page.status, maximum.status) == (200, 200, 200)
    assert len(default.body) == 50
    assert len(last_page.body) == 5
    assert len(maximum.body) == 55
    assert {item["uuid"] for item in default.body}.isdisjoint(
        item["uuid"] for item in last_page.body
    )


@pytest.mark.parametrize(
    "params",
    [
        {"page_size": 0},
        {"page_size": -1},
        {"page_size": 101},
        {"page_size": "text"},
        {"page_size": "1.5"},
        {"page_size": ""},
        {"page_number": 0},
        {"page_number": -1},
        {"page_number": "text"},
        {"page_number": "1.5"},
        {"page_number": ""},
        {"page_size": 100, "page_number": 101},
        {"sort": "unknown"},
        {"sort": ""},
    ],
)
async def test_film_list_validation(make_get_request, params):
    response = await make_get_request(FILMS, params)

    assert response.status == 422


async def test_last_allowed_result_window(es_client, make_get_request):
    response = await make_get_request(FILMS, {"page_size": 100, "page_number": 100})

    assert response.status == 200
    assert response.body == []


async def test_film_details(movies, make_get_request):
    response = await make_get_request(f"{FILMS}/{movies[0]['id']}")

    assert response.status == 200
    assert response.body == {
        "uuid": "00000000-0000-0000-0000-000000000001",
        "title": "Star Adventure",
        "imdb_rating": 9.5,
        "description": "A pilot crosses the galaxy.",
    }


async def test_nullable_film_fields(movies, make_get_request):
    response = await make_get_request(f"{FILMS}/{movies[-1]['id']}")

    assert response.status == 200
    assert response.body["imdb_rating"] is None
    assert response.body["description"] is None


@pytest.mark.parametrize(
    "film_id", ["invalid-uuid", "123", "00000000-0000-0000-0000-00000000000z"]
)
async def test_invalid_film_id(make_get_request, film_id):
    response = await make_get_request(f"{FILMS}/{film_id}")

    assert response.status == 422


async def test_unknown_film_is_not_cached(es_write_data, make_get_request):
    missing = await make_get_request(f"{FILMS}/{UNKNOWN_ID}")
    await es_write_data([{"id": UNKNOWN_ID, "title": "New film", "imdb_rating": 7.0}])
    found = await make_get_request(f"{FILMS}/{UNKNOWN_ID}")

    assert missing.status == 404
    assert found.status == 200
    assert found.body["title"] == "New film"


async def test_film_details_cache(
    movies, es_write_data, redis_client, make_get_request
):
    film = movies[0]
    path = f"{FILMS}/{film['id']}"
    original = await make_get_request(path)
    await es_write_data([{**film, "title": "Updated title"}])
    cached = await make_get_request(path)
    cache_key = f"films:detail:{film['id']}"

    assert original.status == cached.status == 200
    assert cached.body == original.body
    assert 0 < await redis_client.ttl(cache_key) <= 300

    await redis_client.delete(cache_key)
    refreshed = await make_get_request(path)
    assert refreshed.status == 200
    assert refreshed.body["title"] == "Updated title"


async def test_film_list_cache(
    movies, es_client, redis_client, clear_cache, make_get_request
):
    original = await make_get_request(FILMS)
    await es_client.delete(index=settings.es_index, id=movies[0]["id"], refresh=True)
    cached = await make_get_request(FILMS)
    keys = [key async for key in redis_client.scan_iter(match="films:list:*")]

    assert original.status == cached.status == 200
    assert len(original.body) == 6
    assert cached.body == original.body
    assert len(keys) == 1
    assert 0 < await redis_client.ttl(keys[0]) <= 300

    await clear_cache()
    refreshed = await make_get_request(FILMS)
    assert refreshed.status == 200
    assert len(refreshed.body) == 5
    assert movies[0]["id"] not in {item["uuid"] for item in refreshed.body}


async def test_list_cache_distinguishes_sort_and_page(movies, make_get_request):
    first = await make_get_request(FILMS, {"page_size": 1})
    second = await make_get_request(FILMS, {"page_size": 1, "page_number": 2})
    ascending = await make_get_request(FILMS, {"page_size": 1, "sort": "imdb_rating"})
    larger = await make_get_request(FILMS, {"page_size": 2})

    assert all(
        response.status == 200 for response in (first, second, ascending, larger)
    )
    assert first.body[0]["title"] == "Star Adventure"
    assert second.body[0]["title"] == "Star Odyssey"
    assert ascending.body[0]["title"] == "Ocean"
    assert len(larger.body) == 2


async def test_empty_list_is_cached(es_write_data, clear_cache, make_get_request):
    empty = await make_get_request(FILMS)
    await es_write_data([{"id": UNKNOWN_ID, "title": "New film"}])
    cached = await make_get_request(FILMS)
    await clear_cache()
    refreshed = await make_get_request(FILMS)

    assert empty.status == cached.status == refreshed.status == 200
    assert empty.body == cached.body == []
    assert len(refreshed.body) == 1


@pytest.mark.parametrize("invalid_data", ["not-json", '{"id": "broken"}'])
async def test_corrupt_detail_cache_falls_back_to_storage(
    movies, redis_client, make_get_request, invalid_data
):
    film = movies[0]
    await redis_client.set(f"films:detail:{film['id']}", invalid_data)
    response = await make_get_request(f"{FILMS}/{film['id']}")

    assert response.status == 200
    assert response.body["title"] == "Star Adventure"


@pytest.mark.parametrize("invalid_data", ["not-json", "[{}]"])
async def test_corrupt_list_cache_falls_back_to_storage(
    movies, redis_client, make_get_request, invalid_data
):
    await make_get_request(FILMS)
    keys = [key async for key in redis_client.scan_iter(match="films:list:*")]
    assert len(keys) == 1
    await redis_client.set(keys[0], invalid_data)
    response = await make_get_request(FILMS)

    assert response.status == 200
    assert len(response.body) == 6
    assert response.body[0]["title"] == "Star Adventure"


@pytest.mark.parametrize("path", [FILMS, f"{FILMS}/{UNKNOWN_ID}"])
async def test_missing_index_returns_service_unavailable(
    missing_index, make_get_request, path
):
    response = await make_get_request(path)

    assert response.status == 503
