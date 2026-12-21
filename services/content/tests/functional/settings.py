import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    api_url: str = os.getenv("TEST_API_URL", "http://127.0.0.1:18000")
    es_url: str = os.getenv("TEST_ES_URL", "http://127.0.0.1:9200")
    es_index: str = os.getenv("TEST_ES_INDEX", "test_movies")
    redis_host: str = os.getenv("TEST_REDIS_HOST", "127.0.0.1")
    redis_port: int = int(os.getenv("TEST_REDIS_PORT", "6379"))
    redis_db: int = int(os.getenv("TEST_REDIS_DB", "15"))
    wait_timeout: float = float(os.getenv("TEST_WAIT_TIMEOUT", "60"))


settings = Settings()
