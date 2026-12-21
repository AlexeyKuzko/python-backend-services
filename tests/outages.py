"""Check service behaviour after Compose stops each dependency."""

import sys
from uuid import UUID

import httpx

FILMS = "http://gateway:8000/api/v1/films"


def check(client, stopped):
    response = client.get(FILMS + "/search?query=Demo")
    if stopped == "elasticsearch":
        assert response.status_code == 503, response.status_code
        assert response.json() == {"detail": "Film storage unavailable"}
        return

    assert [film["uuid"] for film in response.raise_for_status().json()] == [
        str(UUID(int=1))
    ]
    protected = client.get(FILMS, headers={"Authorization": "Bearer example"})
    assert protected.status_code == 503, protected.status_code
    assert protected.json()["error"]["code"] == "auth_unavailable"
    if stopped == "redis":
        # The test API uses the cache without requiring a live Auth session.
        key = str(UUID(int=42))
        doc = {"id": key, "title": "No cache", "imdb_rating": 8.0}
        client.put(
            f"http://elasticsearch:9200/test_movies/_doc/{key}?refresh=true", json=doc
        ).raise_for_status()
        film = client.get(f"http://api:8000/api/v1/films/{key}").raise_for_status()
        assert film.json()["title"] == doc["title"]


if __name__ == "__main__":
    with httpx.Client(timeout=12, trust_env=False) as client:
        check(client, sys.argv[1])
        print(f"Degradation checks passed with {sys.argv[1]} stopped")
