import logging

from fastapi import Depends
from redis.asyncio import Redis
from redis.exceptions import ConnectionError, TimeoutError

from services.interfaces import Cache

logger = logging.getLogger(__name__)

redis: Redis | None = None


async def get_redis() -> Redis:
    return redis


class RedisCache:
    def __init__(self, client: Redis):
        self.client = client

    async def get(self, key: str) -> bytes | None:
        try:
            return await self.client.get(key)
        except (ConnectionError, TimeoutError):
            logger.warning("Redis cache read failed", exc_info=True)
            return None

    async def set(self, key: str, data: str, ttl: int) -> None:
        try:
            await self.client.set(key, data, ex=ttl)
        except (ConnectionError, TimeoutError):
            logger.warning("Redis cache write failed", exc_info=True)


def get_cache(client: Redis = Depends(get_redis)) -> Cache:
    return RedisCache(client)
