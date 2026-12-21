"""Настройки подключения из переменных окружения."""

from urllib.parse import urlsplit

from pydantic import (
    Field,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """Обязательные настройки PostgreSQL."""

    model_config = SettingsConfigDict(hide_input_in_errors=True)
    database_url: PostgresDsn = Field(repr=False)

    @field_validator("database_url")
    @classmethod
    def require_asyncpg(cls, value: PostgresDsn) -> PostgresDsn:
        """Разрешить только используемый асинхронный драйвер."""
        if value.scheme != "postgresql+asyncpg":
            raise ValueError("Используйте postgresql+asyncpg")
        return value


class Settings(DatabaseSettings):
    """Подключения приложения и параметры подписи access-токенов."""

    redis_url: RedisDsn = Field(repr=False)
    jwt_secret: SecretStr = Field(repr=False)
    jwt_issuer: str = Field(default="auth", min_length=1)
    jwt_audience: str = Field(default="cinema", min_length=1)
    login_account_limit: int = Field(default=10, ge=1)
    login_ip_limit: int = Field(default=100, ge=1)
    login_window_seconds: int = Field(default=300, ge=1)
    registration_account_limit: int = Field(default=5, ge=1)
    registration_ip_limit: int = Field(default=20, ge=1)
    registration_window_seconds: int = Field(default=3600, ge=1)
    request_user_limit: int = Field(default=20, ge=1)
    request_ip_limit: int = Field(default=100, ge=1)
    request_window_seconds: int = Field(default=60, ge=1)
    yandex_client_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        repr=False,
    )
    yandex_client_secret: SecretStr | None = Field(
        default=None,
        repr=False,
        min_length=1,
    )
    yandex_redirect_uri: str | None = Field(default=None, repr=False)
    otel_exporter_otlp_traces_endpoint: str | None = Field(
        default=None,
        repr=False,
    )
    otel_service_name: str = Field(default="auth", min_length=1, max_length=64)
    otel_traces_sample_ratio: float = Field(default=1.0, ge=0, le=1)

    @field_validator(
        "yandex_client_id", "yandex_client_secret", "yandex_redirect_uri", mode="before"
    )
    @classmethod
    def empty_oauth_setting(cls, value):
        """Пустое необязательное окружение оставляет OAuth выключенным."""
        return None if value == "" else value

    @field_validator("yandex_redirect_uri")
    @classmethod
    def require_callback_uri(cls, value):
        """Разрешить HTTPS callback; HTTP использовать только локально."""
        if value is None:
            return None
        try:
            parsed = urlsplit(value)
            valid = (
                parsed.hostname
                and not parsed.username
                and not parsed.password
                and not parsed.query
                and not parsed.fragment
                and not any(char.isspace() for char in value)
                and parsed.path == "/api/v1/auth/yandex/callback"
                and (parsed.port is None or parsed.port > 0)
                and (
                    parsed.scheme == "https"
                    or (
                        parsed.scheme == "http"
                        and parsed.hostname
                        in {
                            "localhost",
                            "127.0.0.1",
                            "::1",
                        }
                    )
                )
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Некорректный Yandex redirect URI")
        return value

    @model_validator(mode="after")
    def require_complete_oauth_settings(self):
        """Настраивать Yandex только полным набором параметров."""
        configured = [
            value is not None
            for value in (
                self.yandex_client_id,
                self.yandex_client_secret,
                self.yandex_redirect_uri,
            )
        ]
        if any(configured) and not all(configured):
            raise ValueError("Задайте все три параметра Yandex OAuth")
        return self

    @field_validator("otel_exporter_otlp_traces_endpoint")
    @classmethod
    def require_otlp_endpoint(cls, value):
        """Принимать HTTP-адрес коллектора без встроенных секретов."""
        if value is None:
            return None
        try:
            parsed = urlsplit(value)
            port = parsed.port
            valid = (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and not parsed.username
                and not parsed.password
                and not parsed.query
                and not parsed.fragment
                and (port is None or port > 0)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Некорректный OTLP endpoint")
        return value

    @field_validator("jwt_secret")
    @classmethod
    def require_signing_key_length(cls, value: SecretStr) -> SecretStr:
        """Отклонить ключ короче 32 байт; случайность обеспечивает оператор."""
        if len(value.get_secret_value().encode("utf-8")) < 32:
            raise ValueError("Ключ JWT должен содержать не менее 32 байт")
        return value
