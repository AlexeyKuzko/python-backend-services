"""Exercise the real ETL, then change a release date with the worker stopped."""

import sys
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

import django
import httpx

from integrations.film_access import public_cutoff

FILMS = "http://gateway:8000/api/v1/films"
INDEX = "http://elasticsearch:9200/movies"
FIRST, HIDDEN, LAST = (UUID(int=i) for i in (11, 12, 13))


def search(client, **params):
    response = client.get(f"{FILMS}/search", params={"query": "Sequoia", **params})
    return [item["uuid"] for item in response.raise_for_status().json()]


def check(client, stage):
    django.setup()
    from movies.models import FilmWork

    today = datetime.now(UTC).date()
    cutoff = public_cutoff(today)
    if stage == "index":
        for key, released in [
            (FIRST, cutoff),
            (HIDDEN, cutoff + timedelta(days=1)),
            (LAST, cutoff),
        ]:
            FilmWork.objects.create(
                id=key, title="Sequoia", creation_date=released, rating=9
            )
        deadline = time.monotonic() + 45
        while search(client) != [str(FIRST), str(LAST)]:
            if time.monotonic() >= deadline:
                raise AssertionError("Expected two public films after indexing")
            time.sleep(0.5)
        source = (
            client.get(f"{INDEX}/_doc/{HIDDEN}").raise_for_status().json()["_source"]
        )
        assert source["creation_date"] == (cutoff + timedelta(days=1)).isoformat()
        assert search(client, page_size=1, page_number=2) == [str(LAST)]
        assert client.get(f"{FILMS}/{FIRST}").status_code == 200
        print(
            "Django -> ETL -> Elasticsearch -> API: date cutoff and pagination passed"
        )
    elif stage == "stale":
        film = FilmWork.objects.get(pk=FIRST)
        film.creation_date = today
        film.save()
        source = (
            client.get(f"{INDEX}/_doc/{FIRST}").raise_for_status().json()["_source"]
        )
        assert source["creation_date"] == cutoff.isoformat()
        assert search(client) == [str(LAST)]
        listed = client.get(FILMS).raise_for_status().json()
        assert str(FIRST) not in {item["uuid"] for item in listed}
        assert client.get(f"{FILMS}/{FIRST}").status_code == 401
        print("Stale index: newly restricted film hidden from list, search and detail")
    else:
        raise ValueError(stage)


if __name__ == "__main__":
    with httpx.Client(timeout=10, trust_env=False) as client:
        check(client, sys.argv[1])
