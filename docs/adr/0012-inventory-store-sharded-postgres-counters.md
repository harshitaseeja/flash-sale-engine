# 0012. The inventory store: sharded guarded counters in Postgres, not Redis

- **Status:** Accepted (2026-12-06). Real-disk commit latency is verified in M6 (cloud).
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude (Harshit delegated M2–M7 decisions on objective analysis, 2026-12-06)
- **Evidence:** [experiments/m2-choose-inventory-store.md](../experiments/m2-choose-inventory-store.md)
- **Builds on:** [ADR-0011](0011-guarded-single-statement-updates-for-postgres-inventory.md), which this ADR accepts as the *technique* and extends from one row to N rows

## Context

M1 showed that a guarded single-statement UPDATE is correct and fast, but a single row's
throughput is capped at about 1 ÷ (time the lock is held), and the lock is held until commit
durability. With the commit slowed to about 4.3 ms (emulated), one row did 230 holds/s.

Our requirement (decision log D-007) is **4,000 holds/s on one drop, with 0 oversell, under
realistic commit latency**. The 50k req/s of polls never reach Inventory; Admission sets the hold
rate.

## Options considered (measured in pgbench, same SQL as the adapters)

| | A. One guarded row | **B. Sharded guarded rows** | C. Row-per-unit `SKIP LOCKED` pool | D. Redis Lua gate + Postgres via outbox |
|---|---|---|---|---|
| Slow commit (about 4.3 ms), best of 8/32/64 clients | 235 | 2,040 (8 shards), 4,002 (16), **6,612 (32)** | 4,390 | not built |
| No emulation, 32 clients | 2,606 | 13,474 (8 shards) | 11,043 | — |
| Stable over 60 s | — | 11–15k, mild decline | 9.6 at first (cold statistics), then 21k decaying to 14k | — |
| Scales by | Nothing | Adding shards (a config knob) | Adding clients, until free-list churn | Leaving Postgres |
| Multi-unit holds | Natural | A fallback that takes from several shards (tested) | Natural (`LIMIT qty`) | Natural |
| Correct "sold out" | Yes | Yes (snapshot sum) | Needs a snapshot recount, and answers "busy" after 5 contended tries | Yes |
| Storage | 1 row | N rows | 1 row per unit (O(stock)) | Redis plus Postgres |
| New failure modes | — | Fragmentation (handled) | Stale statistics, index bloat during a sale | **Dual write** across two stores (ADR-0010's protocol is required), plus Redis durability |
| Precedent | — | Sharded counters (a widely used pattern) | Shopify, in production | Alibaba 11.11 |

## Decision

**B: sharded guarded counter rows in Postgres, 16 shards per drop by default (configurable),**
with:
- the hold's fast path on one random eligible shard, waiting for its lock (decision log D-008);
- a lock-free snapshot sum to answer "sold out";
- a slow path that locks all shards in order, for holds that span shards;
- a lifecycle on per-hold allocations, using ADR-0011's guarded single-statement transitions and the retry-on-contradiction loop.

Sizing rule: **shards ≈ target holds/s × lock-hold time × 4.** That gives 16 for 4,000/s at
1 ms, and 32 at about 4 ms (as measured). The Inventory **sweeper** process role expires leases
for all layouts.

**PgBouncer in transaction mode is part of the deployment** (decision log D-004): it cost nothing
and bounded the number of writers.

## Why not the others

- **A:** a hard ceiling of 1 ÷ commit latency, measured at 230/s under a slow disk, 17× below target. It remains the shards = 1 case of B.
- **C:**
  - It reached the target at one client count, but declined at 64 clients and decayed 33% within 60 s as dead index entries piled up.
  - A fresh pool was unusable for about 10 s until statistics existed. We fixed that with `ANALYZE` (6.4k tx/s immediately), but it shows the layout is operationally sensitive.
  - It needs a "busy" answer to stay linearizable, and it stores one row per unit.
  - Shopify runs it successfully at scale, so it's a legitimate alternative, and we keep the adapter and its tests. B was better on every axis we measured except "multi-unit holds are natural".
- **D:** Postgres alone cleared the target with headroom, under a disk 4× harsher than planned. Redis would add a dual write and a second durability story (exactly what Shopify moved *away* from) for no measured need at Tier B. **Revisit for Tier C (M7)**, where a single Postgres primary's total write capacity, not per-row locking, becomes the limit.

## Consequences

- **Good:**
  - One store, one transaction model, no dual write
  - The throughput knob is a number in config
  - The cheap "sold out" path from M1 is preserved
  - Every layout is checked against the same reference model and linearizability checker
- **Bad:**
  - The fragmentation slow path locks every shard. It's rare (it only runs when no single shard fits a multi-unit hold), but under heavy multi-unit demand near sell-out it serialises those holds. Watch it in M6.
  - The "remaining" number is a sum over N rows: cheap, but not one row read.
- **Revisit when:**
  - M6 measures real-disk commit latency and the sizing rule needs more than about 64 shards for the target: consider asynchronous commit for holds (a durability trade-off) or D.
  - The cause of the single unexplained linearizability failure is found (`.test-failures/` evidence).
  - Tier C (M7).

## Amendment 1 (2026-12-08): size the shard count from measured commit latency

M8 Q1 measured hold throughput against real (emulated) commit latency. One hot row runs at
77–86 % of 1 ÷ commit latency, and N shards at about 0.7 × N ÷ commit latency, until Postgres's
CPU ceiling. The fixed 16 shards stop meeting the required 4,000 holds/s once commits take more than
about 3 ms, which is typical of a synchronously replicated cloud database. The shard count is now
sized as **shards ≥ target holds/s × commit latency ÷ 0.7**, rounded up to a power of two: 16 at
2.5 ms, 64 at 6–10 ms. Past the CPU ceiling, add CPU rather than shards, because extra shards cost CPU
to scan. Decision log D-042;
[m8-local-validation.md](../experiments/m8-local-validation.md).
