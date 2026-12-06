# Experiment M1: correct inside Postgres, and what it costs

- **Date:** 2026-12-06
- **Baseline:** [m0-naive-oversell.md](m0-naive-oversell.md)

## The three fixes under test

| Adapter | How it stops the lost update | Lock held during |
|---|---|---|
| **Guarded UPDATE** (`postgres_guarded.py`) | The check and the change are one statement: `UPDATE … SET available = available - n WHERE available >= n`. The database decides; Python never sees a stale number | One statement plus commit. The hold row is inserted in the *same* statement (a data-modifying CTE), so it costs a single round trip |
| **`SELECT … FOR UPDATE`** (`postgres_locking.py`) | Read the pool row *and lock it*. Any other buyer waits until we commit, so whatever we read stays true | The SELECT, the decision in Python, the UPDATE, the INSERT and the commit: several round trips |
| **Stricter isolation + retry** (naive code at `REPEATABLE READ` or `SERIALIZABLE`) | Keeps M0's read-then-write code. Postgres aborts the second writer of the same row ("could not serialize access due to concurrent update"), and the adapter retries | Like naive, but losers throw their work away and start again |

All three also get `CHECK` constraints (`available >= 0`, and so on) as a second line of defence.

## Predictions (written before any M1 code or measurement)

1. **Correctness:** all three oversell **0** units in every run, including when the laptop saturates.
2. **Hot-row ceiling** (every request writes the same row, because stock never runs out):
   - **Guarded > FOR UPDATE > isolation + retry.** Throughput on one row is roughly 1 ÷ (how long each writer holds the row lock). Guarded holds it for one statement; FOR UPDATE holds it across several round trips.
   - **Isolation + retry degrades fastest** as the rate climbs: more overlap, more aborts, more retries, which create still more overlap. We expect a retry storm, and some requests failing after the retry limit.
   - Commit time (the WAL flush) is part of every lock hold, so even the guarded update has a hard ceiling on one row.
3. **Through the API vs inside the database:** Python and HTTP overhead will hide much of the difference between adapters at low rates. `pgbench`, which runs the same SQL with no Python in the way, will show the gap more clearly.
4. **After sell-out:** a guarded UPDATE that matches no row still has to wait for the row lock held by the current writer. So sold-out requests aren't free; they queue behind the last few writers.

## Setup

The same laptop and pinning as M0: Postgres on VM CPUs 0–3 and k6 2.4.0 on VM CPUs 4–5. The API
runs unpinned on the macOS host with uvicorn × 4 workers and 20 connections each. Postgres runs
at READ COMMITTED unless an adapter changes it. CHECK constraints are on (migration 0002).

- **Correctness scenario:** stock 100, arrival rates 250, 1,000 and 2,000 req/s for 5 s, 3 runs each.
- **Ceiling scenario:** stock 10,000,000, so the drop never sells out and every request writes the hot row. Arrival rates 500, 1,000, 2,000 and 3,000 req/s for 5 s, 2 runs each.
- **Database only:** `pgbench` inside the Postgres container, 10 s per client count, with the same SQL as the adapters and no Python or HTTP in the way.
- **Raw results:** `loadtest/results/m1-*` and `loadtest/results/m1-pgbench.txt`.
- **Reproduce:** `loadtest/m1_matrix.sh`, then `loadtest/pgbench/run.sh`.

**Harness failures:** 4 of 85 runs failed in k6 `setup` (creating the pool timed out, usually on
the first run after an API restart). They're excluded and shown as "–". "Failed" requests below
got **no HTTP response at all** (connection timeouts on the laptop's network path when the API was
overloaded). The API logged no errors.

## Results

### 1. Correctness: did anyone get oversold? (stock 100)

| Adapter | 250 req/s: holds granted (oversold) | 1,000 req/s | 2,000 req/s |
|---|---|---|---|
| **guarded** | 100 (0) ×3 | 100 (0) ×3 | 100 (0) ×3 |
| **row locks** | –, 100 (0), 100 (0) | 100 (0) ×3 | 100 (0) ×3 |
| **REPEATABLE READ** + retry | 100 (0) ×3 | 100 (0) ×3 | 100 (0) ×3 |
| **SERIALIZABLE** + retry | 100 (0) ×3 | 100 (0) ×3 | 100 (0) ×3 |
| naive (M0 baseline) | –, 110 (**10**), 140 (**40**) | 3,769 (**3,669**), 4,331 (**4,231**), 4,145 (**4,045**) | 5,114 (**5,014**), 5,322 (**5,222**), 5,059 (**4,959**) |

**Every correct adapter oversold 0 units in all 35 completed runs**, including runs where the laptop
saturated. The naive adapter oversold in every completed run.

What the buyers who *didn't* get a unit experienced:

| Adapter, 2,000 req/s | p50 latency | p99 latency | Answers "busy, try again" (503) |
|---|---|---|---|
| guarded | 4 ms | 58–231 ms | 0 |
| row locks | 356–809 ms | 1.7–2.5 s | 0 |
| REPEATABLE READ | 3–38 ms | 1.2–2.7 s | 403 across 3 runs |
| SERIALIZABLE | 3–167 ms | 1.4–2.7 s | 225 across 3 runs |

### 2. Hot-row ceiling through the API (stock never runs out)

Holds granted per second (both runs):

