#!/usr/bin/env bash
# Never run destructive test fixtures against the local demo.
set -euo pipefail
tmp=$(mktemp -d)
project="pbs-test-$(basename "$tmp" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
compose() {
    docker compose --env-file "$tmp/env" -p "$project" -f compose.yaml -f compose.test.yaml "$@"
}
cleanup() {
    if [ "$?" -ne 0 ]; then
        compose ps -a
        compose logs --tail=30 api auth content django etl gateway
    fi
    compose down -v --rmi local --remove-orphans
    rm -f "$tmp/env" "$tmp/auth" "$tmp/content" "$tmp/etl"
    rmdir "$tmp"
}
sh scripts/env.sh > "$tmp/env"
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
compose build
compose up -d --wait --wait-timeout 180 gateway api
compose exec -T auth-db createdb -U postgres auth_test_service
compose run --rm --no-deps -T auth-tests | tee "$tmp/auth"
compose run --rm --no-deps -T content-tests | tee "$tmp/content"
compose exec -T etl python - < tests/test_etl.py 2>&1 | tee "$tmp/etl"
compose exec -T auth python - < tests/demo.py
compose exec -T django python - index < tests/catalogue.py
compose stop etl
compose exec -T django python - stale < tests/catalogue.py

# All destructive checks run in this disposable project, after the normal tests.
compose stop redis
compose exec -T django python - redis < tests/outages.py
compose up -d --wait redis
compose stop auth
compose exec -T django python - auth < tests/outages.py
compose stop elasticsearch
compose exec -T django python - elasticsearch < tests/outages.py

# Ask coverage.py in the API process to save a snapshot before teardown.
compose exec -T api sh -ec '
    kill -USR1 1
    for i in 1 2 3 4 5; do
        [ -s .coverage ] && break
        sleep 1
    done
    coverage report
' | tee -a "$tmp/content"

if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    {
        echo '### Tests and statement coverage'
        echo '| Service | Tests passed | Statements | Missed | Covered |'
        echo '| --- | ---: | ---: | ---: | ---: |'
        for service in auth content; do
            awk -v name="$service" '
                /^TOTAL / {stats = $2 " | " $3 " | " $4}
                /^[0-9]+ passed/ {passed = $1}
                END {print "| " name " | " passed " | " stats " |"}
            ' "$tmp/$service"
        done
        awk '/^Ran [0-9]+ tests/ {print "| etl | " $2 " | — | — | — |"}' "$tmp/etl"
        echo
        echo 'Integration checks passed for catalogue sync, stale dates, access revocation, cache isolation and outages of Redis, Auth and Elasticsearch.'
    } >> "$GITHUB_STEP_SUMMARY"
fi
