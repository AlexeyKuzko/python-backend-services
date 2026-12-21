"""Корреляция HTTP-запросов и экспорт безопасных спанов в Jaeger через OTLP."""

import json
import logging
import re
import sys
import time
from uuid import uuid4

from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
    OTLPSpanExporter,
)
from opentelemetry.sdk.resources import Resource, SERVICE_NAME
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import compile_path

from auth_service.errors import Error, ErrorResponse
from auth_service.settings import Settings


logger = logging.getLogger("auth.requests")


def configure_tracing(settings: Settings) -> TracerProvider:
    """Создать провайдер на приложение, не заменяя глобальный трейсер."""
    if not logger.handlers:
        handler = logging.StreamHandler(sys.__stderr__)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    provider = TracerProvider(
        resource=Resource({SERVICE_NAME: settings.otel_service_name}),
        sampler=ParentBased(
            TraceIdRatioBased(
                settings.otel_traces_sample_ratio,
            )
        ),
        shutdown_on_exit=False,
    )
    if settings.otel_exporter_otlp_traces_endpoint:
        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(
                    endpoint=settings.otel_exporter_otlp_traces_endpoint,
                    timeout=1,
                ),
                schedule_delay_millis=1000,
            )
        )
    return provider


class RequestTracingMiddleware:
    """Проверять Request ID до побочных эффектов; не сохранять секреты."""

    def __init__(self, app, tracer, get_schema):
        """Использовать полный шаблон маршрута из публичной схемы FastAPI."""
        self.app = app
        self.tracer = tracer
        self.routes = [(compile_path(path)[0], path) for path in get_schema()["paths"]]

    async def __call__(self, scope, receive, send):
        """Записать HTTP-спан, безопасный журнал и заголовок ответа."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        values = headers.getlist("x-request-id")
        valid = len(values) == 1 and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", values[0])
        correlation = values[0] if valid else str(uuid4())
        scope.setdefault("state", {})["request_id"] = correlation
        context = TraceContextTextMapPropagator().extract(
            {"traceparent": headers.get("traceparent", "")},
        )
        started = time.monotonic()
        status = 500
        route = next(
            (path for pattern, path in self.routes if pattern.match(scope["path"])),
            "unmatched",
        )

        async def correlated_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = dict(message)
                message["headers"] = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"x-request-id"
                ] + [(b"x-request-id", correlation.encode("ascii"))]
            await send(message)

        with self.tracer.start_as_current_span(
            "HTTP " + scope["method"],
            context=context,
            kind=SpanKind.SERVER,
            record_exception=False,
            set_status_on_exception=False,
            attributes={
                "http.request.method": scope["method"],
                "http.request_id": correlation,
            },
        ) as span:
            try:
                if not valid:
                    code = "request_id_required" if not values else "request_id_invalid"
                    response = JSONResponse(
                        ErrorResponse(
                            error=Error(
                                code=code,
                                message="Требуется корректный X-Request-Id",
                            )
                        ).model_dump(),
                        status_code=400,
                    )
                    await response(scope, receive, correlated_send)
                else:
                    await self.app(scope, receive, correlated_send)
            except Exception as exc:
                span.add_event(
                    "exception",
                    {
                        "exception.type": type(exc).__name__,
                    },
                )
                raise
            finally:
                span.update_name(scope["method"] + " " + route)
                span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", status)
                if status >= 500:
                    span.set_status(Status(StatusCode.ERROR))
                identity = span.get_span_context()
                duration = (time.monotonic() - started) * 1000
                logger.info(
                    json.dumps(
                        {
                            "request_id": correlation,
                            "trace_id": format(identity.trace_id, "032x"),
                            "span_id": format(identity.span_id, "016x"),
                            "method": scope["method"],
                            "route": route,
                            "status": status,
                            "duration_ms": round(duration, 3),
                        }
                    )
                )