| Adapter | 500 req/s offered | 1,000 | 2,000 | 3,000 |
|---|---|---|---|---|
| **guarded** | 500, 500 | 970, 1,000 | 1,518, 1,294 | 1,559, 1,588 |
| row locks | 500, – | 812, 779 | 1,070, 1,020 | 1,038, 1,001 |
| REPEATABLE READ | **129, 176** (≈1,500 busy) | 138, 169 | 152, – | 178, 187 |
| SERIALIZABLE | **113, 102** (≈1,200–1,600 busy) | 149, 159 | 215, 140 | 164, 164 |
| naive (wrong!) | 493, 500 | 874, 799 | 1,091, 1,051 | 1,109, 1,040 |

p50 latency at 2,000 req/s offered: guarded 0.7–1.1 s (saturated), row locks about 2.4 s,
REPEATABLE READ 3.6 s, SERIALIZABLE 2.6–2.8 s.

### 3. Hot-row ceiling inside the database (`pgbench`, transactions/s on one row)

| Clients | guarded (one statement) | row locks (BEGIN; SELECT FOR UPDATE; UPDATE; INSERT; END) | guarded, `synchronous_commit=off` |
|---:|---:|---:|---:|
| 1 | 7,775 | 5,986 | 19,915 |
| 8 | **8,052** | 5,999 | **29,118** |
| 32 | 5,885 | 4,627 | 22,554 |
| 64 | 6,250 | 4,489 | 14,427 |

## Predictions vs results

1. **Correctness: 0 oversold everywhere.** ✅ Confirmed: 0 in all 35 completed runs.
2. **Ceiling order guarded > row locks > isolation + retry.** ✅ Confirmed, and the gaps were bigger than expected:
   - Through the API: guarded about 1,550/s, row locks about 1,000/s, isolation + retry about **150/s**, roughly 10× worse than guarded.
   - The retry storm showed up even at 500 req/s offered: about 60% of requests ended "busy", and the work that did get through was mostly retries.
3. **Python/HTTP hides the database's differences.** ✅ Confirmed, strongly:
   - The database alone does 6,000–8,000 single-row holds/s; through our API we got about 1,550/s.
   - **On this laptop the bottleneck is the Python/HTTP tier, not the hot row.**
   - pgbench still shows guarded beating row locks by about 35% in the database alone, because it holds the lock for one round trip instead of several.
4. **After sell-out, requests still queue behind writers.** ⚠️ Half right, and the difference is the most useful finding of M1:
   - **Guarded:** once stock is gone, `UPDATE … WHERE available >= 1` matches nothing and takes no lock, so "sold out" is cheap (p50 4 ms at 2,000 req/s).
   - **Row locks:** every request, *including the ones that will be told "sold out"*, takes `SELECT … FOR UPDATE` and waits its turn on the row. Sold-out answers took 356–809 ms at the median.
   - In a flash sale, most traffic arrives after sell-out, and with row locks all of it queues on one row.

## Other findings

- **Contention collapse in the database:** guarded throughput *drops* from 8,052 tx/s (8 clients) to 5,885 (32 clients). More concurrent writers on one row means more lock handoffs and wake-ups per useful write. Past a point, adding concurrency makes it slower, which is an argument for limiting writers to a hot row (a small dedicated pool) rather than letting every request try.
- **Commit (the WAL flush) is the floor.** Turning off `synchronous_commit` gave 3.6× the throughput (29,118 vs 8,052). The row lock is held until the commit is durable, so one row's throughput is capped at roughly 1 ÷ commit latency. **Caveat:** Docker Desktop's disk flushes are far faster than a cloud volume's. On a network disk with about 1 ms flushes, the same row might manage closer to 1,000 tx/s, so this needs a cloud measurement in M6.
- **The bug only linearizability caught:** the first version of the guarded adapter answered "refused" for a valid hold when its INSERT committed between our UPDATE and our read-back (READ COMMITTED gives each statement a new snapshot). It passed the model test, the end-state concurrency tests and the CHECK constraints. A 15-round linearizability test caught it in round 5; the fix survived a 200-round soak on every correct adapter.
- **CHECK constraints can't catch a lost update.** Each naive write is self-consistent (`available - 1` and `held + 1` from the same stale read), so every row passed every constraint while the naive adapter oversold by thousands.
- **The naive baseline was worse than in M0** (about 4,000 oversold at 1,000 req/s vs 183–3,651 in M0). That's consistent with M0's finding that oversell tracks latency: this API was more loaded, so requests overlapped more. Laptop variance is large; the conclusion doesn't depend on the exact number.

## What this means for M2 (choosing the store)

- **One Postgres row did 6,000–8,000 holds/s on this laptop.** Admission (M3) decides how fast buyers reach checkout, so the hold rate is set by our release rate, not by the 50k req/s of polls. If the release rate stays in the low thousands per second, **a guarded UPDATE in Postgres may be enough at Tier B.** That's Shopify's choice, and it avoids the Redis-plus-Postgres dual write.
- **The open risk is commit latency on real disks.** M2 should measure the guarded hold on a cloud volume (or with realistic `commit_delay` settings) before deciding. The Redis Lua gate becomes necessary only if real-disk commit latency pushes the single-row ceiling below the release rate we need. Options for that case: sharding the pool across several rows (sharded counters), or `synchronous_commit=off` for holds only, which has a durability trade-off to work through.
