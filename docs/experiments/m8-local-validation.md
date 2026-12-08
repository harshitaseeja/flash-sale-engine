# Experiment M8: zero-spend validation (laptop)

- **Date:** 2026-12-08
- **Status:** Q1–Q7 done, including the 6-hour soak on the fixed code (549,500 rounds, 0 failures).
- **Plan:** [04-validation-plan.md](../04-validation-plan.md) (decision log D-038 to D-041)
- **Set-up:** `docker-compose.m8.yml`. Every role runs in its own container with its own cores, and a synchronous standby sits behind Toxiproxy. Helpers: `loadtest/m8_env.sh`.

## Q1. Commit latency vs hold rate

**Reproduce:** `loadtest/m8_latency.sh` (three repetitions: `loadtest/results/m8-latency-holds-{1,2,3}.txt`).

**Set-up:**
- `pgbench`, 128 clients, on its own 2 cores, runs M2's sharded hold statement (no `pg_sleep`) against a Postgres primary pinned to **2 cores**.
- The synchronous standby sits behind Toxiproxy.
- "Commit" is measured separately: one client's average `INSERT … COMMIT`.
- Cells show holds/s: median of 3 runs (min–max).

| Injected RTT | Measured commit | 1 shard | 16 shards | 32 shards | 64 shards | 1 ÷ commit |
|---|---|---|---|---|---|---|
| async (no standby) | 0.17 ms | 775 (564–946) | 3,062 (3,050–4,845) | 3,746 (3,701–4,777) | 2,402 (1,370–2,982) | 6,024 |
| 0 ms | 0.28 ms | 711 (224–765) | 3,104 (612–4,136) | 3,476 (3,273–4,878) | 2,945 (2,840–5,128) | 3,508 |
| 1 ms | 2.57 ms | 298 (288–337) | 3,066 (2,617–3,177) | 3,597 (3,303–4,279) | 4,137 (2,228–4,307) | 388 |
| 2 ms | 4.51 ms | 188 (168–190) | 2,504 (1,835–2,756) | 3,665 (3,015–3,912) | 3,328 (3,162–3,346) | 221 |
| 4 ms | 5.97 ms | 147 (132–149) | 2,049 (1,831–2,054) | 2,803 (2,770–2,880) | 3,315 (2,873–3,583) | 167 |
| 8 ms | 10.62 ms | 81 (52–84) | 1,105 (907–1,303) | 1,953 (1,933–2,022) | 2,754 (2,119–2,856) | 94 |

The injected round trip costs about 2 ms more than its nominal value: each commit waits for the standby to receive *and flush* the WAL, then send its acknowledgement.

**What the curve says:**
1. **The hot-row law holds.** Once commit latency is above a couple of milliseconds, one row runs at **77–86 % of 1 ÷ commit latency** (298 vs 388; 147 vs 167; 81 vs 94). Below that, lock queueing and CPU set the limit, not the commit.
2. **There are two regimes, and throughput is roughly min(CPU ceiling, ≈ 0.7 × shards ÷ commit latency).**
   - **Commit-bound** (slow commits, few shards): 16 shards at 6 ms reach 2,049 of a 2,680 ceiling (76 %); at 10.6 ms, 1,105 of 1,500 (74 %).
   - **CPU-bound** (fast commits, or many shards): every layout tops out around **3,000–4,000 holds/s**, which is what 2 Postgres cores manage. M2 had 4 cores and measured 6–14k.
3. **More shards isn't free.** At low latency, 64 shards is often *slower* than 32: picking a random shard with stock means scanning more rows (`ORDER BY random() LIMIT 1`) on CPUs that are already saturated.
4. **Variance follows the regime:** wide when CPU-bound (scheduling noise), tight when commit-bound.

**Against the prediction (04 §3.1):** "16 shards at 4 ms cap near 4,000/s". The direction was right: 16 shards stop meeting D-007's 4,000/s once commits take more than about 3 ms. But the real ceiling is lower, because only about 0.7 of the theoretical rate is reached, and this Postgres was CPU-bound before any latency was added.

**Decision (D-042):** ADR-0012's fixed 16 shards becomes a sizing rule,
**shards ≥ target holds/s × commit latency ÷ 0.7**, rounded up to a power of two, with commit latency measured on the real database before the drop.

| Commit latency | Shards for 4,000 holds/s |
|---|---|
| 2.5 ms | 16 |
| 6 ms | 64 (34.3 rounds up) |
| 10 ms | 64 |

