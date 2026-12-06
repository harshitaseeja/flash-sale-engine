# Experiment M6 (local): prove it on this laptop

- **Date:** 2026-12-06
- **Scope:** the local half of M6. The cloud runs (real disks, separate machines, a CDN, 1.5× Tier B peak) come later, by agreement.
- **Design:** [ADR-0018](../adr/0018-observability-metrics-logs-now-tracing-later.md) (observability), decision log D-028 to D-032

## 1. Process-level fault injection

**Reproduce:** `loadtest/m6_faults.sh`. **Raw data:** `loadtest/results/m6-faults-*`.

The full M4 journey (2,000 buyers, 100 units, gateway latency 100–200 ms) ran while a script did
the following mid-sale:

| Time after T0 | Fault |
|---|---|
| +10 s | `kill -9` the **sweeper** (restarted 20 s later) |
| +15 s | `kill -9` **ticker A** (restarted 20 s later); ticker B is running |
| +25 s | `kill -9` the **outbox relay** (restarted 15 s later) |
| +50 s | `kill -9` **ticker B** (never restarted; A must carry the drop) |
| +60 s | **restart Postgres** |
| +90 s | **freeze Redis for 5 s** (`docker pause`) |

### Run 1: our own defences blocked the load generator
All 2,000 joins were refused: 1,894 × `429` from the per-IP floor (every k6 request came from
one Docker IP) and 106 × `403` (proof-of-work on by default). The M5 controls worked, against our
own tooling. **Fix:**
- every simulated buyer sends its own `X-Forwarded-For`, trusted by the API as it would be behind a CDN;
- load-test drops set `pow_bits=0` (M5 measured proof-of-work's cost separately).

### Run 2: correct stock, but one orphaned authorisation, which is a real bug
- 100 sold, 0 oversold, reconciliation clean.
- **But one payment was left `authorized` with no order**, and two `pay` requests returned 500.
- **Root cause** (decision log D-032): while a buyer's request was still authorising, the sweeper asked the gateway about the same attempt and got **404** (not recorded yet). The payments ACL called that **DECLINED**. The authorisation then succeeded, the request's save hit a version conflict, and nobody ever looked again.
- **Fixed** in four places: "not found" stays unknown until the attempt is 60 s old; the sweeper leaves a fresh attempt to its request; unresolved attempts are checked even after release; and a version conflict re-applies the answer instead of returning 500.
- A regression test fails on the old mapping. Separately, 986 waiting buyers stopped polling on the Redis freeze's `503`; real clients honour `Retry-After`, and now the k6 buyers do too.

### Run 3: clean

| Check | Result |
|---|---|
| Units sold | **100 / 100**, `available 0, held 0`; **0 oversold** |
| Reconciliation | **clean**, 0 open obligations |
| Money | **100 captured = 100 orders; 0 left `authorized`**; 5 failed captures (reverted and re-sold), 5 declined |
| Buyers | 100 bought, 12 abandoned (released after X, re-sold), **1,883 told `sold_out`**, **0 errors, 0 gave up** |
| Retries absorbed | 5,580 (dropped connections, 429s, 503s during the outages) |
| Ticker failover | Ticker A carried the drop after B was killed for good; both logged and survived the Postgres restart and the Redis freeze |
| Crashed process roles | Every killed role restarted and resumed with no manual repair |

## 2. NFRs, measured locally (laptop-relative)

### Predictions (written before the run)

1. **Oversell: exactly 0** (it has been 0 in every correct run since M1).
2. **Queue poll (`/serving`):** server-side p99 **≤ 25 ms** at up to about 10k req/s. Beyond capacity, the answers become **429s from the shedder and dropped connections, never 5xx**.
3. **Reserve (`POST /checkout`):** server-side p99 **≤ 100 ms**: the hold is one sharded statement plus the reservation insert.
4. **Pay** is dominated by the mock gateway's 100–200 ms latency, three calls in sequence: p99 around **600 ms – 1 s**. That isn't an NFR, but it's worth knowing.
5. **Overload never yields 5xx** (the framing NFR): only 2xx, 4xx and 429, plus connection-level drops from the macOS listen backlog, which the server never sees.

### Results

**Reproduce:**
- `loadtest/m6_nfr.sh`: the sale with server-side p99s, then overload;
- `loadtest/m6_reserve.sh`: the reserve call in isolation.

Server-side percentiles come from Prometheus histograms, so each is a bucket's upper bound ("≤").

| NFR (framing §5) | Target | Measured on this laptop | Verdict |
|---|---|---|---|
| Oversell | exactly 0 | **0** in every run: 4 full sales, 3 fault-injection runs, 25,000+ chaos and linearizability rounds | ✅ |
| Queue poll | p99 < 200 ms; never touches the inventory DB | server p99 **≤ 5–25 ms** during a sale. Client p99 6 ms at 5k/s, 12 ms at 10k/s, 95 ms at 20k/s offered (with shedding). It touches Redis only (an import contract, ADR-0005) | ✅ |
| Reserve (`POST /checkout`) | p99 < 100 ms for admitted users | **In isolation: p99 50 ms at 50/s, 86 ms at 200/s** ✅. At 500/s: p99 1.7 s (past 4 workers' capacity). **During the sale, sharing the CPUs with 2,000 polling buyers: p99 ≤ 1 s** ❌ | ✅ by design, if admission's release rate is within checkout capacity and admission-api runs on separate machines (ADR-0005). **To be confirmed in the cloud** |
| Graceful degradation | overload never 5xx | **0 × 5xx in about 370,000 overload requests.** The excess is answered 429; outages answer 503 Retry-After (D-030) | ✅ |
| Idempotency | retries never double-reserve or double-charge | 9,922 client retries in the last fault run: 100 captures for 100 orders, no double charges. Covered by tests | ✅ |

### Three things the measurements changed

1. **The shedder never fired** at one global cap of 500 in flight per worker, and at 8,000 joins/s goodput *collapsed* to 1,290/s with p99 824 ms. Sized per app by Little's Law (D-033), goodput at the same overload is **about 4,300/s with p99 137 ms**, and the excess gets 429s.
2. **`pool_pre_ping` cut reserve throughput about 30×** (D-036). It was my own unmeasured choice earlier today (D-031), and the isolated measurement reversed it. Dead connections after a restart are now handled optimistically, with 503 plus an idempotent retry, verified by re-running the Postgres-restart fault: **0 errors, 0 tracebacks, money matching orders**.
3. **A request racing the sweeper** produced a 500 when the sweeper won (D-034). The sweeper now gives live requests 10 s, and the loser reports progress instead of failing.

### Capacity figures for sizing (laptop-relative; inputs for the cloud plan)

| Path | Per worker (about) | Notes |
|---|---|---|
| `/serving` | about 2,500–4,000 req/s | Redis `HMGET`; a CDN in front makes this mostly irrelevant (ADR-0014 §6) |
| `/join` | about 500–1,000 req/s | HMAC plus a Lua script |
| `POST /checkout` (reserve) | **about 75–100 req/s** | About 7 DB transactions plus 3 Redis calls per request. **Top performance follow-up:** fold the idempotency lookup, drop lookup and hold precheck into fewer transactions |
| One drop's inventory (sharded, DB only) | 6,000–14,000 holds/s | M2. Not the bottleneck |

**The binding constraint on this laptop is the reserve path's per-request work, not the database.**
Admission's release rate is how the system stays inside it: set it, per drop, below checkout's
capacity (Little's Law, ADR-0014).

## 3. What stays open for the cloud run

- **Real-disk commit latency**, which sets the shard count (ADR-0012).
- **Reserve p99 with admission-api on separate machines**, which is the NFR's real test.
- A CDN in front of `/serving`; Linux listen backlogs; 1.5× Tier B peak; **at least two runs** (ADR-0007 §11).
- Tracing (ADR-0018).
- The one unexplained sharded linearizability failure (M2) and the unexplained client errors (M4 run 2, two; the M6 NFR run, one). None of them affected correctness checks. Error reasons are now always saved.
