# Experiment M2: which inventory store?

- **Date:** 2026-12-06
- **Builds on:** [M1](m1-correct-in-postgres.md), [ADR-0011](../adr/0011-guarded-single-statement-updates-for-postgres-inventory.md)
- **Decided with Harshit:**
  - PgBouncer comes from our own image (the official Debian base plus Debian's own package).
  - Real-disk commit latency is measured in M6. M2 *emulates* slow commits locally.

## 1. The target: how many holds per second must ONE drop sustain?

The waiting room sets the hold rate, not the 50k req/s of polls: only admitted buyers try to hold.
So we derive it from a Tier B drop with Little's Law (L = λW). These assumptions are **ours**, not
from a source, and are written down so they can be challenged:

| Assumption | Value | Why |
|---|---|---|
| Stock in one big drop | 50,000 units | A regional sneaker or phone launch (Tier B, D1) |
| Units per order | about 1.2 | Most buyers take one; limits allow a few (ADR-0003) |
| Checkout abandonment | about 30% | Holds that expire or are cancelled and come back |
| Target sell-out time | about 10 minutes | Long enough to be fair, short enough to be a "drop" |
| Average time a buyer spends in checkout (W) | about 4 minutes | Within X + Y = 10 min (ADR-0002) |

- **Average hold rate:** about 50,000 ÷ 1.2 orders ÷ 0.7 completion ÷ 600 s ≈ **100 holds/s**.
- **Concurrent checkouts:** L = λW ≈ 100/s × 240 s ≈ 24,000 buyers in checkout at once. That's what Admission must keep the checkout tier sized for.
- **Peak:** the first release wave at T0, re-admissions after expiry, and buyers retrying across tabs bunch arrivals. Taking 10× average for a short burst gives about 1,000 holds/s, and we **design for 2,000 holds/s** to cover bad assumptions.
- **Target with headroom (ADR-0012's exit criterion): sustain 4,000 holds/s on ONE drop**, with 0 oversell, under realistic commit latency.

## 2. Why that's hard: one row's ceiling is about 1 ÷ commit latency

A guarded UPDATE holds the pool row's lock until its commit is durable (the WAL flush). So one row
manages at most about 1 ÷ (flush time) writes per second, however many clients you add.

- On Docker Desktop the flush is unrealistically fast (M1: about 8,000/s).
- On a cloud network disk with about 1 ms flushes, one row would cap near **1,000/s**, which is below our 4,000 target.

### The candidates

| Store | How it avoids the single-row ceiling | Trade-off we expect |
|---|---|---|
| **A. One guarded row** (M1, ADR-0011) | It doesn't | Simplest; capped by one row's commit rate |
| **B. Sharded guarded rows**: stock split across N rows, each hold picks a row | N independent locks, so about N× the ceiling; commits on different rows can share a flush | A multi-unit hold may not fit in any single shard near sell-out (fragmentation). Needs a fallback that takes units from several shards, or buyers are told "sold out" while units remain |
| **C. `SKIP LOCKED` row-per-unit pool** (Shopify) | No counter row at all: each unit is its own row, and buyers skip units others have locked | O(stock) rows to create and store. Near the end, a buyer can be told "sold out" while another buyer's in-flight lock on the last unit is about to roll back |
| D. Redis Lua gate + Postgres as truth via the outbox (Alibaba) | Takes the counter out of Postgres entirely | A dual write, protected by ADR-0010's protocol. **Needs the official `redis` image (a download): deferred until A–C are measured, then decided with Harshit** |

### How we emulate a slow disk

`pgbench` transactions run `SELECT pg_sleep(0.001)` while still holding the row lock, before
commit. That adds 1 ms to every lock hold, the way a 1 ms flush would. It's an emulation: real
group commit would batch flushes across rows and help B and C even more. M6 measures the real thing.

## 3. Predictions (written before any M2 code or measurement)

1. **PgBouncer** (transaction mode, prepared statements on):
   - the hot-row ceiling stays within ±10% of M1, in `pgbench` and through the API;
   - asyncpg's statement cache stays on with **zero** "prepared statement does not exist" errors.
2. **With the emulated 1 ms commit:**
   - **A** caps at ≤ 1,000 holds/s at every client count;
   - **B** with 8 shards reaches several thousand/s, up to 8× A, limited by client count;
   - **C** scales with clients like B, but each hold costs more (it scans for an unlocked unit).
3. **Without the emulation** (the laptop as is): B and C mostly help at high client counts, by avoiding M1's collapse past 8 writers on one row.
4. **Correctness:** B and C pass the model-based test, the concurrency tests and the linearizability soak. **B needs the multi-shard fallback** to match the model on multi-unit holds; without it, the model-based test should catch a false "sold out".
5. **Decision:** if B or C clears 4,000/s under the emulated 1 ms commit with 0 oversell, **Postgres stays the store** and Redis (D) isn't needed at Tier B.

## 4. Results

**Raw data:**
- `loadtest/results/m2-pgbench*.txt`
- `loadtest/results/m2-pgb-*.json` (PgBouncer through the API)

**Reproduce:**
- `loadtest/pgbench/pgbouncer_compare.sh`
- `loadtest/m2_pgbouncer_api.sh`
- `loadtest/pgbench/m2_run.sh`
- `loadtest/pgbench/m2_extra.sh`

### 4.1 PgBouncer 1.24.1 (transaction mode, prepared statements on)

| Guarded hold, pgbench | 8 clients | 32 | 64 | 128 |
|---|---|---|---|---|
| Direct to Postgres | 7,414 | 5,412 | 5,933 | 4,879 |
| Through PgBouncer (40 server connections) | 7,885 | 6,524 | 6,194 | 5,845 |

Through the API (guarded, stock never runs out, 2,000–3,000 req/s offered), holds granted per second:
- direct, 4 workers: 1,243–1,616
- PgBouncer, 4 workers: 1,243–1,561
- PgBouncer, 8 workers: 1,343–1,477

**Zero prepared-statement errors and zero API errors**, with asyncpg's statement cache on.

### 4.2 The layouts, with and without the emulated slow commit (pgbench, holds/s)

The 1 ms `pg_sleep`, plus the extra round trips in an explicit transaction, held each lock for
about **4.3 ms**: the single row managed 235 serialised transactions/s at 34 ms average latency
over 8 clients. So this emulates a *slow* disk. Real group commit would only help the multi-row
layouts.

| Layout | No emulation, 8 / 32 / 64 clients | About 4.3 ms commit, 8 / 32 / 64 clients |
|---|---|---|
| A. One guarded row | 3,909 / 2,606 / 3,480 | **235 / 232 / 221** |
| B. 8 shards | 11,010 / 13,474 / 14,390 | 1,197 / 1,850 / 2,040 |
| B. 16 shards | — | — / 3,251 / 4,002 |
| B. 32 shards | — | — / **4,866 / 6,612** |
| C. Unit pool (`SKIP LOCKED`) | 9,196 / 11,043 / 7,985 | 1,660 / **4,390** / 3,811 |

(A without emulation is lower than M1's 8,052 because these scripts use an explicit
`BEGIN … END`: 3 round trips under the lock instead of 1.)

### 4.3 Over a 60-second run (32 clients, no emulation; tx/s per 10 s window)

| Layout | 0–10 s | 10–20 s | 20–30 s | 30–40 s | 40–50 s | 50–60 s |
|---|---|---|---|---|---|---|
| B. 8 shards | 11,025 | 13,514 | 15,025 | 13,245 | 12,909 | 10,875 |
| C. Unit pool, freshly created | **9.6** | 8,716 | 18,074 | 21,119 | 18,222 | 14,205 |
| C. Unit pool + `ANALYZE` after creation (20 s run, 5 s windows) | 6,429 → 11,670 → 11,274 → 11,823 | | | | | |

### 4.4 Correctness

The sharded and unit-pool adapters pass:
- the model-based test (40 sequences, all-or-nothing multi-unit holds included);
- the concurrency tests;
- a new multi-unit race test;
- the sweeper tests;
- a linearizability soak of more than 15,000 rounds per adapter.

**Disabling the sharded fragmentation fallback made the model-based test fail at once**, with the
minimal case "2 units in 2 shards, hold 2 → sold out".

**One unexplained failure.** One soak run failed once on the sharded adapter with no evidence
captured. More than 18,000 further rounds didn't reproduce it, and a shard-order deadlock was
ruled out. The test now writes its full history and any exception to `.test-failures/` if it
ever recurs. It stays an **open item** for M6 fault injection.

## 5. Predictions vs results

1. **PgBouncer:** ✅ No cost to the hot row, and zero prepared-statement errors. ➕ Unpredicted: it was 6–20% *faster* at 32–128 clients, because capping real connections at 40 bounds how many writers fight over the row.
2. **With the slow commit:**
   - A ≤ 1,000/s ✅ (it sat at 1 ÷ lock hold, about 230/s);
   - B ≈ N × A ✅ (8 shards ≈ 8×, 32 shards ≈ 28×);
   - C scales with clients ✅ (19× A at 32 clients), then declines at 64.
3. **Without the emulation, B and C help mostly at high client counts:** ✅, and by much more than expected. B was 3–5× A even at 8 clients, because A's explicit transaction holds the lock for 3 round trips.
4. **Correctness:** ✅ Both pass. The fragmentation fallback was necessary, and the test caught its absence immediately.
5. **Postgres stays the store if B or C clears 4,000/s under the slow commit:** ✅ B with 32 shards reached 4,866–6,612, and C reached 4,390 at its best client count. **The Redis Lua gate (D) isn't needed at Tier B.**

## 6. What surprised us

- **A fresh unit pool is unusable until Postgres analyses it** (9.6 tx/s for 10 s). Statistics are part of correctness under load, not an afterthought. The adapter now runs `ANALYZE` after creating a pool.
- **The unit pool decays during a sale.** Each claimed unit leaves a dead entry in the free-unit index that later claims must step over, until vacuum catches up: 21k → 14k tx/s within 60 s. Shards update a few rows in place, so they stay flatter.
- **The emulation was 4× harsher than intended.** `pg_sleep(0.001)` plus round trips is about 4.3 ms, not 1 ms. The conclusions hold *a fortiori*: the winning layout cleared the target under a harsher disk than planned.
