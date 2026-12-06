# 0011. In Postgres, Inventory uses guarded single-statement updates

- **Status:** Accepted (2026-12-06) as the *technique*. [ADR-0012](0012-inventory-store-sharded-postgres-counters.md) applies it per shard instead of to one row.
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude
- **Evidence:** [experiments/m1-correct-in-postgres.md](../experiments/m1-correct-in-postgres.md)
- **Related:** [ADR-0006](0006-hexagonal-per-context-ddd-where-it-pays.md) (depth 2: atomic port), [ADR-0010](0010-inventory-owns-leased-hold-checkout-owns-reservation.md) (the Hold operations)

## Context

M0 proved that read-decide-write oversells (the lost update). M1 built three correct ways to stop
it inside Postgres and measured them on one laptop.

## Options considered

| Option | Correct? | Holds/s through API | Holds/s in DB only (pgbench, best) | "Sold out" at 2,000 req/s (p50) | Failure mode under load |
|---|---|---|---|---|---|
| **A. Guarded UPDATE**: the check lives in the `WHERE`, one statement per operation | ✅ | about 1,550 | 8,052 | **4 ms** | Saturates the API tier first |
| **B. `SELECT … FOR UPDATE`**: lock, decide in Python, write | ✅ | about 1,000 | 5,999 | 356–809 ms | Every request, including sold-out ones, waits in line on the row |
| **C. REPEATABLE READ / SERIALIZABLE + retry** | ✅ | about 150 | not measured | 3–167 ms, plus hundreds of 503s | Retry storm: about 60% of requests "busy" even at 500 req/s |

## Decision

**Option A** for every Inventory operation on Postgres:
- the `hold` decrement and the hold insert in **one** data-modifying CTE;
- `release`, `commit`, `revert` and `expire` as guarded state transitions with the counter shifts in the same statement;
- lease checks on `clock_timestamp()`.

CHECK constraints stay on as a second line of defence (migration 0002).

**Re-run a guarded transition when its read-back contradicts it.** At READ COMMITTED each
statement sees a fresh snapshot. A "didn't match" followed by a read-back showing the row *is*
eligible means the row appeared in between, so the statement must be run again, not answered from
the read-back. The linearizability test found this bug, which no other test caught.

## Why not the others

- **B:** correct, but it serialises *everything* on the row, including the sold-out majority of a flash sale's traffic. It's about 35% slower in the database alone, and far slower through the API.
- **C:** correct, but optimistic concurrency is the wrong bet when conflict is guaranteed. It's about 10× slower than A, and it sheds load by failing buyers with "busy".

## Consequences

- **Good:**
  - Zero oversell in every measured run
  - The cheapest possible "sold out" path
  - One round trip under the row lock
  - The same SQL shape works as the reference for any store's atomic operation (a Redis Lua script does the same "check inside the write")
- **Bad:**
  - Hand-written SQL with CTEs, which is harder to read than Python
  - The retry-on-contradiction loop is subtle, and only the linearizability test guards it
- **Revisit when (M2):**
  - **Single-row ceiling vs the release rate.** On this laptop one row did 6,000–8,000 holds/s, with commit (the WAL flush) as the floor (`synchronous_commit=off` gave 3.6× more). On a cloud volume with slower flushes, it could fall to around 1,000/s. M2 must measure on realistic disks and compare against the admission release rate. Options if it falls short: sharded pool rows, a bounded set of writers per hot row (throughput *fell* past 8 concurrent writers), asynchronous commit for holds (a durability trade-off), or a Redis Lua gate (a dual write; see ADR-0010's protocol).
  - **Through the API, the Python tier saturated at about 1,550 holds/s on 4 workers**, well below the database's ceiling. Scaling the checkout-api out is cheap; it doesn't need a different store.
