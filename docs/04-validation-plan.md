# 04 · Validation plan at zero spend (replaces M6's paid cloud runs)

- **Status:** Proposed, 2026-12-06. Nothing has run yet.
- **Constraint:** Harshit: no money is spent on this project. So no paid cloud. Decision log D-038.
- **Replaces:** the "M6 cloud runs" in ADR-0007 §11 (see its amendment 1) and §5 of [03-tier-c-design.md](03-tier-c-design.md).

## 1. What we gave up, and what we keep

A paid run (costed before the constraint arrived) would have been about **$130**:
- AWS Mumbai, RDS PostgreSQL 18 Multi-AZ, about 10 Graviton VMs, and an ALB;
- three sessions of 3–4 hours each.

Without it, two things **cannot** be measured, and the retrospective will say so:
1. **Full Tier B volume.** That's about 75k req/s at 1.5× peak, from separate generator machines. The laptop has 10 cores (4 performance, 6 efficiency) and 8 GB for Docker.
2. **Behaviour of real cloud parts we don't run:**
   - an ALB scaling up from idle, which roughly doubles every 5 minutes unless LCUs are reserved;
   - a real CDN's points of presence;
   - an RDS failover's DNS flip.

Everything else the cloud run was for is a **question about a mechanism**, and mechanisms can be
reproduced on the laptop. The scale-dependent parts can't. So the method changes:
- **from** "measure one point at full size"
- **to** "measure the curve at small size, then read the real environment's point off it". The real point comes from published numbers or an optional free-tier calibration (§4).

A curve is arguably *more* useful than one cloud number: it says what happens on *any* disk or network, not just the one we rented.

## 2. The questions, re-mapped to free methods

| # | Question (from 03 §5 and M6's open items) | Free method | What it can't tell us |
|---|---|---|---|
| Q1 | How does commit latency change the hold rate and the reserve path? Sets ADR-0012's shard count and TC-5's urgency | **Emulated commit latency:** a synchronous standby behind a latency proxy, at 0 / 1 / 2 / 4 / 8 ms round trip (§3.1) | The real disk's exact number (§4 calibrates it) |
| Q2 | Does reserve p99 meet 100 ms once admission-api isn't sharing its CPUs? (M6's open NFR) | **CPU-isolated run:** every role in its own container with its own `cpuset`; repeat M6's NFR run (§3.2) | Network hops between machines (≈0.1–0.5 ms in one zone, small next to 100 ms) |
| Q3 | What are the payment gateways' real rate limits? (TC-7) | **Desk research:** Razorpay and Stripe documentation and support pages | Limits negotiated for an event |
| Q4 | How many joins/s does one Redis core take, and does sharding the pre-queue scale? (TC-2) | **k Redis containers, one core each, k = 1, 2, 3** (§3.3) | Above about 3 shards the laptop runs out of cores |
| Q5 | Does the CDN design hold: cache key, TTL, origin load, stampede at expiry? (TC-3) | **A local caching proxy** (nginx `proxy_cache`, 1 s TTL) in front of `/serving` (§3.4) | Real POP count and price. Price stays list-price arithmetic (03 §TC-3) |
| Q6 | Does a database failover mid-sale stay correct? (the RDS failover fault) | **Promote the standby mid-sale** and re-point PgBouncer: our own switchover (§3.5) | RDS's DNS TTL behaviour |
| Q7 | The unexplained sharded linearizability failure (M2) | **Overnight soak**, also under emulated latency, which changes the timing that may trigger it (§3.6) | n/a |
| Q8 | 1.5× Tier B peak | **Per-core capacity, then Little's Law extrapolation** | Real-volume behaviour. **Accepted gap** |

## 3. Experiments

Each experiment's predictions are written before it runs, as in M0–M6. Each produces
`docs/experiments/m8-*.md` and raw data in `loadtest/results/m8-*`. ("M8 · local validation"
because M7 is the Tier C design.)

