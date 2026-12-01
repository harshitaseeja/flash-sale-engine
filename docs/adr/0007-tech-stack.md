# 0007. Tech stack

- **Status:** Proposed
- **Date:** 2026-11-29
- **Deciders:** Harshit, Claude

## Context

The language is Python (CLAUDE.md). The workload is I/O-bound: Postgres, Redis, and a slow
payment gateway. It has huge numbers of cheap, concurrent requests (status polls) and a small
number of correctness-critical writes. We need to *see* the SQL we run, because M0 and M1 are
about locking behaviour. Local machine: Python 3.13, uv, and Docker are available.

## Decision drivers

- Concurrency for I/O-heavy workloads
- Explicit control over SQL and transactions
- Ports and adapters friendly (ADR-0006): the framework stays at the edges
- Boring and well documented, except where learning is the point

## Decisions and the alternatives behind them

### 1. Concurrency model: **async (asyncio)**
- **Alternatives:**
  - Sync with threads (Django or Flask under gunicorn)
  - Gevent
- **Why async:**
  - Thousands of concurrent status polls and requests waiting on the payment gateway are pure I/O waiting
  - One event loop handles them far more cheaply than one thread per request
- **Accepted risk:** one blocking call (a sync library, CPU-heavy work) stalls *every* request on that worker. We'll enable asyncio debug mode in development to catch slow callbacks.

### 2. Web framework: **FastAPI** (served by uvicorn)
- **Alternatives:**
  - Litestar: excellent, but a smaller ecosystem
  - Django with Ninja: its ORM and admin pull against ADR-0006, and its async support is partial
  - Flask: sync-first
- **Why FastAPI:**
  - Async-native
  - Pydantic validation at the HTTP edge
  - Huge ecosystem and documentation
  - Thin enough to stay inside `adapters/http`

### 3. Database: **PostgreSQL 18**, in Docker
- Pinned in Docker Compose. This is separate from the local Homebrew PostgreSQL 15, so everyone gets the same version.
- **Alternative:** MySQL. Shopify's case study is MySQL, but `SKIP LOCKED`, MVCC and our research notes all apply to Postgres too, and Postgres is the more common default.

### 4. Database access: **SQLAlchemy 2.0 Core (async, asyncpg driver)** plus **Alembic** migrations
- **Alternatives:**
  - The SQLAlchemy ORM: it hides queries, flushes implicitly, and its identity map can surprise us during lock experiments
  - Raw asyncpg: the fastest option, but it has no query composition and no migration story
  - SQLModel or Tortoise: they couple domain models to tables, which violates ADR-0006
- **Why Core:**
  - The SQL we write is the SQL that runs
  - Transactions and `FOR UPDATE` / `SKIP LOCKED` are explicit
  - Repositories map rows to domain objects by hand

### 5. Redis: **Redis 8, in Docker**, via the `redis` (redis-py asyncio) client
- **Alternatives:**
  - Valkey (a BSD-licensed fork that is nearly API-identical): a fine swap if licensing ever matters
  - KeyDB
- Used from M2 and M3 onwards. Lua scripts are loaded with `SCRIPT LOAD` and called with `EVALSHA`.

### 6. Domain modelling: **standard-library `dataclasses`** in the domain, and **Pydantic v2** only at the HTTP edge
- **Why:** the domain stays free of dependencies, as ADR-0006 requires. Validation of untrusted input happens at the boundary.

### 7. Testing: **pytest**, **pytest-asyncio**, **testcontainers** (real Postgres and Redis), and **Hypothesis**
- Concurrency bugs don't show up against mocks or SQLite, so integration tests run against real containers.
- Hypothesis provides property-based tests. For example, it will generate random sequences of operations against `StockPool` and `Reservation` and check that `available + held + sold = total` always holds.

### 8. Load testing: **Locust**, written in Python
- **Alternative:** k6 (JavaScript), which generates far more load per machine.
- We start with Locust to stay in Python. If it can't produce enough load from one laptop, switching the *load generator* (not the product) gets its own small ADR.

### 9. Tooling
- **uv**: dependencies and virtual environments
- **ruff**: linting and formatting
- **mypy --strict**: type checking
- **import-linter**: enforces the ADR-0006 boundary contracts
- **Docker Compose**: the local stack

### 10. Observability (comes in at M6)
- **structlog**: structured, JSON-formatted logs
- **OpenTelemetry**: tracing
- **Prometheus** histograms, viewed in **Grafana**. Histograms are the right way to get p99s (see learnings.md).

## Consequences

- **Good:**
  - Every choice keeps the framework at the edge
  - The SQL and the locks are visible
  - Tests exercise real concurrency
- **Bad / accepted risk:**
  - Async footguns
  - Hand-written row mapping
  - Locust's ceiling on load generation
- **Revisit when:** profiling shows Python itself, rather than I/O, is the bottleneck on a hot path. That would be the "hard blocker" in CLAUDE.md, and it would need evidence.
