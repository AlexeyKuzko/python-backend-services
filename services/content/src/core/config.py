from logging import config as logging_config

from pydantic_settings import BaseSettings

from core.logger import LOGGING

logging_config.dictConfig(LOGGING)


class Settings(BaseSettings):
    project_name: str = "movies"
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_db: int = 0
    elastic_host: str = "127.0.0.1"
    elastic_port: int = 9200
    elastic_index: str = "movies"


settings = Settings()
