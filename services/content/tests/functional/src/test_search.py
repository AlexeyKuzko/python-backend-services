import pytest

from tests.functional.settings import settings

pytestmark = pytest.mark.asyncio(loop_scope="session")
SEARCH = "/api/v1/films/search"


@pytest.mark.parametrize(
    ("query", "titles"),
    [
        ("star", {"Star Adventure", "Star Odyssey", "Ocean"}),
        ("  STAR  ", {"Star Adventure", "Star Odyssey", "Ocean"}),
        ("Silver Moon", {"Silver Moon"}),
        ("Космический", {"Космический рейс"}),
        ("missingword", set()),
        ("x", set()),
        ("x" * 200, set()),
    ],
)
async def test_search_by_phrase(movies, make_get_request, query, titles):
    response = await make_get_request(SEARCH, {"query": query})

    assert response.status == 200
    assert {item["title"] for item in response.body} == titles
    assert all(set(item) == {"uuid", "title", "imdb_rating"} for item in response.body)


async def test_search_pagination(movies, make_get_request):
    complete = await make_get_request(SEARCH, {"query": "star"})
    pages = [
        await make_get_request(
            SEARCH, {"query": "star", "page_size": 1, "page_number": number}
        )
        for number in (1, 2, 3, 4)
    ]

    assert complete.status == 200
    assert all(response.status == 200 for response in pages)
    assert len(complete.body) == 3
    assert [len(response.body) for response in pages] == [1, 1, 1, 0]
    assert [item["uuid"] for response in pages for item in response.body] == [
        item["uuid"] for item in complete.body
    ]


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"query": ""},
        {"query": "   "},
        {"query": "\t\n"},
        {"query": "x" * 201},
        {"query": "star", "page_size": 0},
        {"query": "star", "page_size": -1},
        {"query": "star", "page_size": 101},
        {"query": "star", "page_size": "text"},
        {"query": "star", "page_size": "1.5"},
        {"query": "star", "page_size": ""},
        {"query": "star", "page_number": 0},
        {"query": "star", "page_number": -1},
        {"query": "star", "page_number": "text"},
        {"query": "star", "page_number": "1.5"},
        {"query": "star", "page_number": ""},
        {"query": "star", "page_size": 100, "page_number": 101},
    ],
)
async def test_search_validation(make_get_request, params):
    response = await make_get_request(SEARCH, params)

    assert response.status == 422


async def test_search_last_allowed_result_window(movies, make_get_request):
    response = await make_get_request(
        SEARCH, {"query": "star", "page_size": 100, "page_number": 100}
    )

    assert response.status == 200
    assert response.body == []


async def test_search_cache(
    movies, es_client, redis_client, clear_cache, make_get_request
):
    params = {"query": "Silver Moon"}
    original = await make_get_request(SEARCH, params)
    await es_client.delete(index=settings.es_index, id=movies[2]["id"], refresh=True)
    cached = await make_get_request(SEARCH, params)
    keys = [key async for key in redis_client.scan_iter(match="films:list:*")]

    assert original.status == cached.status == 200
    assert len(original.body) == 1
    assert cached.body == original.body
    assert len(keys) == 1
    assert 0 < await redis_client.ttl(keys[0]) <= 300

    await clear_cache()
    refreshed = await make_get_request(SEARCH, params)
    assert refreshed.status == 200
    assert refreshed.body == []


async def test_search_cache_distinguishes_queries_and_listing(movies, make_get_request):
    listing = await make_get_request("/api/v1/films")
    star = await make_get_request(SEARCH, {"query": "star"})
    moon = await make_get_request(SEARCH, {"query": "Silver Moon"})

    assert listing.status == star.status == moon.status == 200
    assert len(listing.body) == 6
    assert len(star.body) == 3
    assert [item["title"] for item in moon.body] == ["Silver Moon"]


async def test_empty_search_is_cached(es_write_data, clear_cache, make_get_request):
    params = {"query": "newfilm"}
    empty = await make_get_request(SEARCH, params)
    await es_write_data(
        [{"id": "ffffffff-ffff-ffff-ffff-ffffffffffff", "title": "newfilm"}]
    )
    cached = await make_get_request(SEARCH, params)
    await clear_cache()
    refreshed = await make_get_request(SEARCH, params)

    assert empty.status == cached.status == refreshed.status == 200
    assert empty.body == cached.body == []
    assert len(refreshed.body) == 1


async def test_missing_index_returns_service_unavailable(
    missing_index, make_get_request
):
    response = await make_get_request(SEARCH, {"query": "star"})

    assert response.status == 503
