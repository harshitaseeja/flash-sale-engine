# flash-sale-engine

Project 1 of `learn-backend`: a flash-sale and dynamic queueing engine for limited-inventory drops.

**Goal:** absorb sudden traffic spikes (concert tickets, flash deals) without crashing the
database or overselling.

## Status

**M0 done (2026-12-06):** a naive read-then-write inventory adapter, proven to oversell under load.
See [docs/experiments/m0-naive-oversell.md](docs/experiments/m0-naive-oversell.md). Next: M1, making
it correct inside Postgres and measuring the cost.

## Run it

```bash
uv sync                                   # Python 3.14 + dependencies
uv run pytest                             # unit + integration tests (integration needs Docker)
uv run ruff check . && uv run mypy && uv run lint-imports
docker compose up -d                      # Postgres 18
FLASHSALE_DATABASE_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale \
  uv run alembic upgrade head
uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4
loadtest/run_m0.sh my-run 500 5s 100      # k6 in Docker: TAG RATE DURATION STOCK
```

## Docs

- [Problem framing and open decisions](docs/00-problem-framing.md)
- [Architecture decision records](docs/adr/)
- [Case studies](docs/case-studies/)
- [Experiments](docs/experiments/)
- [Learnings log](docs/learnings.md)