**And add CPU before shards:** past the CPU ceiling, more shards make it worse. The decision on TC-4 (fewer transactions per reserve) waits for the reserve measurements.

## Q2. Reserve p99: was M6's miss CPU contention from admission-api?

**Reproduce:** `MODE=coloc|iso RUN=n loadtest/m8_nfr.sh`. This is M6's full sale (2,000 buyers, 100 units, gateway 100–200 ms), now with every role in Linux containers. Runs were interleaved coloc, iso, coloc, … so that drift affects both. Summary: `loadtest/results/m8-nfr-summary.jsonl`.

- **Co-located:** admission-api and checkout-api share cores 6–9.
- **Isolated:** each API gets its own pair of cores.

The total number of cores is the same in both.

| | Reserve p99 (runs 1/2/3) | Reserve p50 | Pay p99 | Poll p99 | Sold | Oversold / reconcile / errors |
|---|---|---|---|---|---|---|
| Co-located | ≤ 200 / 200 / 200 ms | 10–25 ms | ≤ 500 ms | ≤ 2.5–5 ms | 100 ×3 | 0 / clean / 0, ×3 |
| Isolated | ≤ 2,500 / 500 / 500 ms | 10–1,000 ms | ≤ 500–1,000 ms | ≤ 2.5–10 ms | 100 ×3 | 0 / clean / 0, ×3 |

**Prediction refuted.** Giving checkout its own cores made reserves *slower* in every pair.
- **What the CPU samples show** (`loadtest/results/m8-nfr-stats.txt`): checkout-api is idle for most of the sale (p90 4 %), then **pins both of its cores (210 %)** in the burst of reserves right after admission releases buyers.
  - Co-located, it can borrow admission's cores at that moment.
  - Isolated, it can't, and the burst queues.
- **The real cause of M6's miss** is the burst of reserves meeting the CPU each reserve costs (about 7 transactions, TC-4), not interference from polling.
- **Linux containers on their own beat M6's macOS-host run**: reserve p99 ≤ 200 ms vs ≤ 1 s.

**NFR verdict, laptop:** reserve p99 < 100 ms is **still missed**, though closer: it's in the 100–200 ms bucket. The levers, in order:
1. less CPU per reserve (TC-4);
2. smoother release (the admission rate is already a knob);
3. *sharing* cores, or autoscaling, rather than partitioning them.

**Decision (D-044):** we don't partition cores between process roles of the same cell. Pooled capacity beats dedicated capacity for bursty, uncorrelated loads (statistical multiplexing).

## TC-4: fewer transactions per reserve (break, fix, re-run)

**What changed** (decision log D-045):
- drop settings are cached per process, because they're frozen once a drop is scheduled;
- the idempotency pre-lookup is gone: the insert goes first, and a conflict means "retry";
- the hold's precheck now shares the first hold attempt's transaction.

The happy path goes from **5 transactions to 2**. While writing it we found a latent bug: two concurrent requests with the same idempotency key (a double-click) answered **500**. Insert-first fixes it. Two new tests fail on the old code or on a mutant:
- `test_concurrent_duplicate_requests_share_one_reservation`;
- `test_a_retry_never_releases_its_own_reservations_stock`.

**A/B** (`loadtest/m8_reserve.sh`; `loadtest/results/m8-reserve.txt`):
- the reserve call alone, at fixed arrival rates;
- checkout-api with 4 workers on 4 shared cores;
- each block starts with empty sale tables and a discarded warm-up;
- the image order alternates between repetitions;
- 2 repetitions of each.

The first attempt ran on 82,601 leftover rows with a fixed order, and its result was discarded (`m8-reserve-unfair.txt`).

| Commit | Rate | p50, old → TC-4 | p99 (2 reps), old → TC-4 |
|---|---|---|---|
| 0.2 ms | 100/s | 2.8, 2.9 → 2.6, 2.0 ms | 17, 46 → 23, 11 ms |
| 0.2 ms | 200/s | 2.4, 2.6 → 1.8, 1.8 ms | 31, 42 → 18, 30 ms |
| 0.2 ms | 400/s | 2.2, 2.5 → 1.6, 1.9 ms | 38, 64 → 63, 348 ms |
| 6 ms | 100/s | 13.1, 13.3 → 12.7, 12.7 ms | 31, 72 → 139, 38 ms |
| 6 ms | 200/s | 12.5, 13.2 → 13.5, 12.3 ms | 43, 105 → 63, 39 ms |
| 6 ms | 400/s | 17, 297 → 570, 14 ms | 1,087, 3,220 → 4,310, 1,191 ms |

