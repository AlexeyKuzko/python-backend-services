# Search performance

[English README](../README.md) · [Русская версия](../README.ru.md) · [Locust driver](../benchmarks/load.py)

On page 10 of a public search, median throughput rose **3.71×** and median p95 fell **80.5%**. The final version sent only the requested page to Django for verification. The first attempt improved deep pagination but made the first page slower.

## Results

Each number is the median of three runs for that scenario. p95 is the median of the three Locust p95 values, in milliseconds. RPS is the number of completed requests divided by elapsed time. Error rates include unexpected status codes and incorrect film IDs or ordering.

| Scenario | Before RPS | After RPS | Before p95 | After p95 | Errors before / after |
| --- | ---: | ---: | ---: | ---: | ---: |
| Public list, page 1 | 104.09 | 136.44 | 67 ms | 37 ms | 0% / 0% |
| Public search, page 1 | 111.74 | 131.92 | 65 ms | 41 ms | 0% / 0% |
| Public search, page 10 | 37.53 | 139.34 | 200 ms | 39 ms | 0% / 0% |
| Film detail, Redis miss | 189.60 | 210.71 | 31 ms | 26 ms | 0% / 0% |
| Film detail, Redis hit | 240.97 | 273.12 | 26 ms | 19 ms | 0% / 0% |

Raw measurements for each checkout are available as CSV. All 3,600 measured requests per checkout passed.

| Version | Code | Results | Page 1 search RPS / p95 | Page 10 search RPS / p95 |
| --- | --- | --- | ---: | ---: |
| Original | [ea66baf](https://github.com/AlexeyKuzko/python-backend-services/commit/ea66baf0c3cda55d44b83cc0d02a3fdc7f69d76a) | [before.csv](../benchmarks/results/before.csv) | 111.74 / 65 ms | 37.53 / 200 ms |
| Index filter alone | [b38bdfe](https://github.com/AlexeyKuzko/python-backend-services/commit/b38bdfe0ea8f7a1f78e7766ae94c83f904273115) | [filter-only.csv](../benchmarks/results/filter-only.csv) | 61.26 / 73 ms | 64.94 / 77 ms |
| Index filter and short-lived catalogue connections | [42ef806](https://github.com/AlexeyKuzko/python-backend-services/commit/42ef8061e8e7b354c87a75881b60e490451e1aa1) | [after.csv](../benchmarks/results/after.csv) | 131.92 / 41 ms | 139.34 / 39 ms |

## What changed

1. The original API opened an Elasticsearch point-in-time snapshot. It fetched 100 hits at a time, asked Django for their dates and counted public results from the start. Reaching page 10 in the benchmark required four batches.
2. ETL now indexes `creation_date`. Elasticsearch applies a `bool.filter` range before pagination. The API verifies only the 20 returned IDs against Django. If an editor makes a film restricted while the index still lists it as public, the API removes it from the response. The page can be short until the next ETL update.
3. Smaller responses exposed a latency problem in the local development setup. A separate probe from Content made 25 sequential HTTP requests per combination to Django's internal date endpoint. For 20 distinct IDs (1,091 bytes), median time was 48.9 ms with keep-alive and 8.6 ms with `Connection: close`. For 100 IDs (5,411 bytes), it was 8.4 and 9.5 ms respectively. The final change scopes the header to that internal client. Recheck this trade-off with a different HTTP server or network.

The detail endpoint is a control. Its authenticated read path did not change. Cold-cache p95 varied from 18 to 120 ms in the final trials, so the smaller differences on detail reads should be interpreted cautiously.

## Workload

- Apple M1, 8 GB RAM, macOS 27.2.1. Docker Engine 29.9.2, Compose 5.6.1, Linux arm64, 8 CPUs and 3.82 GiB allocated to Docker. One isolated stack at a time, including the load generator.
- One Content worker, Django development server, PostgreSQL 16, Elasticsearch 8.13.2 with a 512 MiB heap, Redis 7.2 and Nginx 1.28. Tracing disabled.
- Two demo films and 2,000 synthetic `Orbit` films with alternating public and restricted dates, equal ratings and deterministic IDs. Each run waits for all 2,002 documents. Public requests use 20 results per page and search for `Orbit`.
- Locust 2.48.0, four concurrent HTTP users, no think time. Each of three rounds runs the five cases in table order. Each case excludes 20 warm-up requests and measures 240 requests. Locust rounds its latency histogram buckets.
- Detail reads use one authenticated administrator. Login is outside the measurement. The driver evicts 240 distinct detail keys, reads each film once, verifies all 240 keys exist in Redis, then repeats the reads. Only the benchmark raises the Auth request quota.
- These short, sequential trials measure a local workload. Host load, shared CPU, index size and cache state limit how far the results generalize. They do not establish production capacity.

## Reproduce

Run the same driver from the repository root for every version. The optional argument selects the application checkout. The runner creates its own credentials, network and volumes, then tears them down. Leave the demo stopped on a small machine.

```sh
git worktree add --detach ../pbs-before ea66baf
git worktree add --detach ../pbs-after 42ef806
sh benchmarks/run.sh ../pbs-before > before.csv
sh benchmarks/run.sh ../pbs-after > after.csv
git worktree remove ../pbs-before
git worktree remove ../pbs-after
```

For the current working tree, run `sh benchmarks/run.sh`. To measure the intermediate version, use `b38bdfe` as the application revision. Keep the driver fixed across comparisons.
