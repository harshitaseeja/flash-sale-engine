# 0007. Tech stack

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-11-29 (amended 2026-12-06 after checking it against production systems)
- **Deciders:** Harshit, Claude
- **Evidence:** [Stack decisions vs production systems](<../case-studies/reports/Stack decisions vs production systems.md>), which gives each decision below a verdict and sources

## Context

The language is Python (CLAUDE.md). The workload is I/O-bound: Postgres, Redis, and a slow
payment gateway. It has huge numbers of cheap, concurrent requests (status polls) and a small
number of correctness-critical writes. We need to *see* the SQL we run, because M0 and M1 are
about locking behaviour. Local machine: Python, uv, and Docker are available.

Decisions since the first draft add requirements:
- Process roles, a schema per context, and facades that act as if they were remote (ADR-0005)
- Model-based tests against a reference model (ADR-0006)
- Leases checked on the store's clock (ADR-0010)

**What the evidence showed.** None of the reference waiting rooms serves its poll hot path from an
application server. Shopify does it in Nginx/Lua at the load balancer, Cloudflare and SeatGeek at
the edge, and AWS's reference solution through a CDN-cached counter. The stack below is chosen for
the traffic that actually reaches our servers. Keeping polls off those servers is an M3 design question (§11).

## Decision drivers

- Concurrency for I/O-heavy workloads
- Explicit control over SQL and transactions
- Ports and adapters friendly (ADR-0006): the framework stays at the edges
- Boring and well documented, except where learning is the point
- For every simpler choice we keep, write down in advance the measured threshold that would make us switch to the heavier one

## Decisions and the alternatives behind them

### 1. Runtime: **Python 3.14** (the standard build, not free-threaded), with CI also running on 3.15
- 3.14 has been out since October 2025, and every dependency ships 3.14 and 3.15 wheels (checked 2026-12-06).
- **Free-threading** (officially supported but optional since 3.14) doesn't help an I/O-bound asyncio service that scales with processes, and asyncpg marks it as beta.

### 2. Concurrency model: **async (asyncio)**
- **Alternatives:**
  - Sync with threads (Django or Flask under gunicorn)
  - Gevent
- **Why async:** thousands of concurrent polls and requests waiting on the gateway are pure I/O waiting.
- **Accepted risk:** one blocking call (`time.sleep`, a sync client or logger, CPU-heavy JSON or crypto) freezes *every* request on that worker. Defences:
  - an **event-loop-lag metric** with an alert
  - asyncio debug mode in development
  - a lint rule against sync I/O inside `async def`
  - strict timeouts on every Redis, DB and gateway call
  - fail-fast `503`s when a pool is exhausted, instead of queueing

### 3. Web framework: **FastAPI** (served by uvicorn)
- **Alternatives:**
  - Litestar: excellent, but a smaller ecosystem
  - Django with Ninja: its ORM and admin pull against ADR-0006
  - Flask: sync-first
- **Why FastAPI:** async-native, Pydantic validation at the edge, a huge ecosystem, and thin enough to stay inside `adapters/http`.
- **Hot endpoints stay lean.** Poll, join and admit return plain Starlette responses serialised with orjson, skipping FastAPI's response-model validation. Granian is a measured option to replace uvicorn: its maintainers' benchmark shows roughly 2.5x uvicorn's raw throughput. Rough sizing: one worker manages about 4–5k req/s once a request does about 1 ms of real work.

### 4. Database: **PostgreSQL 18**, in Docker
- **Alternative:** MySQL. Shopify's case study is MySQL, but `SKIP LOCKED`, MVCC and our research notes all apply to Postgres too.
- **UUIDv7** ids (built in) for time-ordered keys, which keep index inserts cheap. `hold_id` stays a UUIDv5 derived from the idempotency key (ADR-0010).

### 5. Database access: **SQLAlchemy 2.0 Core (async, asyncpg driver)** plus **Alembic**
- **Alternatives:**
  - The SQLAlchemy ORM: it hides queries, flushes implicitly, and its identity map can surprise us during lock experiments
  - Raw asyncpg: no query composition and no migration story
  - SQLModel or Tortoise: they couple domain models to tables, which violates ADR-0006
- **Why Core:** the SQL we write is the SQL that runs. Reddit's Python-to-Go port of its comments service is a cautionary tale: the old ORM had been quietly optimising queries nobody knew about.

### 6. Connection budget: **PgBouncer 1.26.x in transaction mode**, from M1
Each Postgres connection is a whole OS process, so app workers × pool size quickly exceeds what
Postgres handles well. In transaction mode, many client connections share a few server connections.
- **Prepared statements stay on.** PgBouncer has supported protocol-level prepared statements since 1.21 and enables them by default since 1.24 (`max_prepared_statements = 200`). The asyncpg FAQ's advice to set `statement_cache_size=0` predates that. We keep it only as a documented fallback if "prepared statement does not exist" errors appear. No source tests the cache-on setup at high concurrency, so M1 load-tests it.
- **Run `RECONNECT` on PgBouncer after DDL migrations.** This avoids "cached plan must not change result type" errors.
- **Session features need a direct connection.** `LISTEN/NOTIFY`, session advisory locks and `SET` don't survive transaction pooling. Any process that needs them connects directly or in session mode.
- **What a pooler can't do:** it removes connection count as the limit, but it doesn't help writes queuing on one hot row's lock. That remains Inventory's problem (ADR-0006 depth 2).

