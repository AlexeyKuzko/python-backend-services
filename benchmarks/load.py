"""Fixed work per Locust user. Report each endpoint separately, without login time."""

import os
import time
from uuid import UUID

from locust import HttpUser
from locust.env import Environment
import gevent
import redis
import requests


class Visitor(HttpUser):
    host = "http://gateway:8000"


def measure(label, url, expected, headers=None):
    def worker(user, start, count):
        for i in range(start, start + count):
            path = url.format(id=film(i))
            with user.client.get(
                path, name=label, headers=headers, timeout=10, catch_response=True
            ) as r:
                if r.status_code != 200:
                    r.failure(f"Unexpected status {r.status_code}")
                else:
                    data = r.json()
                    ids = [
                        row["uuid"]
                        for row in (data if isinstance(data, list) else [data])
                    ]
                    if ids != expected(i):
                        r.failure("Unexpected film IDs or order")

    # Warm up connections, code paths and the index, using separate IDs for details.
    for n in (5, 60):
        env.stats.reset_all()
        start = time.perf_counter()
        jobs = [
            gevent.spawn(worker, user, k * n + (500 if n == 5 else 0), n)
            for k, user in enumerate(users)
        ]
        gevent.joinall(jobs, raise_error=True)
        elapsed = time.perf_counter() - start
        stats = env.stats.total
        assert stats.num_requests == n * len(users) and not stats.num_failures, (
            stats.num_requests,
            [str(e) for e in env.stats.errors.values()],
        )
    print(
        f"{trial},{label},{stats.num_requests},{stats.num_failures},"
        f"{elapsed:.4f},{stats.num_requests / elapsed:.2f},{stats.get_response_time_percentile(0.95)}"
    )


def film(i):
    return str(UUID(int=1000 + i))


def page(number):
    return [film(i * 2) for i in range(20 * (number - 1), 20 * number)]


if __name__ == "__main__":
    for _ in range(120):
        if (
            requests.get("http://elasticsearch:9200/movies/_count", timeout=3).json()[
                "count"
            ]
            == 2002
        ):
            break
        time.sleep(1)
    else:
        raise RuntimeError("ETL did not index all fixtures")

    token = requests.post(
        "http://gateway:8001/api/v1/auth/login",
        timeout=5,
        json={
            "email": "admin@example.com",
            "password": os.environ["DEMO_ADMIN_PASSWORD"],
        },
    ).json()["access_token"]
    headers = {"Authorization": "Bearer " + token}
    cache = redis.Redis(host="redis", db=1)
    env = Environment()
    env.create_local_runner()
    users = [Visitor(env) for _ in range(4)]
    print("trial,case,requests,errors,seconds,rps,p95_ms")
    for trial in range(1, 4):
        measure("list", "/api/v1/films?page_size=20", lambda _: page(1))
        for number in (1, 10):
            measure(
                f"search-{number}",
                f"/api/v1/films/search?query=Orbit&page_size=20&page_number={number}",
                lambda _: page(number),
            )
        keys = [f"films:detail:{film(i)}" for i in range(240)]
        cache.delete(*keys)
        for state in ("cold", "warm"):
            url = "/api/v1/films/{id}"
            measure("detail-" + state, url, lambda i: [film(i)], headers)
            assert cache.exists(*keys) == len(keys)