No request failed in any of the 24 runs (no 409, 429, 503, 5xx or dropped connections).

**Reading it:**
1. **With fast commits, TC-4 cuts p50 by about 25 %**: the CPU and round trips of the 3 removed transactions.
2. **With slow commits, p50 doesn't move at all**, about 13 ms either way. That is **2 × the 6 ms commit**. The transactions TC-4 removed were all *read-only*, and read-only transactions don't wait for a durable commit. My earlier prediction that latency would add "≈ 7 × commit per reserve" counted transactions, not commit *waits*. The reserve path has exactly two: the hold, and the reservation insert.
3. **p99 is dominated by run-to-run noise** on this laptop: the same configuration varies 2–10× between repetitions. Neither image is reliably better at the tail.
4. **At 400/s with 6 ms commits, both images sit on a knee:** one repetition of each collapses (p50 300–570 ms), the other doesn't. That's metastable behaviour at saturation. With 4 workers and 6 ms commits, sustainable reserve capacity is **below 400/s**, and TC-4 doesn't move it, because it removed no commit waits.

**The remaining lever, and why we're not pulling it:** putting the hold and the reservation insert in **one** transaction would make it one commit wait instead of two. But they belong to two contexts (Inventory and Checkout), and ADR-0010 keeps their protocol network-safe precisely so Inventory can move to its own store (TC-5). Merging them saves about one commit time (6 ms) out of a 100 ms budget, and costs the boundary. **Rejected** (D-045).

**Reserve NFR (p99 < 100 ms), laptop verdict:**
- **Met at a steady ≤ 200/s per 4 workers in 14 of 16 runs**, including with 6 ms commits. The 2 misses (105 and 139 ms) are single-run tail spikes.
- **Missed during the full sale's burst:** ≤ 200 ms (Q2).
- **Missed past about 400/s per 4 workers.**

