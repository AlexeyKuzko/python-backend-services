.PHONY: demo check test down
.env:
	@umask 077; sh scripts/env.sh > .env.tmp && mv .env.tmp .env

demo: .env
	docker compose up -d --build --wait --wait-timeout 180
	@echo "Auth http://localhost:18001/docs  |  Films http://localhost:18000/api/openapi  |  Admin http://localhost:18080/admin/"

check:
	docker compose exec -T auth python - < tests/demo.py

test:
	bash scripts/test.sh

down:
	docker compose down
