import asyncio
from copy import deepcopy

import aiohttp
import pytest
import pytest_asyncio
from elasticsearch import AsyncElasticsearch
from elasticsearch.helpers import async_bulk
from redis.asyncio import Redis

from tests.functional.settings import settings
from tests.functional.testdata.es_mapping import ES_MAPPING
from tests.functional.testdata.movies import MOVIES
from tests.functional.utils.helpers import HTTPResponse


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def es_client():
    if not settings.es_index.startswith("test_"):
        pytest.fail("Functional tests may only modify an index prefixed with test_")
    async with AsyncElasticsearch(settings.es_url) as client:
        await client.indices.delete(index=settings.es_index, ignore_unavailable=True)
        await client.indices.create(index=settings.es_index, **ES_MAPPING)
        try:
            yield client
        finally:
            await client.indices.delete(
                index=settings.es_index, ignore_unavailable=True
            )


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def redis_client():
    if settings.redis_db != 15:
        pytest.fail("Functional tests use the dedicated Redis database 15")
    async with Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        db=settings.redis_db,
    ) as client:
        yield client


@pytest.fixture
def clear_cache(redis_client):
    async def clear():
        keys = [key async for key in redis_client.scan_iter(match="films:*")]
        if keys:
            await redis_client.delete(*keys)

    return clear


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def clean_cache(clear_cache):
    await clear_cache()
    try:
        yield
    finally:
        await clear_cache()


@pytest_asyncio.fixture(loop_scope="session")
async def es_write_data(es_client):
    inserted_ids = set()

    async def write(documents):
        inserted_ids.update(document["id"] for document in documents)
        await async_bulk(
            es_client,
            [
                {
                    "_index": settings.es_index,
                    "_id": document["id"],
                    "_source": document,
                }
                for document in documents
            ],
            refresh=True,
        )

    try:
        yield write
    finally:
        if inserted_ids:
            await async_bulk(
                es_client,
                [
                    {"_op_type": "delete", "_index": settings.es_index, "_id": film_id}
                    for film_id in inserted_ids
                ],
                refresh=True,
                ignore_status=(404,),
            )


@pytest_asyncio.fixture(loop_scope="session")
async def movies(es_write_data):
    documents = deepcopy(MOVIES)
    await es_write_data(documents)
    return documents


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def http_session():
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        deadline = asyncio.get_running_loop().time() + settings.wait_timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                async with session.get(
                    f"{settings.api_url}/api/openapi.json"
                ) as response:
                    if response.status == 200:
                        break
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass
            await asyncio.sleep(0.5)
        else:
            pytest.fail("API did not become ready before the timeout")
        yield session


@pytest.fixture
def make_get_request(http_session):
    async def get(path, params=None):
        async with http_session.get(
            f"{settings.api_url}{path}", params=params
        ) as response:
            return HTTPResponse(
                status=response.status,
                body=await response.json(),
                headers=dict(response.headers),
            )

    return get


@pytest_asyncio.fixture(loop_scope="session")
async def missing_index(es_client):
    await es_client.indices.delete(index=settings.es_index)
    try:
        yield
    finally:
        await es_client.indices.create(index=settings.es_index, **ES_MAPPING)