### 7. Background work: **no task queue.** Asyncio loops in dedicated process roles, and a polling outbox relay
- **Alternatives:**
  - **Celery:** with a Redis broker, unacknowledged tasks are redelivered after a visibility timeout, and long-running tasks can run "again, and again in a loop" (Celery's own docs). It's a second set of delivery rules on top of ours.
  - **Debezium / CDC:** SeatGeek's 2025 outbox tails the WAL (`pg_logical_emit_message()`, with no outbox table) and rejected polling for latency and database load. SeatGeek also reports significant ongoing effort to run it: connector restarts, WAL disk bloat, and custom transforms.
- **Why polling:** our outbox volume grows with units sold, not with the request spike. 37signals' HEY runs about 20M jobs a day on a Postgres-polling queue (Solid Queue).
- **The sweeper and admission-ticker** are plain asyncio loops in their own process roles (ADR-0005).
- **How the relay must be built** (Postgres-as-queue failure modes, from Microsoft's Azure Postgres team and Brandur):
  - Claim work in batches with `SELECT … LIMIT n FOR UPDATE SKIP LOCKED`, using a handful of relay workers (Microsoft's guideline is under 100).
  - **Delete or partition** sent rows rather than flagging them, and tune autovacuum on the outbox table.
  - Set `idle_in_transaction_session_timeout` and statement timeouts, because long transactions leave dead rows piling up.
  - Wake the relay by timer. `LISTEN/NOTIFY` doesn't work through transaction pooling (§6).
- **Dropping Celery doesn't make redelivery go away; it moves into our code.** Every consumer and handler is idempotent.
- **When to switch to CDC:** any one of the following, sustained under load: p99 age of the oldest unsent row above 5 s, the outbox's dead-tuple ratio staying above 20% after autovacuum, or MultiXact/lock waits showing up in the top wait events. The end state would be SeatGeek's design. (The thresholds are our own starting numbers, to be tuned.)

### 8. Store clocks for leases
These are the implementation rules for ADR-0010's "Inventory's clock is the authority":
- **Postgres:** compare leases with `clock_timestamp()`, never `now()`. `now()` is frozen at transaction start, so a statement that waited on a lock would see a stale time. The check and the change happen in **one conditional statement**.
- **Redis:** the Lua script reads `redis.call('TIME')` itself. That's safe on Redis 7+, which always replicates a script's effects rather than its source. It never trusts a timestamp sent by the app.
- **One store decides each lease.** The store that holds the lease's authoritative record decides its expiry. We never compare timestamps across Redis and Postgres.
- **The opposing position (Kleppmann):** a client can pause and act after its lease expired, and a store's clock can jump. Our `commit` is safe because the check and the write are a single conditional write in the authoritative store, which fences itself. Calls outside the store (the gateway) are protected by idempotency keys instead. We haven't yet read antirez's rebuttal on Redlock.

### 9. Domain modelling: **standard-library `dataclasses`** in the domain, and **Pydantic v2** only at the HTTP edge
- Configuration uses **pydantic-settings**. The gateway is called with **httpx** (async).

### 10. Testing
- **pytest**, **pytest-asyncio**, and **testcontainers** with real Postgres and Redis. Concurrency bugs don't show up against mocks or SQLite.
- **Hypothesis stateful testing** (`RuleBasedStateMachine`) for ADR-0006's model-based tests:
  - an injectable clock with an `advance_time` rule, instead of sleeping
  - adapter state reset (truncate tables, `FLUSHDB`) in `@initialize`
  - the same `StockPool` model reused as the in-memory adapter

  AWS S3's ShardStore uses this pattern and credits it with keeping 16 issues out of production.
- **Linearizability checks for concurrency.** End-state stress tests ("sold ≤ total") catch gross overselling but miss wrong individual results. During parallel stress runs we record `(client, op, args, invoke_ts, return_ts, result)` and check that the history can be explained by *some* one-at-a-time order of `StockPool` operations. We'll use a small Python checker, or export histories to Porcupine (the checker etcd uses). This is how ShardStore and Quviq's PULSE test concurrency.

### 11. Load testing: **laptop through M5, then rented cloud machines in M6**
- **Tools:**
  - **k6** with arrival-rate executors for scenario tests. It's an *open* load model: requests keep arriving however slow the server gets, as in a real flash sale. That avoids coordinated omission.
  - **wrk2** for single-endpoint latency, with HdrHistogram recording.
  - **Locust** is used only for same-settings relative comparisons on the laptop. Its closed model (each user waits for a reply before sending again) under-reports slow requests as the server degrades, and it can't hold a fixed arrival rate.
- **Laptop rules** (M0–M5, *relative* comparisons between adapters and fixes):
  - Pin the load generator and the system under test to separate CPU sets.
  - Keep generator CPU under about 80%.
  - Run at several fixed arrival rates, not just "as fast as possible".
  - Repeat runs and report the variance.
  - Differences under about 20% don't drive an ADR until a cloud run confirms them. That threshold is our own judgement.
- **M6 cloud runs:** generators on separate VMs; target about 1.5x peak (about 75k req/s) if budget allows; at least one injected fault; and **at least two runs** (break, fix, re-run). Shopify tests at 150% of the previous year's peak, repeatedly; Alibaba tests at the exact target peak, as a repeated operation.
- **What M6 measures depends on M3.** If polls are served by a CDN (below), the full-scale test measures *origin* capacity at the traffic that actually reaches it (admits, cache misses, abuse), plus file descriptors and ports for 500k idle waiters. It doesn't push 50k polls/s through a paid CDN.

### 12. Redis: **Redis 8, in Docker**, via the `redis` (redis-py asyncio) client
- **Alternative:** Valkey (BSD-licensed, nearly API-identical), a fine swap if licensing ever matters.
- Lua scripts are loaded with `SCRIPT LOAD` and called with `EVALSHA`.

### 13. Tooling
- **uv**: dependencies and virtual environments
- **ruff**: linting and formatting
- **mypy --strict**: type checking
- **import-linter**: enforces the ADR-0006 boundary contracts
- **Docker Compose**: the local stack (Postgres, PgBouncer, Redis)

### 14. Observability (comes in at M6; the event-loop-lag metric comes earlier)
- **structlog**: structured, JSON-formatted logs
- **OpenTelemetry**: tracing
- **Prometheus** histograms, viewed in **Grafana**. Histograms are the right way to get p99s.

## Carried to the M3 poll-path ADR (direction, not yet decided)

**A CDN-cached serving counter.** AWS's Virtual Waiting Room serves `/serving_num` through
CloudFront with a 1–5 s TTL, keyed only by event, and its browser client polls every 3 s and
compares the result with its own position. Cloudflare, Queue-it and SeatGeek instead pay more per
poll to get per-user control. If we adopt it, these rules come with it:
- The browser's comparison is **only a UI hint**. Admission goes through an uncached admit endpoint that re-checks on the server, is idempotent and single-use per token, and is rate-limited per token and per IP.
- Tokens are bound to the account.
- The cache key whitelists only the drop ID, with `Cache-Control: public, max-age=1`.
- The counter object carries `poll_after_ms`, the drop `state` (including `sold_out`) and `updated_at`, so it doubles as a broadcast with server-set poll intervals.
- Polls are jittered and slow down further back in the queue. The counter advances in small, frequent steps.
- Budget about $180/hour of CDN requests at peak (US list price).
- **Fallback** if we need per-user policing: edge compute (Cloudflare or Fastly style).

## Why not the others (summary)

- **Celery:** a second set of redelivery rules on top of our own idempotency.
- **CDC now:** real operating cost, for a volume that polling handles.
- **Locust for full-scale tests:** a closed load model hides exactly the slow requests we need to see.
- **Free-threaded Python:** no benefit for I/O-bound asyncio, and still beta in our driver.

## Consequences

- **Good:**
  - Every choice keeps the framework at the edge
  - The SQL and the locks are visible
  - Tests check concurrency against the same specification as everything else
  - Every "simple now" choice has a written switch point
- **Bad / accepted risk:**
  - Async footguns, mitigated by the loop-lag metric and lint rules
  - Hand-written row mapping
  - A Python linearizability checker we have to write ourselves
  - PgBouncer is one more process to run
  - Statement-cache-on behind PgBouncer is unproven at high concurrency
- **Revisit when:**
  - Profiling shows Python itself, not I/O, is the bottleneck on a hot endpoint, and a Go prototype of that endpoint is far cheaper per req/s. Then we rewrite or move that **one endpoint**, as Dropbox and Reddit did. This is the "hard blocker" CLAUDE.md refers to, and it needs evidence.
  - The CDC trigger in §7 fires.
  - Statement-cache errors appear behind PgBouncer. Switch to the fallback and record it.

## Amendment 1 (2026-12-06): no paid cloud runs

§11's "M6 cloud runs" are **replaced** by zero-spend local validation (decision log D-038), because
this is a learning project and no money is spent. Instead of one full-size point measured on
rented machines, each mechanism is reproduced on the laptop and measured as a curve over the
variable that matters. That means emulated commit latency (D-040), CPU-isolated roles (D-041), a
local caching proxy for the CDN, and per-core Redis. The real environment's value is then read
off each curve. Full Tier B volume, ALB warm-up, real CDN POPs and RDS failover DNS become
**stated accepted gaps**. Plan: [04-validation-plan.md](../04-validation-plan.md). §11's other
rules (open load model, fixed arrival rates, generator CPU under 80%, repeated runs, at least
two rounds of break, fix, re-run) still apply.