So the NFR holds when admission releases buyers at or below checkout's measured capacity. That is exactly what admission's release rate is for (ADR-0014, Little's Law).

## Q6. The database primary dies mid-sale (failover)

**Reproduce:** `loadtest/m8_failover.sh`. Raw data: `loadtest/results/m8-failover*`.

**Set-up:**
- M6's full sale: 2,000 buyers, 100 units, gateway 100–200 ms.
- Every role addresses the database by the name `db`. The primary replicates **synchronously** to the standby, so a commit is acknowledged only once the standby has it.
- **At T0 + 30 s:**
  1. the primary is killed with `kill -9`;
  2. the standby is promoted (`pg_promote()`);
  3. the name `db` moves to the standby, as a managed database's DNS record would.

**Predictions:**
- a short window of `503 Retry-After`, with no other errors;
- **no acknowledged sale lost**;
- 0 oversold, clean reconciliation, money matching orders.

**Result:**

| Check | Result |
|---|---|
| Failover time (kill → promoted → name moved) | **2 s** |
| Units | 100 / 100 sold, `available 0, held 0`, **0 oversold**, no audit problems |
| Reconciliation | **clean**, 0 open obligations |
| Money | **100 captured = 100 orders**; 5 failed captures (reverted and re-sold), 2 declined |
| Buyers | 100 bought, **0 errors, 0 gave up**, 2,407 client retries; client p99 100 ms |
| Server-side non-2xx | **2 × `503 Retry-After`** on `POST /checkout` during the switch (D-030). The two 404s came from the setup script polling for the pool before it existed |
| Tracebacks | **0** in every role |

**Why it works:**
- With synchronous replication, every reservation, hold and capture a client was told about was already flushed on the standby. There was nothing to lose, and the audit agrees.
- Connections to the dead primary failed once, answered 503, and were discarded (D-036's optimistic approach). The idempotent retry then reached the new primary.
- Nothing needed a manual repair.

**Not shown here (accepted gap):**
- a real managed database's DNS TTL, which can stretch the window to the provider's published 60–120 s. Clients that honour `Retry-After`, and idempotency, cover that window the same way;
- **asynchronous** replication. That would lose the last acknowledged commits, which is why Tier B requires synchronous replication for Inventory and Checkout.

## Q5. The CDN design for `/serving`, with nginx as the edge cache

**Reproduce:** `loadtest/m8_cdn.sh` (`loadtest/results/m8-cdn.txt`).

**Set-up:**
- nginx (`infra/cdn/`) in front of admission-api, caching `/serving` keyed on the path (the drop id) only.
- Every k6 request carries a random query string and a random header, to try to bust the cache.
- Origin traffic is counted by admission-api's own histogram.
- 30 s per run.

| Cache behaviour | Offered | Achieved | Hit ratio | **Origin req/s** | Client p99 |
|---|---|---|---|---|---|
| Request collapsing (`proxy_cache_lock`) | 5,000/s | 4,697/s | 99.67 % | 15.6 | 157 ms |
| Request collapsing | 10,000/s | 5,613/s | 99.54 % | 26.3 | 348 ms |
| No collapsing | 5,000/s | 4,922/s | 99.27 % | 36.1 | 80 ms |
| No collapsing | 10,000/s | 7,690/s | 99.65 % | 26.7 | 233 ms |
| **Stale-while-revalidate** (edge config) | 5,000/s | 4,959/s | **99.999 %** | **0.5** | 44 ms |
| **Stale-while-revalidate** (edge config) | 10,000/s | 8,076/s | **100 %** | **0.5** | 145 ms |
| **Stale-while-revalidate from the origin's header only** (after D-046) | 5,000/s | 4,363/s | 99.99 % | **0.5** | 245 ms |

The 10k rows are bound by the load generator: k6 and nginx have 2 cores each.

**Findings:**
1. **The cache key holds:** random query strings and headers never split or busted it.
2. **Prediction partly refuted.** We expected about 1 origin request/s per edge cache. With `max-age=1` alone, every expiry lets a *burst* of concurrent misses through, even with request collapsing, so origin load still grows with client concurrency (15–36 req/s).
3. **Stale-while-revalidate** makes origin load **flat (0.5 req/s) whatever the client rate**: at expiry the edge keeps serving the old copy while one background request refreshes it.
   - **The cost:** a client may see a counter up to about 2 s old. That's harmless, because the counter is only a UI hint and `/admit` re-checks on the server (ADR-0014).
   - **Why 0.5/s rather than 1/s:** nginx keeps time in whole seconds, so it refreshes about every 2 s.

**Decision (D-046):** `/serving` now sends `Cache-Control: public, max-age=1, stale-while-revalidate=2`. This puts the behaviour in the origin's contract rather than in each edge's configuration. The last row verifies that the header alone does it.

**Cost line (TC-3):** unchanged list-price arithmetic, about $180/h of CDN requests at Tier B. Stale-while-revalidate changes origin load, not the number of requests the CDN serves.

## Q4. Pre-queue joins per Redis core (TC-2's *k*)

**Reproduce:** `loadtest/m8_redis.py PORT...` (`loadtest/results/m8-redis.txt`).

**Set-up:**
- 6 host processes with 64 concurrent callers each run the production join Lua script (`RedisQueueStore.join`) directly.
- They target 1, 2 or 3 Redis 8 containers, each pinned to one core, with one drop per instance standing in for one TC-2 sub-queue.
- Going through admission-api would measure the API instead: about 3k joins/s on 4 workers.

| k | Total joins/s (2 reps) | Redis CPU each |
|---|---|---|
| 1 | 37,565 / 34,018 | 75–85 % |
| 2 | 36,183 / 42,128 | 82–95 % |
| 3 | 43,296 / 45,665 | 55–65 % |

**Findings:**
1. **One Redis core handles about 34–38k joins/s** with the production script, at 75–85 % CPU. That's about **2× M3's 16–19k**, which was measured through the API.
2. **Scaling to k > 1 can't be measured here.** At k = 3 each Redis idles at 60 % while the total stays near 45k: the limit is the load generator plus Docker Desktop's port forwarding between macOS and its VM. Independent instances share nothing, so near-linear scaling is the expected behaviour, but it is an **accepted gap**, not a measurement.
3. **For TC-2:** Tier C's 50k joins/s bursts need **k ≥ 2** at 70 % utilisation per core (50k ÷ (0.7 × 36k)). Use **k = 4** for headroom and a power of two.

## Q7. The linearizability soak, and the M2 flake

**Reproduce:** `HOURS=6 ROUNDS=500 loadtest/m8_soak.sh`.

**Set-up:**
- The sharded adapter's linearizability test runs in batches of 500 rounds, with a new random seed per batch.
- Batches alternate between a fresh Postgres container (fast commits) and the M8 primary behind a 2 ms synchronous standby (slow commits, which change the interleavings).

**Before the fix** (`loadtest/results/m8-soak-before-fix.txt`):
- 9 batches passed, 1 failed: **round 46 of batch 3 raised `deadlock detected`**. It wasn't a wrong answer; the operation crashed.
- The saved history explained it. The slow hold path locks all shards in order, while multi-shard releases, commits, reverts and lease expiry lock them in any order. Postgres aborts one side of the cycle, and only transitions retried.
- **This is almost certainly the M2 failure that left no evidence.** Fixed in D-047, with a deterministic regression test.

**After the fix** (`loadtest/results/m8-soak.txt`, 6 hours overnight):
- 22:24 to 04:24, 551 batches per mode: **1,099 batches passed, 549,500 rounds, 0 wrong answers, 0 deadlocks**.
- 3 slow-mode batches (50, 137 and 276) errored in setup after about 1.6 s, before any round ran. The script kept only pytest's last line, so the cause wasn't recorded. A wrong answer would have saved a history, and none was saved. The script now counts these setup errors separately.
- Verdict: the M2 flake was the deadlock, and D-047 fixed it. Before the fix, one failure in 10 batches. After it, none in 1,099.

## The NFRs, restated after M8 (laptop)

| NFR (framing §5) | Target | M8 evidence | Verdict |
|---|---|---|---|
| Oversell | exactly 0 | **0** in all 19 M8 sales (Q2, commit-latency sales, the fault re-run, failover), every pgbench sweep, and the soak (Q7) | ✅ |
| Undersell | unreleased holds come back within TTL + grace | Every sale ends `held 0`; expired holds released and re-sold (for example, 15 in the fault re-run) | ✅ |
| Queue poll | p99 < 200 ms; never touches the inventory DB | Server p99 ≤ 2.5–10 ms in every sale. Behind a cache with stale-while-revalidate, **origin load is flat at 0.5 req/s** whatever the client rate (Q5) | ✅ |
| Reserve | p99 < 100 ms for admitted users | Met at a steady **≤ 200/s per 4 workers in 14 of 16 runs**, including 6 ms commits. During the full sale's burst: ≤ 200 ms. Above about 400/s per 4 workers: saturates | ⚠️ **Met when admission's release rate stays within checkout's measured capacity**, which is the design (ADR-0014). At laptop scale the burst at release still exceeds it. **Gap stated, not hidden** |
| Graceful degradation | never a 5xx | 0 × 5xx in every M8 run. A database failover mid-sale produced 2 × `503 Retry-After`; every fault ended clean | ✅ |
| Idempotency | retries never double-reserve or double-charge | A real double-click bug (500) found and fixed (TC-4). The fault re-run had 9,771 retries and 100 captures = 100 orders | ✅ |

**Accepted gaps** (no paid cloud, D-038):
- full Tier B volume, from separate generators;
- a cloud load balancer scaling up from idle;
- a real CDN's points of presence and its bill;
- a managed database's DNS time-to-live during failover;
- multi-instance Redis scaling past what the laptop's port forwarding can drive.

## Q3. Payment gateways' rate limits (desk research)

| | Stripe ([rate-limits](https://docs.stripe.com/rate-limits)) | Razorpay ([common errors](https://razorpay.com/docs/errors/common/)) |
|---|---|---|
| Account-wide | **100 req/s** in live mode (25 in sandbox) | Not published |
| Per endpoint | **25 req/s** by default; each API operation (for example `POST /v1/payment_intents`) counts as one endpoint | Not published |
| Concurrency | **50 requests in flight** in live mode | Not published |
| When limited | `429`, with a `Stripe-Rate-Limited-Reason` header | `BAD_REQUEST_ERROR`, "Too many requests" (HTTP status not stated) |
| Raising it | Stripe names "a flash sale" as a cause. For a large increase, ask support **at least 6 weeks ahead** | Ask support; reviewed case by case |

**What it means for us:**
- Each sale makes at least an authorise call and a capture call, on different endpoints. On default limits, **one merchant's gateway sells at most about 25 orders/s**.
- That is **80× below** the 2,000 holds/s we designed Inventory for (D-007).
- The 50-in-flight cap gives about 150 calls/s at our mock's 100–200 ms latency, so the per-endpoint limit binds first.

So the gateway, not our database, sets a drop's sell rate. TC-7 (pace admission by the merchant's gateway throughput) is **a Tier B requirement, not a Tier C one**. The reasons:
- Releasing buyers faster than the gateway can take their payments only turns stock into holds waiting to pay, while other buyers are told "sold out".
- Every gateway `429` becomes an UNKNOWN that the sweeper has to resolve.

Two things follow:
- **Before a big drop**, ask the merchant for their gateway limit and get it raised: weeks ahead, not on the day.
- **Admission's release rate** must be capped by the merchant's gateway limit, with Little's Law sizing the checkout population (TC-7).
