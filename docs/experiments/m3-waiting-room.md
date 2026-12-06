# Experiment M3: the waiting room

- **Date:** 2026-12-06
- **Design:**
  - [ADR-0013](../adr/0013-buyer-identity-merchant-vouched-tokens.md) (buyer identity)
  - [ADR-0014](../adr/0014-admission-queue-tokens-and-poll-path.md) (queue, ticker, stock-aware cap, tokens, poll path)

## Questions

1. **Fairness:** are pre-queue buyers admitted in an order unrelated to when they joined, and post-T0 buyers in exactly the order they joined?
2. **Stock-awareness:** with 100 units and 2,000 waiters, does Admission stop near the stock, broadcast "sold out", and resume when holds are released?
3. **Poll path capacity:** how many `/serving` polls per second can one admission-api handle on this laptop with no CDN in front (the worst case), and at what p99?
4. **Join capacity:** how fast can buyers join (signature check plus a Redis Lua script)?

## Predictions (written before any M3 code)

1. **Fairness:**
   - Kendall's τ between join order and admission order is about **0** for the pre-queue (only randomness ties them);
   - it's exactly **1** for post-T0 joiners;
   - every pre-queue buyer is admitted before every post-T0 buyer.
2. **Stock-awareness:**
   - admission tokens issued for a 100-unit drop stay **at or below about 100 plus one ticker step**, never anywhere near 2,000;
   - the state becomes `SOLD_OUT` within one ticker interval of the last hold being committed;
   - releasing holds re-opens admission within one interval.
3. **Poll path:**
   - `/serving` is one Redis `HMGET` plus JSON. Expect it to be the cheapest endpoint we have: several thousand req/s per worker, more than the hold path's about 1,500/s for the whole API;
   - p99 < 200 ms below saturation (the framing NFR).
4. **Join:** slower than `/serving` (HMAC verify, plus a Lua script that writes), but within 2× of it.

## Setup

All five process roles ran as real processes on this laptop:
- `checkout-api` and `admission-api` (4 uvicorn workers each)
- `outbox-relay`, `admission-ticker` and `sweeper`

Postgres 18 (16 shards), Redis 8 and PgBouncer ran in Docker, with k6 2.4.0 on its own CPUs.
Reproduce with `loadtest/m3_run.sh`. Raw data: `loadtest/results/m3-*`.

## Results

### Fairness and ordering (integration tests, real Redis)
- **200 pre-queue buyers:** positions were a permutation of 1..200, with Kendall's τ against join order inside ±0.2 (≈ 0).
- **50 post-T0 buyers:** positions exactly 201..250, in join order.
- **100 joins racing the T0 shuffle:** all got unique positions; none lost.

### E1: 2,000 buyers, a 100-unit drop, release 50/s, the full journey (join → poll → admit → hold → buy)

| Run | Admitted | Bought | Oversold | Final `serving` | Notes |
|---|---|---|---|---|---|
| 1 (original design) | 96 | 96 | 0 | **2,000** | **Bug:** turns given out but not yet taken weren't counted, so each pass re-released the same room |
| 2 (with invitations) | 80 | 80 | 0 | 80 | Runaway fixed. 947 "errors" were dropped connections (see below) |
| 3 (plus client retries) | 83 | 83 | **0** | 83 | **0 errors**; 2,195 dropped connections absorbed by retries |

**Why runs 2–3 stopped short of 100:** buyers who were admitted and then held were counted
twice: once as an admission not yet consumed, and once in `available`'s decrease. Only Checkout
can say "this admission became a hold", and Checkout doesn't exist until M4. So admission
advanced in 120 s waves, as admissions expired. In M4, Checkout consumes the admission at hold
time, the double count lasts milliseconds, and **E1 is re-run there**.

### E2: the `/serving` counter (cacheable; measured with no CDN, the worst case)

| Offered req/s | Achieved | p50 | p99 | Failed |
|---|---|---|---|---|
| 2,000 | 2,000 | 0.5 ms | 3.8 ms | 0% |
| 5,000 | 2,566–4,955 | 0.8–1.0 ms | 14–79 ms | 0% |
| 10,000 | **9,857** | 1.5 ms | **46 ms** | 0% |

### E3: joins (verify the buyer token's HMAC, then one Lua script)

| Offered req/s | Achieved | p50 | p99 |
|---|---|---|---|
| 1,000 | 1,000 | 1.3 ms | 13 ms |
| 2,000 | 1,999 | 2.9 ms | 25 ms |
| 4,000 | 3,982 | 4.6 ms | 36 ms |

## Predictions vs results

1. **Fairness: τ ≈ 0 for the pre-queue, exact FIFO after T0, pre-queue first.** ✅
2. **Stock-awareness: tokens ≤ stock plus one step, sold-out within one interval, resume on release.** ✅ in the integration tests. ❌ **in the first real run**: the runaway release, caught only by running real buyers. Fixed by counting invitations (ADR-0014 amendment 1), with regression tests.
3. **`/serving` is the cheapest endpoint, several thousand req/s per worker, p99 < 200 ms.** ✅ About 9,900 req/s on 4 workers with p99 46 ms, about 6× the hold path's ceiling in M1/M2. One admission-api instance with no CDN would need about 5 instances (laptop-relative) for 50k req/s. With a 1 s CDN cache it needs one origin request per edge cache per second.
4. **Join within 2× of `/serving`.** ✅ Join sustained 4,000/s at p99 36 ms. We didn't push it to its ceiling.

## What we learned

- **A unit test can only check the rules you thought of.** The policy function was right; what "outstanding" *meant* in the store was wrong. Only real buyers, who take time to notice their turn, exposed it.
- **The macOS listen backlog (128) drops connections when 2,000 clients connect at once.** The server never saw those requests. Real clients retry, so ours do too. Production Linux hosts use a much larger backlog; that goes on M6's cloud checklist.
