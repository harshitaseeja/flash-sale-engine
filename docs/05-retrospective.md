# 05 · Retrospective: flash-sale engine (project 1)

- **Date:** 2026-12-08
- **Scope:** M0–M8, built and validated on one laptop at zero spend (D-038).
- **Size:**
  - about 6,100 lines of application code and 3,300 lines of tests (182 tests, including model-based, linearizability and chaos tests);
  - 19 ADRs, 47 logged decisions, 40 learnings;
  - experiment reports M0–M8 with raw data.

## 1. What we set out to do, and where we landed

**Goal (framing):** sell limited stock to a crowd at Tier B (about 500k waiting buyers, about 50k req/s), with **zero oversell**, **no double charges**, and **no 5xx under overload**.

| NFR | Verdict | Evidence |
|---|---|---|
| Zero oversell | ✅ | 0 in every run: M0's naive baseline aside, every sale, fault run, failover, pgbench sweep and the linearizability soak |
| Undersell (holds come back) | ✅ | Every sale ends with `held 0`; expired holds are released and re-sold |
| Queue poll p99 < 200 ms, never touching the inventory DB | ✅ | Server p99 ≤ 2.5–25 ms. Behind a cache with stale-while-revalidate, origin load is flat at 0.5 req/s (M8 Q5) |
| Reserve p99 < 100 ms | ⚠️ | Met at a steady ≤ 200/s per 4 workers (14 of 16 runs, including 6 ms commits). Exceeded during the burst at release (≤ 200 ms). Holds when admission releases within checkout's capacity, which is the design |
| No 5xx under overload | ✅ | 0 × 5xx in about 370k overload requests (M6) and in every M8 run. Outages answer `503 Retry-After` |
| Idempotency | ✅ | No double charge in any fault run. A double-click bug was found and fixed in M8 |

**Accepted gaps** (no paid cloud):
- full Tier B volume, from separate machines;
- a cloud load balancer's warm-up;
- real CDN points of presence and the bill;
- a managed database's DNS time-to-live during failover;
- multi-Redis scaling past the laptop's port forwarding.

## 2. What worked, and why

1. **Build the naive version first and break it on purpose (M0).** A measured oversell made every later fix concrete, and the naive adapter stayed in the suite as a permanent negative control (D-001): if the tests ever stop catching it, the build fails.
2. **One referee per unit.** All correctness rests on one guarded SQL statement. Everything else (queues, caches, retries, sweepers) may be wrong or slow without ever overselling. That is why failover, `kill -9` and Redis freezes all ended clean.
3. **Three outcomes for every remote call** (yes, no, unknown), plus a sweeper that resolves the unknowns. It turned the scariest failures (timeouts, crashes between steps) into boring, retried obligations.
4. **Model-based and linearizability tests.** They found three real concurrency bugs that end-state checks would have missed: the read-back gap (M2), the orphaned authorisation (M6), and the deadlock victim (M8).
5. **Evidence capture for flaky failures** (D-013). M2's flake left nothing; with capture in place, M8's soak caught it with a full history, and a forced-interleaving test pinned it within the hour.
6. **Predictions written before measuring.** Several were wrong, and each wrong one taught something:
   - "isolate the CPUs" (pooling won);
   - "7 commits per reserve" (it was 2 commit waits);
   - "1 origin request per second per cache" (a burst at every expiry, until stale-while-revalidate).

## 3. What we'd do differently

1. **Count commit waits, not transactions.** We spent TC-4 removing read-only transactions, which don't wait on synchronous replication. A latency model per request (which steps wait on what) belonged in M2, before the optimisation.
2. **Benchmark hygiene from day one.** We lost runs to:
   - leftover rows (82k reservations skewing an A/B);
   - fixed run order;
   - cold starts;
   - a readiness check fooled by Docker's port forwarder.

   Every benchmark script should reset state, warm up, alternate order and fail loudly on setup errors. M8 ended up there; M1 should have started there.
3. **Our own defences broke the harness** (rate limits and proof-of-work against k6, M6), and the harness workaround hid a real bug: the spoofable `X-Forwarded-For` (D-039). When test tooling needs a security exception, write down what the exception would mean in production.
4. **Unmeasured "obviously right" defaults cost the most:**
   - `pool_pre_ping` cut throughput 30× (D-036);
   - a global load-shedding cap never fired (D-033);
   - a T0 shuffle blocked Redis for 1.7 s at 500k (D-037).

   The rule we adopted: measure anything on the hot path, and benchmark anything O(n) at the target n.
5. **Ask the business limits early.** The payment gateway's rate limit (about 25 orders/s per merchant by default on Stripe) is the real ceiling of a drop's sell rate. We found it in M8 desk research; it belonged in the M0 framing.

## 4. What changes at 10× and 100×

The full argument is in [03-tier-c-design.md](03-tier-c-design.md) (ADR-0019); M8's numbers sharpen it.

| Pressure | Tier B (built) | 10× (Tier C) | 100× (Tier D) |
|---|---|---|---|
| Polls | CDN in front of `/serving` | Edge verification of tickets and proof-of-work (TC-3); stale-while-revalidate keeps the origin flat | Push over edge sockets once per-request CDN cost dominates |
| Joins | One Redis core (34–38k/s, M8 Q4) | Pre-queue sharded over k = 4 Redis cores (TC-2) | Regional queues |
| Inventory | Sharded Postgres; shards sized from commit latency (D-042) | Inventory in its own store per cell (TC-5); shard count about 64 at 6–10 ms commits | Dedicated counter service or Redis gate for mega-drops; regional stock quotas with escrow |
| Reserve | 2 transactions, 2 commit waits (TC-4) | More workers per cell; pooled, not partitioned (D-044) | Cells per region |
| Payments | Three outcomes, a sweeper | **Pacing by the merchant's gateway limit (D-043): needed already at Tier B** | Per-merchant payment queues negotiated with gateways |
| Blast radius | One stack | Cells per merchant group (TC-1) | Cells per country |

## 5. Not done (follow-ups, in priority order)

1. **Gateway-limit pacing (D-043):** a per-merchant gateway limit setting, admission's release rate capped by it, and a per-merchant cap on concurrent gateway calls. It's a Tier B requirement we documented but didn't build.
2. **A free-plan cloud calibration** (04 §4): one real network-disk commit-latency point for the M8 curve.
3. Tracing (ADR-0018), deferred since M6.

## 6. Next

The showcase site: a static case study with the domain code running in the browser (Pyodide), replays of measured runs, and the architecture explorer. Then project 2.
