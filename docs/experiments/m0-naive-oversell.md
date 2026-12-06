# Experiment M0: the naive read-then-write adapter oversells

- **Date:** 2026-12-06
- **Code:** `src/flashsale/inventory/adapters/postgres_naive.py`
- **Raw results:** `loadtest/results/m0-*.json`
- **Reproduce:**
  1. `docker compose up -d`
  2. `FLASHSALE_DATABASE_URL=… uv run alembic upgrade head`
  3. `uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4`
  4. `loadtest/run_holds.sh TAG RATE 5s 100`

## Prediction (written before the load test)

With 100 units and buyers arriving faster than one at a time, the naive adapter grants **more
than 100 holds**. This is the lost update: two transactions read the same `available`, both
decide "yes" in Python, and both write back their own computed value, so one decrement is lost.
We did not predict magnitudes.

## Setup

- **Machine:** one laptop with 10 cores. Postgres 18 runs in Docker, pinned to VM CPUs 0–3. k6 2.4.0 runs in Docker, pinned to VM CPUs 4–5. The API runs on the macOS host and **can't be pinned**, so it shares cores with the Docker VM. Numbers are for *relative* comparison only (ADR-0007 §11).
- **API:** uvicorn with 4 workers, each holding a SQLAlchemy pool of 20 connections (80 in total). Postgres runs at READ COMMITTED, its default isolation level.
- **Load:**
  - k6 `constant-arrival-rate` (an open model) for 5 s at 100, 250, 500, 1,000 and 2,000 requests/s.
  - Each request tries to hold 1 unit of a fresh 100-unit drop.
  - 3 runs per rate.
- **Measured:**
  - holds granted (HTTP 201)
  - `oversold_by` = units promised in hold records − 100
  - the pool's own counters
  - latency

## Results

| Rate (req/s) | Run | Requests | Dropped by k6 | Holds granted | **Oversold by** | `held` counter | p50 ms | p99 ms |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 | 1 | 501 | 0 | 101 | **1** | 100 | 3.9 | 14.6 |
| 100 | 2 | 502 | 0 | 101 | **1** | 100 | 4.1 | 10.7 |
| 100 | 3 | 501 | 0 | 101 | **1** | 100 | 4.1 | 7.9 |
| 250 | 1 | 1,252 | 0 | 102 | **2** | 100 | 3.0 | 15.0 |
| 250 | 2 | 1,252 | 0 | 104 | **4** | 100 | 3.0 | 15.6 |
| 250 | 3 | 1,252 | 0 | 103 | **3** | 100 | 2.9 | 13.8 |
| 500 | 1 | 2,501 | 0 | 432 | **332** | 100 | 1.6 | 293.7 |
| 500 | 2 | 2,502 | 0 | 127 | **27** | 100 | 1.4 | 8.7 |
| 500 | 3 | 2,502 | 0 | 114 | **14** | 100 | 1.3 | 11.7 |
| 1,000 | 1 | 4,831 | 171 | 3,751 | **3,651** | 100 | 101.0 | 621.3 |
| 1,000 | 2 | 5,001 | 0 | 283 | **183** | 100 | 1.0 | 9.4 |
| 1,000 | 3 | 5,002 | 0 | 298 | **198** | 100 | 1.3 | 26.0 |
| 2,000 | 1 | 6,809 | 3,194 | 6,762 | **6,662** | 99 | 1,157 | 2,678 |
| 2,000 | 2 | 6,688 | 3,316 | 6,663 | **6,563** | 98 | 1,257 | 3,005 |
| 2,000 | 3 | 6,533 | 3,469 | 6,509 | **6,409** | 99 | 1,227 | 2,598 |

Run 2 at 2,000 req/s was repeated. The first attempt failed in k6's `setup` (creating the pool timed
out), because the server was still working through the backlog from the previous run.

## What it shows

1. **The naive adapter oversold in every one of the 15 runs, including at 100 req/s.** The prediction held. Correctness can't depend on traffic being light.
2. **The counters lie; the records tell the truth.** In every run the pool's counters looked healthy (`held ≈ 100`, `available ≈ 0`). Only adding up the hold records showed the oversell. Lost updates corrupt the very numbers you'd check. That's why the audit compares counters with records, and why M1's fix has to be measured against records too.
3. **Oversell grows with overlap, and overlap grows when the system slows down.** Little's Law (L = λW): requests in flight = arrival rate × time each spends in the system.
   - The worst runs at 500 and 1,000 req/s are the ones where latency spiked (p99 294 ms and 621 ms). Same arrival rate, longer W, more transactions overlapping, far more lost updates. We didn't investigate what caused those spikes.
   - At 2,000 req/s the laptop setup saturated: p50 was over 1 s, and k6 couldn't send about half its requests. Almost every request that did get through was granted, about 65× the stock.
   - In other words, **the moment the system is busiest is exactly when this bug is worst**. That's the flash-sale moment.
4. **The lost-update rate**, derived as 1 − 100/granted: about 1% at 100 req/s, 2–4% at 250, 12–77% at 500, 65–97% at 1,000, and about 98.5% at 2,000.
5. **Variance is large** (14 vs 332 oversold at the same rate). Under our own rule, laptop numbers only support coarse conclusions. "It oversells, and worse under load" is coarse enough.

## Other checks

- **Model-based test** (`tests/inventory/test_naive_postgres_stateful.py`): 40 random sequences of up to 25 operations each. **The naive adapter matches the reference model exactly when run one operation at a time.** Sequential correctness is necessary, not sufficient.
- **Concurrency test** (`tests/inventory/test_naive_postgres_concurrency.py`): 300 simultaneous holds for 100 units, in process, granted **300 holds**. The `held` counter read 14. It's marked `xfail(strict=True)`, so M1 must make it pass, and then remove the marker.

## What M1 must achieve

- `oversold_by = 0` and `problems = []` in every run, at every rate, including when saturated.
- Then measure the price: throughput and p99 latency for each correct option (guarded `UPDATE`, `SELECT … FOR UPDATE`, isolation levels), at the same rates, against this baseline.
