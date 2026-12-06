# 00 · Problem framing (draft for discussion)

> Status: **D1–D4 accepted as proposed (2026-11-27).** Tier B scale, fungible inventory,
> B2B-lite platform, randomised pre-start then FIFO.

## 1. The problem in one paragraph

At `T=0` a drop goes live: maybe 10,000 units, and maybe 1,000,000 people hitting refresh in the
same 30 seconds. More than 99% of them will leave empty-handed. The system has to:

1. **Never oversell.** Selling 10,001 units of 10,000 is a correctness bug, not a performance issue.
2. **Stay up.** The spike must not take down the database or the rest of the store.
3. **Be fair**, and be *seen* as fair. Bots and refresh-spammers should not win by default.
4. **Tell the losers quickly and honestly.** "Sold out" in 2 seconds beats a spinner for 10 minutes.
5. **Not undersell.** Units stuck in abandoned carts must come back to the pool.

## 2. The key insight

The traffic is huge, but the *useful writes* are tiny. Only about 10k successful decrements
matter, plus failed payments that need releasing. Almost everything else is:

- reads ("is it live?", "how many left?"): cacheable, and eventual consistency is fine
- "am I in yet?" polling: cheap if it never touches the inventory DB
- doomed attempts after sell-out: should be rejected at the edge, not by the database

So the architecture is mostly about **keeping load away from the one hot piece of state**
(the stock counter) and making operations on that counter atomic and fast.

## 3. Sub-problems (candidate bounded contexts)

| Context | Responsibility | Hard part |
|---|---|---|
| **Drop / Catalog** | Merchant defines a drop: SKU, quantity, start time, per-user limit | Mostly CRUD; read path must be cacheable at the CDN |
| **Admission (waiting room)** | Decides *who* may attempt a purchase and *how fast* people are let in | Fairness, bot resistance, holding a million connections cheaply |
| **Inventory** | Atomically reserves a unit with a hold TTL, and releases it on expiry or failure | Hot-row contention, no oversell, no lost units |
| **Ordering / Checkout** | Turns a reservation into an order; payment orchestration | Idempotency, saga and compensation, exactly-once *effects* |
| **Payments** (external, mocked) | Charges the card | Slow, flaky, and can time out with an unknown result |

Draft ubiquitous language: **Drop**, **SKU**, **Admission Token**, **Queue Position**,
**Reservation (Hold)**, **Order**, **Release**.

## 4. Decisions to make first 🔶

### 🔶 D1. What scale do we design for?

| Tier | Example | Concurrent users | Peak req/s | What it forces |
|---|---|---|---|---|
| A: Startup drop | small D2C brand | ~50k | ~5k | Postgres plus correct locking is probably enough |
| B: Big regional drop | sneaker or phone launch | ~500k | ~50k | Waiting room, Redis inventory, stateless horizontal API, async orders |
| C: Global mega-event | stadium tour presale | 10M+ | millions | Edge or CDN queueing, multi-region, dedicated anti-bot work |

**Claude's position:** design for **Tier B**. Build and load-test a scaled-down version locally,
and write a *design-only* doc on what changes for Tier C. Tier A teaches too little, because
Postgres just copes. We can't honestly test Tier C on a laptop, but we can reason about it.

### 🔶 D2. What kind of inventory?

- **Fungible count** (e.g. "10,000 pairs, size 9"): stock is a number, and contention is on one counter.
- **Unique seats** (e.g. "Row F, Seat 12"): every unit is distinct, and contention is on *popular* seats. Needs seat holds and seat maps.

**Claude's position:** start **fungible** (general-admission tickets and flash deals), and treat
seat-level inventory as a stretch milestone. Seats add a second hard problem on top of the first.

### 🔶 D3. What is the product shape?

- **B2C storefront:** we run the shop and the drops ourselves.
- **B2B platform:** merchants create drops through our API, and we provide the waiting room, inventory, and checkout (Queue-it plus inventory, as a service).

**Claude's position:** **B2B-lite.** A minimal merchant API to create drops, and a buyer API to
join, reserve, and check out. Being multi-tenant forces cleaner boundaries (tenancy, quotas,
noisy neighbours) without much extra build.

### 🔶 D4. What does fairness mean?

- Pure FIFO by arrival: rewards whoever has the lowest latency, and bots win.
- Randomised lottery for everyone who arrives before `T=0`, then FIFO after. This is the common
  waiting-room approach, and we'll verify it in the case studies.
- Pre-registration plus lottery ("verified fan" style): the fairest option, but a different product.

**Claude's position:** randomise the pre-start arrivals, use FIFO after, and enforce per-user limits. Revisit after the case studies.

## 5. Non-functional requirements (proposed)

- **Oversell:** exactly 0. This is enforced by an invariant check in every load test.
- **Undersell:** every unreleased hold is returned within `hold_ttl` plus a small grace period.
- **Queue page and status poll:** p99 < 200 ms under peak load, and they never touch the inventory DB.
- **Reserve call:** p99 < 100 ms for admitted users.
- **Graceful degradation:** when overloaded, shed load with an explicit "you're in the queue" or "sold out", never a 5xx.
- **Idempotency:** retried reserve or checkout requests never double-reserve or double-charge.

## 6. Proposed build roadmap: break it first, then fix it

> The detailed, current roadmap (status, steps, exit criteria, open decisions) lives in
> [02-roadmap.md](02-roadmap.md). This table is the original sketch.

| Milestone | What we build | What we learn |
|---|---|---|
| M0: Naive baseline | API plus Postgres, `SELECT stock` then `UPDATE` | Race conditions. A load test **proves the oversell** |
| M1: Correct in the DB | Conditional `UPDATE … WHERE stock > 0`, `SELECT FOR UPDATE`, isolation levels | Locking, MVCC, and the hot-row throughput ceiling, measured |
| M2: Choose the inventory store | Decided from M1 numbers: guarded UPDATE vs row-per-unit `SKIP LOCKED` pool (Shopify) vs Redis Lua gate + Postgres truth via outbox (Alibaba). Holds use a state machine plus a sweeper | Atomicity outside a DB, dual writes, source of truth. See [case-studies](case-studies/README.md) |
| M3: Waiting room | Admission tokens, rate-controlled release, queue position | Backpressure, load shedding, token bucket, signed tokens |
| M4: Checkout saga | Reservation → Order → Payment, with compensation, outbox, and idempotency keys | Sagas, the outbox pattern, at-least-once delivery |
| M5: Abuse controls | Per-user limits, rate limiting, basic bot friction | Rate-limit algorithms and identity |
| M6: Prove it | Load tests (Locust or k6), failure injection, dashboards | Observability, capacity planning |
| M7: Tier C design doc | Paper design for multi-region and edge queueing | Where single-region designs break |

## 7. Prior art to study next

Each item gets a note in `docs/case-studies/`. Facts must come from sources we actually read:

- Virtual waiting-room vendors (e.g. Queue-it): how admission and fairness work
- Ticketmaster's 2022 large-tour presale failure, and the queueing changes made since
- Engineering blogs from ticketing and e-commerce companies on flash sales and virtual queues (SeatGeek, Shopify, Alibaba Singles' Day, Flipkart Big Billion Days)
- Writing on "hot row" inventory contention and inventory sharding

## 8. Explicitly out of scope (for now)

Real payments, real auth (we'll stub identity), search and recommendations, shipping and fulfilment. Coupons are plain price adjustments only; limited-use coupons would be a second contended counter, so they are deferred.
