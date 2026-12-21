#!/bin/sh
# Never run destructive test fixtures against the local demo.
set -eu
tmp=$(mktemp -d)
project="pbs-test-$(basename "$tmp" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
compose() {
    docker compose --env-file "$tmp/env" -p "$project" -f compose.yaml -f compose.test.yaml "$@"
}
cleanup() {
    if [ "$?" -ne 0 ]; then
        compose ps -a
        compose logs --tail=30 auth content django etl gateway
    fi
    compose down -v --rmi local --remove-orphans
    rm -f "$tmp/env"
    rmdir "$tmp"
}
sh scripts/env.sh > "$tmp/env"
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
compose build
compose up -d --wait --wait-timeout 180 gateway api
compose exec -T auth-db createdb -U postgres auth_test_service
compose run --rm --no-deps -T auth-tests
compose run --rm --no-deps -T content-tests
compose exec -T auth python - < tests/demo.py
