"""Существующие маршруты и форма входа с полным диапазоном email Auth."""

from django import forms
from django.contrib import admin
from django.contrib.admin.forms import AdminAuthenticationForm
from django.urls import path

from example.urls import urlpatterns  # noqa: F401
from integrations.film_access import film_dates


urlpatterns = [path("_internal/film-dates", film_dates)] + list(urlpatterns)


class EmailAdminForm(AdminAuthenticationForm):
    """Локальный username хранит UUID; на вход пользователь передаёт email."""

    def __init__(self, *args, **kwargs):
        """Не ограничивать email длиной стандартного Django username."""
        super().__init__(*args, **kwargs)
        self.fields["username"] = forms.EmailField(
            label="Email",
            max_length=254,
            widget=forms.EmailInput(attrs={"autofocus": True}),
        )


admin.site.login_form = EmailAdminForm
