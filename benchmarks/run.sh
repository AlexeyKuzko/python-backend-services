#!/bin/sh
# Run the same driver against the current source tree or a clean older checkout.
set -eu
export BENCH_DIR="$(cd "$(dirname "$0")" && pwd)"
src=${1:-.}
tmp=$(mktemp -d)
project="pbs-bench-$$"
compose() {
    docker compose --env-file "$tmp/env" -p "$project" -f "$src/compose.yaml" -f "$BENCH_DIR/compose.yaml" "$@"
}
sh "$src/scripts/env.sh" > "$tmp/env"
cleanup() {
    compose down -v --rmi local >&2
    rm -f "$tmp/env"
    rmdir "$tmp"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
compose build >&2
compose up -d --wait --wait-timeout 180 gateway >&2
compose exec -T django python - <<'PY'
import django
from datetime import date
from uuid import UUID

django.setup()
from movies.models import FilmWork

FilmWork.objects.bulk_create([
    FilmWork(id=UUID(int=1000 + i), title=f"Orbit {i:04}", rating=9,
             creation_date=date(2010 if i % 2 == 0 else 2099, 1, 1))
    for i in range(2000)
])
PY
compose run -T --no-deps --rm load
