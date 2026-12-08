# flash-sale-engine

Project 1 of `learn-backend`: a flash-sale and dynamic queueing engine for limited-inventory drops.

**Goal:** absorb sudden traffic spikes (concert tickets, flash deals) without crashing the
database or overselling.

## Status

**Project complete (2026-12-08):** M0–M8 are done, built and validated on one laptop at zero spend. M8 replaced the paid cloud run with local emulation (commit latency, CPU isolation, a CDN stand-in, database failover, an overnight soak). Results: [m8-local-validation.md](docs/experiments/m8-local-validation.md). Retrospective, with what changes at 10× and 100×: [05-retrospective.md](docs/05-retrospective.md). Decisions: the [ADRs](docs/adr/) and the [decision log](docs/decision-log.md). Next: the showcase site.

**History, M1 (2026-12-06):** three correct inventory adapters (guarded UPDATE, row locks, isolation
+ retry), all with 0 oversell, compared on throughput. The guarded single-statement UPDATE wins
([ADR-0011](docs/adr/0011-guarded-single-statement-updates-for-postgres-inventory.md), proposed).
See [M0](docs/experiments/m0-naive-oversell.md) and
[M1](docs/experiments/m1-correct-in-postgres.md). Next: M2, choosing the inventory store.

## Run it

```bash
uv sync                                   # Python 3.14 + dependencies
uv run pytest                             # unit + integration tests (integration needs Docker)
uv run ruff check . && uv run mypy && uv run lint-imports
docker compose up -d                      # Postgres 18
FLASHSALE_DATABASE_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale \
  uv run alembic upgrade head
FLASHSALE_INVENTORY_ADAPTER=guarded uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4
loadtest/run_holds.sh my-run 500 5s 100    # k6 in Docker: TAG RATE DURATION STOCK
loadtest/m1_matrix.sh && loadtest/pgbench/run.sh   # the full M1 experiment
```

## Docs

- [Problem framing and open decisions](docs/00-problem-framing.md)
- [Roadmap to completion](docs/02-roadmap.md)
- [Architecture decision records](docs/adr/)
- [Case studies](docs/case-studies/)
- [Experiments](docs/experiments/)
- [Learnings log](docs/learnings.md)