### 3.0 Prerequisites (local code, no spend)
- **Fix client-IP extraction** (D-039). `guard.client_ip` takes the *left-most* `X-Forwarded-For` entry, and a buyer can forge that entry to escape the per-IP limit.
  - Replace the flag with `trusted_proxy_hops: int` and read the entry that many hops from the *right*. Production behind a CDN and a load balancer is 2.
  - The load test sets one more hop, explicitly, because k6 plays the client.
  - This is a real security bug behind any proxy, cloud or not, and §3.4 puts a proxy in front.
- **Containerise the roles.** One image, with each role started by command. That makes the cpusets in §3.2 possible and moves the APIs from macOS's listen backlog to Linux's (an M6 open item).
- **Docker images to download (needs your OK; none are in ADR-0007's accepted list):**
  - `python:3.14-slim`: the base for the app image
  - `ghcr.io/shopify/toxiproxy`: the latency proxy. M6's plan already named "Toxiproxy-style"
  - `nginx` (official): the CDN stand-in

### 3.1 Q1: the commit-latency curve
- **Set-up:**
  - Postgres primary plus a streaming standby;
  - `synchronous_commit = on`, with the standby named in `synchronous_standby_names`;
  - the replication connection goes through Toxiproxy with a latency toxic.

  A commit then waits for one round trip to the standby, which is how Multi-AZ databases pay for durability. Group commit still works, because many backends wait on the same flush.
- **Runs:** at each latency (0, 1, 2, 4, 8 ms):
  - (a) M2's sharded `pgbench` hold script at 16, 32 and 64 shards;
  - (b) `m6_reserve.sh` (reserve alone) at 50, 200 and 500 req/s.
- **Predictions:**
  1. A row lock lasts until commit (learnings: the hot-row ceiling). So **one shard manages at most about 1 ÷ commit latency holds/s**, and 16 shards at 4 ms cap near **4,000/s, exactly D-007's requirement, with no headroom**. Below that the requirement passes; at 4 ms and above, ADR-0012 needs 32+ shards.
  2. Each reserve pays about 7 commits in sequence, so **reserve latency grows by about 7 × the round trip**. At 8 ms that's roughly 56 ms added, which puts p99 over 100 ms. If so, **TC-4 (fold 7 transactions into about 3) moves from Tier C to a Tier B requirement**.
- **Exit:** a holds/s-vs-latency table and a reserve-p99-vs-latency table. Shard count and TC-4 are re-decided from them.
- **Break, fix, re-run:** if prediction 2 holds, build TC-4 and repeat (b). That is ADR-0007's "at least two runs".

### 3.2 Q2: reserve p99 with the CPUs separated
- **Set-up:** the laptop's 10 cores split, for example:

  | Role | Cores |
  |---|---|
  | Postgres | 2 |
  | PgBouncer | 1 |
  | Redis | 1 |
  | admission-api | 2 |
  | checkout-api | 2 |
  | k6 | 2 |

  Background roles share. The exact split is set after a short calibration run that keeps k6 under 80%.
- **Runs:**
  - M6's NFR run (`m6_nfr.sh`), co-located vs isolated, at the same buyer count and rates;
  - then at 0 ms and 2 ms emulated commit latency.
- **Caveat:** macOS moves the Docker VM's virtual CPUs between performance and efficiency cores, so isolation is approximate. That's why the comparison is relative (same harness, same rates) and each run is repeated three times.
- **Prediction:** if M6's miss (p99 ≤ 1 s) was CPU contention, **isolated reserve p99 ≤ 100 ms at M6's rates**. If it isn't, the cause is something else and we have to find it.

### 3.3 Q4: joins per Redis core
- **Runs:**
  - k6 at fixed arrival rates against `/join` through one admission-api worker set, with 1, 2 and 3 Redis containers, each pinned to one core;
  - drops hashed across them as a proxy for TC-2's sub-queues.

  The TC-2 code itself stays unbuilt; this measures the ceiling it depends on.
- **Prediction:** about 16–19k joins/s per Redis core (M3's figure), scaling nearly linearly until admission-api or k6 runs out of cores first.

### 3.4 Q5: the CDN stand-in
- **Set-up:** nginx in front of `/serving`:
  - `proxy_cache` with a 1 s TTL, keyed on the drop id only;
  - query strings ignored;
  - `proxy_cache_lock` on and then off.
- **Runs:** k6 at 5k and 10k req/s (the laptop's limit) with randomised query strings and headers.
- **Predictions:**
  - origin `/serving` traffic ≈ **1 req/s per cache node**, whatever the client rate;
  - **with `proxy_cache_lock` off, each expiry lets a burst of concurrent misses through** (a cache stampede);
  - a cache-busting query string must not reach the origin.

  CloudFront collapses concurrent requests for the same object; this shows why that matters.
- **Exit:** origin req/s and hit ratio for each setting. TC-3's cost line stays arithmetic: about $180/h at Tier B, list price.

### 3.5 Q6: failover mid-sale
- **Set-up:** §3.1's primary and standby.
- **Fault:** at T0 + 30 s, `pg_promote()` the standby, stop the old primary, and point PgBouncer at the new one (`RELOAD`).
- **Prediction:**
  - a window of `503 Retry-After` on checkout (D-030), with no 5xx otherwise;
  - **0 oversold**, clean reconciliation, money matching orders.
- **Watch:** any transaction committed on the old primary but not replicated. With synchronous commit there should be **none**, and the oversell audit and reconciliation check it.
- **Can't show:** RDS's DNS behaviour. PgBouncer re-pointing stands in for it.

### 3.6 Q7: the linearizability soak
- **Runs:**
  - overnight, run the sharded linearizability test in a loop at 0 ms and 2 ms emulated latency;
  - the evidence capture (D-013) saves any failing history to `.test-failures/`.
- **Exit:** either a captured failing history to analyse, or "no failure in N rounds", with N stated.

### 3.7 Q3: gateway rate limits (desk research)
- Razorpay and Stripe documented API rate limits, how to raise them for an event, and what a 429 looks like.
- These go into TC-7 with citations.

## 4. Optional: a free-tier calibration point (only if you want it)

The emulated curve (§3.1) needs one real point to read off. Two free options:
- **Published figures.** Cheapest: cite the providers' documented commit and disk latencies.
- **A free-plan cloud account.**
  - AWS's free plan gives new customers up to $200 of credits and doesn't charge the card unless you upgrade.
  - It offers only small instance types (for example `m7i-flex.large`) and single-AZ micro RDS.
  - One hour there could run `pg_test_fsync` and M2's `pgbench` on a real network disk.

**Constraints:**
- The free plan is for new AWS customers only, so it needs a fresh personal account.
- It needs a card for identity verification.
- **Sign-up and the card are yours to do.** I can't create accounts or enter payment details.
- Oracle's Always Free tier is the other option, but its Arm allowance reportedly halved in June 2026.

**My view:** published figures are enough to read the curve. The calibration is nice to have, not required.

## 5. Order and size

| Step | Needs | Time (about) |
|---|---|---|
| 3.0 XFF fix, container image, compose roles | your OK on 3 images | half a day |
| 3.1 latency curve, then TC-4 if predicted, then re-run | — | a day |
| 3.2 CPU-isolated NFR run (×3 each) | 3.0 | half a day |
| 3.4 CDN stand-in | 3.0 | 2 hours |
| 3.5 failover | 3.1's standby | 2 hours |
| 3.3 Redis per core | 3.0 | 2 hours |
| 3.6 soak | 3.1's standby | overnight, unattended |
| 3.7 desk research | — | 1 hour |

## 6. Exit for M8 (local validation)

**M8 is done when:**
- the NFR table in [m6-local-prove-it.md](experiments/m6-local-prove-it.md) is re-stated with each row **met, missed or accepted gap**, on the isolated and latency-emulated runs;
- the shard count and TC-4's tier are re-decided from Q1's curve;
- TC-2's *k* and TC-3's design are confirmed or amended from Q4 and Q5;
- the soak result is recorded.

After that come the retrospective (`docs/05-retrospective.md`) and project 2.
