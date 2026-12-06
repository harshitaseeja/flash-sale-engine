# 0018. Observability: Prometheus metrics and structured logs now; tracing with the cloud run

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude (delegated, objective analysis)
- **Amends:** [ADR-0007](0007-tech-stack.md) §14 (scope and timing)

## Context

M6 proves the NFRs. That needs **numbers from inside the system**, not only k6's view from
outside:
- p99 per endpoint
- admissions, holds, sales and payment outcomes
- outbox lag
- sweeper work
- rate-limited and shed requests
- event-loop lag

ADR-0007 §14 named structlog, OpenTelemetry tracing, and Prometheus with Grafana.

## Decisions and the alternatives behind each

### 1. Metrics: Prometheus client, `/metrics` on every API process role
- **Why Prometheus:** latency as **histograms**, which can be merged across workers and processes into p99s (learnings: "percentiles can't be averaged"). Business counters sit alongside.
- **Multi-worker uvicorn:** each worker has its own registry. We use `prometheus_client`'s **multiprocess mode** (a shared directory), so one scrape sees every worker.
- **Alternative: StatsD push.** It needs an aggregator and loses histogram fidelity unless you use extensions.

### 2. Logs: structlog with JSON output, one line per event, with ids as fields
`drop_id`, `reservation_id`, `buyer_id` (opaque) and `hold_id` go in as fields, not inside
the message text, so a log store can filter on them. No PII: buyer ids are opaque by design
(ADR-0013).

### 3. Tracing: **deferred to the cloud run**, recorded here as a decision
- **Why defer:** a trace earns its keep when a request crosses machines. Locally, every hop in our modular monolith is either in-process (a facade) or one hop to Postgres, Redis or the gateway, and logs carrying ids already join those up.
- **Cost of doing it now:** the OpenTelemetry SDK, instrumentations, and a collector plus a trace UI (another two images), for little local insight.
- **Revisit:** M6's cloud run, where the load generator, CDN, API and database are separate machines.

### 4. Event-loop lag gauge, in every async process
A background task sleeps 100 ms and records how late it wakes up: a direct measure of "something
blocked the loop" (ADR-0007 §2's main async risk).

### 5. Prometheus and Grafana locally: an **opt-in** compose profile
- `docker compose --profile observability up` runs Prometheus (scraping the processes on the host) and Grafana, with one provisioned dashboard.
- Opt-in, because they're about 0.5 GB of images that tests and experiments don't need. The experiments query `/metrics` directly.

## Consequences

- **Good:** p99s from inside the system; business counters to cross-check experiments; blocked loops become visible.
- **Bad:** a multiprocess directory to manage (cleared at startup); a few microseconds per request for the histogram.
- **Revisit when:** the cloud run (tracing).
