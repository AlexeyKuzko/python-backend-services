from __future__ import annotations

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="",
        case_sensitive=False,
        extra="ignore",
    )

    postgres_host: str = "postgres"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = "theatre"
    postgres_user: str = "postgres"
    postgres_password: SecretStr
    postgres_connect_timeout: int = Field(default=5, gt=0)

    elasticsearch_url: str = "http://elasticsearch:9200"
    elasticsearch_request_timeout: float = Field(default=10, gt=0)

    batch_size: int = Field(default=100, gt=0, le=10_000)
    poll_interval: float = Field(default=1, gt=0)
    state_file: Path = Path("/var/lib/etl/state.json")
    log_level: str = "INFO"

    def postgres_parameters(self) -> dict[str, str | int]:
        return {
            "host": self.postgres_host,
            "port": self.postgres_port,
            "dbname": self.postgres_db,
            "user": self.postgres_user,
            "password": self.postgres_password.get_secret_value(),
            "connect_timeout": self.postgres_connect_timeout,
            "options": "-c search_path=public,content",
        }
