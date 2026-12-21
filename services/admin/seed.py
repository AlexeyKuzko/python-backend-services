"""Migrate the demo catalogue and keep both fixture UUIDs stable."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import django
from django.core.management import call_command
from django.db import connection, transaction


def prepare() -> None:
    django.setup()
    from movies.models import FilmWork

    with connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA IF NOT EXISTS content")
    call_command("migrate", interactive=False)
    today = datetime.now(UTC).date()
    with transaction.atomic():
        for number, title, age, rating in [
            (1, "Demo: Night Train", 5 * 365, 7.2),
            (2, "Demo: First Light", 0, 8.8),
        ]:
            FilmWork.objects.update_or_create(
                id=UUID(int=number),
                defaults=dict(
                    title=title,
                    creation_date=today - timedelta(days=age),
                    rating=rating,
                    description="Synthetic demo film",
                ),
            )


if __name__ == "__main__":
    prepare()
