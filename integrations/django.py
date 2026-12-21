"""Внешний backend и проверка Auth-сессии для существующей Django-админки."""

from functools import lru_cache
from ipaddress import ip_address

from django.conf import settings
from django.contrib.auth import get_user_model, logout
from django.contrib.auth.backends import ModelBackend
from django.http import HttpResponse
from django.utils.deprecation import MiddlewareMixin

from integrations.client import AuthClient, AuthError, request_id


@lru_cache(maxsize=4)
def auth_client(url: str, timeout: float) -> AuthClient:
    """Переиспользовать пул соединений в процессе Django."""
    return AuthClient(url, timeout)


def client() -> AuthClient:
    """Получить клиент с настройками текущего окружения."""
    return auth_client(settings.AUTH_API_URL, settings.AUTH_TIMEOUT)


class AuthBackend(ModelBackend):
    """Проверять пароль в Auth; локально хранить связь и права Django."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        """Допускать в админку только суперпользователей Auth."""
        if request is None or not username or not password:
            return None
        correlation = getattr(request, "auth_request_id", None)
        parent = getattr(request, "auth_traceparent", None)
        address = getattr(request, "auth_client_ip", None)
        try:
            token, expires = client().login(
                username,
                password,
                correlation,
                parent,
                client_ip=address,
            )
            identity = client().user(token, correlation, parent, client_ip=address)
        except AuthError as exc:
            if exc.status in {401, 403, 422}:
                return None
            raise
        if not identity.is_superuser:
            client().revoke(token, correlation, parent, client_ip=address)
            return None
        user, _ = get_user_model().objects.get_or_create(
            username="auth:" + str(identity.id),
        )
        user.email = identity.email
        user.is_staff = True
        user.is_superuser = True
        user.is_active = True
        if user.has_usable_password():
            user.set_unusable_password()
        user.save()
        request.session["auth_access_token"] = token
        request.session["auth_user_id"] = str(identity.id)
        request.session.set_expiry(expires)
        return user


class AuthSessionMiddleware(MiddlewareMixin):
    """Отзыв Auth-сессии действует и для последующих запросов админки."""

    def process_request(self, request):
        """Проверять только административные URL и действующие сессии."""
        if not request.path.startswith("/admin/"):
            return None
        try:
            request.auth_request_id = request_id(
                request.headers.get("X-Request-Id"),
            )
            address = request.META.get("REMOTE_ADDR")
            if settings.AUTH_TRUST_PROXY_HEADERS:
                address = request.headers.get("X-Forwarded-For", address)
            request.auth_client_ip = str(ip_address(address))
        except ValueError:
            return HttpResponse("Invalid request headers", status=400)
        request.auth_traceparent = request.headers.get("traceparent")
        if not request.user.is_authenticated:
            return None
        token = request.session.get("auth_access_token")
        if not token:
            logout(request)
            return None
        if request.method == "POST" and request.path == "/admin/logout/":
            request.integration_auth_token = token
            return None
        try:
            identity = client().user(
                token,
                request.auth_request_id,
                request.auth_traceparent,
                client_ip=request.auth_client_ip,
            )
        except AuthError as exc:
            if exc.status == 401:
                logout(request)
                return None
            return self.process_exception(request, exc)
        if (
            not identity.is_superuser
            or str(identity.id) != request.session.get("auth_user_id")
            or request.user.username != "auth:" + str(identity.id)
        ):
            logout(request)
            return HttpResponse("Permission denied", status=403)
        request.integration_auth_token = token
        return None

    def process_exception(self, request, exception):
        """Обработать отказ Auth при входе без необработанного 500."""
        if isinstance(exception, AuthError):
            response = HttpResponse(
                (
                    "Authentication service unavailable"
                    if exception.status == 503
                    else "Authentication request failed"
                ),
                status=exception.status,
            )
            if exception.retry_after is not None:
                response["Retry-After"] = str(exception.retry_after)
            return response
        return None

    def process_response(self, request, response):
        """Отозвать Auth-сессию без зависимости локального выхода от сети."""
        token = getattr(request, "integration_auth_token", None)
        if token and not request.user.is_authenticated:
            try:
                client().revoke(
                    token,
                    request.auth_request_id,
                    request.auth_traceparent,
                    client_ip=request.auth_client_ip,
                )
            except AuthError:
                pass
        correlation = getattr(request, "auth_request_id", None)
        if correlation:
            response["X-Request-Id"] = correlation
        return response
