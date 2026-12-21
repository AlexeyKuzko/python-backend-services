"""Настройки стенда: исходная админка и внешний backend Auth."""

import os

from example import settings as base
from example.settings import *  # noqa: F403


AUTH_API_URL = os.getenv("AUTH_API_URL", "http://127.0.0.1:8001/api/v1")
AUTH_TIMEOUT = float(os.getenv("AUTH_TIMEOUT", "2"))
AUTH_TRUST_PROXY_HEADERS = os.getenv("AUTH_TRUST_PROXY_HEADERS", "0") == "1"
AUTHENTICATION_BACKENDS = ["integrations.django.AuthBackend"]
MIDDLEWARE = list(base.MIDDLEWARE)
MIDDLEWARE.insert(
    MIDDLEWARE.index(
        "django.contrib.auth.middleware.AuthenticationMiddleware",
    )
    + 1,
    "integrations.django.AuthSessionMiddleware",
)
ROOT_URLCONF = "integrations.django_urls"
# Access-токен должен оставаться в серверном хранилище, а не в cookie клиента.
SESSION_ENGINE = "django.contrib.sessions.backends.db"
