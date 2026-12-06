# 0019. Tier C (10×) architecture: cells, edge admission, sharded pre-queues, CDC, home regions

- **Status:** Proposed (Tier C). A paper design, not built. Accept per item once the cloud run (M6's second half) produces the numbers each item depends on.
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude (delegated, objective analysis)
- **Full reasoning:** [03-tier-c-design.md](../03-tier-c-design.md)

## Context

Tier C means about 5M waiting buyers, about 500k req/s of polls, and 10–20k holds/s on a single
large drop. M2–M6 measured where each part of today's Tier B design runs out:
- **Join:** one Redis core per drop.
- **Reserve:** about 7 transactions per request.
- **Inventory:** one Postgres primary's commit budget.
- **The polling outbox relay**, and **the merchant's gateway** rate limit.
- **Blast radius:** everything is shared.

## Decisions (proposed), each detailed with its alternatives in the design doc

| Id | Decision | Main alternative rejected | Depends on (measure first) |
|---|---|---|---|
| TC-1 | **Cells**: whole stacks per group of merchants, routed by `drop_id` | One global stack (no blast-radius limit) | Cell sizing from Tier B cloud numbers |
| TC-2 | **A sharded pre-queue** for huge drops; global rank = sum of `ZCOUNT`s over the sub-queues | One bigger Redis (one core is the limit) | Join throughput per Redis shard |
| TC-3 | **Edge admission**: CDN `/serving`, plus ticket, token and proof-of-work checks at the edge | Origin-only verification (500k req/s to the origin) | CDN hit ratio and cost (about $1,800/h at list price) |
| TC-4 | **About 3 transactions per reserve instead of about 7** (cached drop settings, insert-first idempotency, merged hold precheck) | Only add workers (still spends the primary's commits) | Reserve cost per transaction in the cloud |
| TC-5 | **Inventory gets its own store per cell**; a Redis Lua gate for mega-drops is re-evaluated | Distributed SQL now | Commit latency and a primary's commit budget |
| TC-6 | **CDC outbox** (`pg_logical_emit_message()` + Debezium) where the D-015 trigger fires | More polling relays (bloat, worker limits) | Outbox age and dead-tuple trends |
| TC-7 | **Pacing by the merchant's gateway limit**: release rate ≤ gateway throughput; per-merchant concurrency cap | Letting gateway 429s become UNKNOWNs | The gateways' real rate limits |
| TC-8 | **A home region per drop**; the edge is global | Regional stock quotas with escrow (deferred to Tier D) | — |

## What doesn't change

The single referee for zero oversell (Inventory's guarded statement), ADR-0010's leased,
idempotent protocol, the three-outcome payments, and the sweepers. They were designed to be
network-safe, which is what turns TC-1 and TC-5 into deployment changes rather than redesigns.

## Consequences

- **Good:** each Tier C change is either a deployment change (TC-1, TC-3, TC-5, TC-8) or an optimisation behind an existing port (TC-2, TC-4, TC-6, TC-7). None reopens the correctness design.
- **Bad:** more moving parts to operate (cells, an edge runtime, CDC). Each is justified only by a measured trigger, so none is adopted pre-emptively.
- **Revisit when:** the cloud run reports. Each row's "depends on" column says which number decides it.
