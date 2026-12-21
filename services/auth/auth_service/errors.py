"""Единый публичный формат ошибок без секретов и трассировок."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.exceptions import ConnectionError, TimeoutError


class ErrorDetail(BaseModel):
    """Безопасное описание ошибки входного поля."""

    loc: list[str | int]
    type: str
    message: str


class Error(BaseModel):
    """Код, сообщение и необязательные детали."""

    code: str
    message: str
    details: list[ErrorDetail] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    """Обёртка ошибки для JSON и OpenAPI."""

    error: Error


class ApiError(Exception):
    """Ошибка, которую разрешено вернуть клиенту."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retry_after: int | None = None,
    ):
        """Сохранить публичные атрибуты ошибки."""
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retry_after = retry_after


def install_handlers(app: FastAPI) -> None:
    """Подключить обработку бизнес-ошибок, валидации и сбоев."""

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        """Передать только явно публичное сообщение."""
        headers = {}
        if exc.status_code == 401:
            headers["WWW-Authenticate"] = "Bearer"
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(
            status_code=exc.status_code,
            headers=headers,
            content=ErrorResponse(
                error=Error(code=exc.code, message=exc.message)
            ).model_dump(),
        )

    @app.exception_handler(ConnectionError)
    @app.exception_handler(TimeoutError)
    async def redis_error_handler(request: Request, exc: Exception):
        """Вернуть безопасный ответ при отказе подключения Redis."""
        return JSONResponse(
            status_code=503,
            content=ErrorResponse(
                error=Error(
                    code="dependency_unavailable",
                    message="Redis недоступен",
                )
            ).model_dump(),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request,
        exc: RequestValidationError,
    ):
        """Исключить исходные значения и контекст валидатора."""
        details = [
            ErrorDetail(
                loc=list(error["loc"]),
                type=error["type"],
                message="Некорректное значение поля",
            )
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content=ErrorResponse(
                error=Error(
                    code="validation_error",
                    message="Некорректный запрос",
                    details=details,
                )
            ).model_dump(),
        )

    @app.exception_handler(Exception)
    async def internal_error_handler(request: Request, exc: Exception):
        """Скрыть внутренние сведения при неожиданном сбое."""
        return JSONResponse(
            status_code=500,
            headers={"X-Request-Id": request.state.request_id},
            content=ErrorResponse(
                error=Error(
                    code="internal_error",
                    message="Внутренняя ошибка сервиса",
                )
            ).model_dump(),
        )
