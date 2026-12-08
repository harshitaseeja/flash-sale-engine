# 03 · Tier C: what breaks at 10×, and what we'd change (paper design, M7)

- **Status:** Proposed. Not built: a paper design, grounded in the M0–M6 measurements.
- **Date:** 2026-12-06
- **Decisions:** summarised in [ADR-0019](adr/0019-tier-c-architecture-proposed.md)

## 1. The target

| | Tier B (built) | **Tier C (this doc)** |
|---|---|---|
| Concurrent waiting buyers | about 500k | **about 5M** |
| Poll traffic | about 50k req/s | **about 500k req/s** |
| Joins | a few k/s | **about 8k/s on average over a 10-minute pre-queue, bursts of 50k/s** |
| Stock per large drop | about 50k units | **about 500k units** |
| Hold rate per large drop | 2,000/s designed, 4,000/s required (D-007) | **about 10–20k/s** |
| Merchants with drops at the same moment | a few | **many, in several countries** |

## 2. Where each part breaks: from our own measurements

All of these numbers are laptop-relative (M2–M6). Cloud numbers will move them, but rarely by an
order of magnitude.

| Part | Measured capacity | At 10× | Breaks? |
|---|---|---|---|
| **Poll path (`/serving`)** | about 2,500–4,000 req/s per worker; p99 ≤ 25 ms | 500k req/s means about 150 workers *without* a CDN | ✅ only if a CDN is in front (ADR-0014 §6). With a 1 s cache, origin load is about (edge caches × 1/s): hundreds of req/s |
| **Join** | about 34–38k joins/s into **one** Redis core with the production script (M8 Q4; M3's 16–19k was measured through the API) | 50k/s bursts for one big drop | ❌ **one drop's pre-queue lives in one Redis slot**, so one core. TC-2 with k = 4 |
| **T0** | fixed: closing 500k takes 0.25 ms (ADR-0014 amendment 2) | 5M: still O(1) | ✅ |
| **Reserve (`POST /checkout`)** | about 75–100 per worker (about 7 DB transactions per request) | 10–20k/s means 100–250 workers | ⚠️ it scales, but expensively; per-request work is the lever |
| **Inventory, one drop** | 6–14k holds/s with sharding (pgbench, laptop disk) | 10–20k/s; on a cloud disk perhaps a quarter of the laptop figure | ⚠️ shard count rises to about 100+, and **total commits on one Postgres primary** become the limit (every reserve is about 7 transactions, plus Checkout's own) |
| **Outbox relay (polling)** | fine at our volume; Microsoft's guidance is under 100 workers | `order.placed` plus webhooks at about 10k+/s | ❌ past the D-015 trigger, so move to CDC |
| **Payment gateway** | the mock answers whatever we send | the merchant's gateway **API rate limit** | ❌ **likely the real ceiling of a drop's sell rate.** The exact numbers need verifying with Stripe and Razorpay |
| **Blast radius** | one Postgres, one Redis | one merchant's mega-drop shares everything with everyone | ❌ the Shopify lesson (pods) |
| **Distance** | one region | buyers in several countries | ⚠️ a reserve across continents can't meet p99 < 100 ms |

## 3. The changes, each argued against its alternatives

### TC-1. Cells: tenants grouped into independent stacks, with drops routed by id
- **What:** a *cell* is a full copy of the stack (Postgres primary, Redis, process roles). Each merchant is assigned to a cell; a very large merchant gets a cell of its own. The edge routes by `drop_id` to the cell that owns it, using the drop → merchant → cell mapping (ADR-0005 rule 4 and D-014 made every key drop-scoped for exactly this).
- **Alternatives:**
  - one global stack scaled vertically: one merchant's mega-drop degrades everyone (Shopify's incident);
  - microservices per context: they split by *function*, but the hot load is per *tenant*.
- **Why:** it caps the blast radius, and each cell stays at the Tier B scale we've measured. Scaling becomes "add cells".

### TC-2. A sharded pre-queue for one huge drop
- **What:** a drop's pre-queue is split into *k* sub-queues, chosen by hashing the buyer id, each on its own Redis slot and therefore its own shard and core. Because priorities are uniform random numbers (ADR-0014 amendment 2), a buyer's **global** position is the sum, over the sub-queues, of how many entries have a lower priority (`ZCOUNT`): *k* O(log n) lookups, computed lazily when the buyer asks. The serving counter stays single (it's written about 10 times a second).
- **Alternatives:**
  - one bigger Redis node: one core is the limit, whatever the box;
  - per-region queues merged at T0: the "merge everything at T0" trap again (amendment 2).
- **Why:** join capacity scales with *k*, and fairness is unchanged.

### TC-3. Admission work at the edge
- **What:** the CDN serves `/serving`, as already designed. Edge compute (Cloudflare Workers or Fastly Compute style) also verifies **tickets, admission tokens and proof-of-work** before anything reaches the origin, the way SeatGeek gated traffic at Fastly.
- **Alternatives:** origin-only verification, where 500k req/s of mostly invalid or abusive traffic reaches our servers.
- **Why:** every check we built is stateless HMAC or a single hash (ADR-0013, 0014, 0017), so it can run anywhere with the right key.
- **Cost:** CDN requests at 500k req/s are about **$1,800 per hour** at US list price (10× the M5 research figure). Halving the poll rate halves that, and the poll interval is server-set (ADR-0014 §6), so it's a tuning knob. Push over edge WebSockets is the alternative if the cost bites.

### TC-4. Less work per reserve, before adding hardware
- **What:** fold the reserve path's about 7 transactions into about 3:
  1. cache the drop's settings in process (they're frozen once the drop is scheduled);
  2. drop the idempotency pre-lookup (insert first; a unique-key conflict means "retry", so return the existing reservation);
  3. run the hold precheck in the same transaction as the hold.

  This is the top performance follow-up from M6.
- **Alternatives:** just add workers. That works (the path is stateless), but every extra transaction also costs **Postgres** commits, and at Tier C the primary's commit budget is the scarce resource.
- **Why:** it roughly halves both the CPU per request and the commits per sale.

### TC-5. Inventory gets its own store per cell; mega-drops are revisited with real numbers
- **What:** Inventory moves to its own Postgres per cell (ADR-0005's revisit trigger: "a different scaling profile *and* a separate datastore"). Checkout already talks to it only through an idempotent, leased, network-safe protocol (ADR-0010), so this is a deployment change.
- **For a single mega-drop** that one primary can't hold, M2's option D (a **Redis Lua gate** with Postgres as the truth, through the outbox) gets re-evaluated with *cloud* commit-latency numbers. Sharded Postgres won M2 only because it cleared 4,000/s with headroom.
- **Alternatives:** a distributed SQL database (Spanner or CockroachDB style): strong, but a new operational world and higher per-write latency.
- **Why:** do the cheap, reversible step (separation) now; take the expensive one (a new store) only with measurements.

### TC-6. The outbox moves to change data capture
- **What:** SeatGeek's design: `pg_logical_emit_message()` writes events straight into the WAL, and Debezium relays them, with no outbox table to bloat.
- **When:** D-015 already set the trigger: the oldest pending event's p99 age over 5 s, dead tuples over 20%, or lock waits.
- **Alternatives:** more polling relays, which hit Microsoft's "under 100 workers" guidance and vacuum churn.
- **Cost:** the operating cost SeatGeek reported (connector restarts, WAL disk management). We'd adopt it per cell, only where the trigger fires.

### TC-7. Pace payments by the merchant's gateway limit
- **What:**
  - a per-merchant limit on concurrent gateway calls in Checkout;
  - **the admission release rate capped by the merchant's gateway throughput** (Little's Law: buyers in checkout ≈ release rate × checkout time).
- **Alternatives:** let 429s from the gateway surface as payment UNKNOWNs. Safe, because our design handles UNKNOWN, but every one costs the buyer time and the sweeper work.
- **Why:** at 10×, the gateway, not our system, may set the drop's maximum sell rate. Admission is the place to respect it, because buyers who can't pay yet shouldn't be holding stock.
- **To verify:** Stripe's and Razorpay's per-account rate limits and how to raise them for an event.

### TC-8. One home region per drop; global edge
- **What:** each drop lives in one region, its merchant's main market. The edge (CDN plus Workers) is global, so polls and verification are near every buyer. Only join, admit, reserve and pay cross to the home region: a handful of requests per buyer.
- **Alternatives:**
  - **regional stock quotas:** split a drop's stock across regions, each selling locally, then rebalance unsold quota near the end (the *escrow* pattern). That gives local latency everywhere, but buyers in one region can be told "sold out" while another region still has stock, until it's rebalanced. It's also a cross-region protocol to build;
  - active-active writes on one stock count across regions: back to the dual-write problem, with continents in between.
- **Why:** most drops are regional, and the business case (an India-first B2B platform) agrees. The reserve NFR is met for the home market; remote buyers pay one round trip per write, which is an honest trade.
- **Tier D (100×):** regional quotas with escrow.

## 4. What stays the same, deliberately

- **Zero oversell is still one referee per unit:** Inventory's guarded statement. Nothing at Tier C weakens it.
- **The Hold/Reservation protocol (ADR-0010)**, outbox semantics, three-outcome payments, leases and sweepers are already network-safe, which is why TC-1 and TC-5 are deployment changes.
- **Identity and abuse controls** (ADR-0013, 0016, 0017) move outward to the edge (TC-3) but keep their meaning.

## 5. What we would measure first in the cloud (in this order)

> **2026-12-06:** there will be no paid cloud run (decision log D-038). These questions are now answered
> at zero spend by [04-validation-plan.md](04-validation-plan.md), mostly as curves on the laptop.

1. Commit latency and a single primary's commit budget, which set TC-5's urgency and the shard count.
2. Reserve p99 with `admission-api` on separate machines (M6's open NFR).
3. The merchant gateways' real rate limits (TC-7).
4. Join throughput per Redis shard (TC-2's *k*).
5. CDN hit ratio, origin load and cost at a sustained 50k req/s, then extrapolated (TC-3).

## 6. At 100× (Tier D), briefly

- Regional stock quotas with escrow (TC-8's alternative), so that writes stay local.
- Push (edge WebSockets or server-sent events) instead of polling, once CDN request cost dominates.
- Cells per country or region; a global directory of drop → cell.
- A dedicated inventory store for mega-drops (the Redis gate or a purpose-built counter service), sized on measured numbers.
