import logging
from http import HTTPStatus

from elasticsearch import AsyncElasticsearch
from fastapi import FastAPI, Request
from fastapi.responses import ORJSONResponse
from redis.asyncio import Redis

from api.v1 import films
from core.config import settings
from db import elastic, redis
from services.interfaces import StorageUnavailable

logger = logging.getLogger(__name__)

app = FastAPI(
    title=settings.project_name,
    description="Информация о фильмах онлайн-кинотеатра.",
    version="1.0.0",
    docs_url="/api/openapi",
    openapi_url="/api/openapi.json",
    default_response_class=ORJSONResponse,
)


@app.exception_handler(StorageUnavailable)
async def storage_unavailable(request: Request, exc: StorageUnavailable):
    logger.error("Film storage unavailable", exc_info=exc)
    return ORJSONResponse(
        status_code=HTTPStatus.SERVICE_UNAVAILABLE,
        content={"detail": "Film storage unavailable"},
    )


@app.on_event("startup")
async def startup():
    redis.redis = Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        db=settings.redis_db,
    )
    elastic.es = AsyncElasticsearch(
        hosts=[f"http://{settings.elastic_host}:{settings.elastic_port}"],
    )


@app.on_event("shutdown")
async def shutdown():
    await redis.redis.aclose()
    await elastic.es.close()


app.include_router(films.router, prefix="/api/v1/films", tags=["films"])
