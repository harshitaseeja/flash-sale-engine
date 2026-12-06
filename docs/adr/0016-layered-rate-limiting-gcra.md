# 0016. Layered rate limiting: GCRA per identity, a generous IP floor, a concurrency shedder

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude (delegated, objective analysis)
- **Evidence:** M5 research (Stripe "Scaling your API with rate limiters"; Cloudflare on sliding windows and on CGNAT; Brandur on GCRA; OWASP Bot Management cheat sheet; DataDome scalping report)

## Context

M5 must stop a few clients from consuming capacity meant for everyone (joins, admits,
checkout) without hurting real buyers. Our framing NFR also says overload must be shed with an
explicit answer, never a 5xx.

## Decisions and the alternatives behind each

### 1. Algorithm: **GCRA in a Redis Lua script**, using Redis's own clock

| Algorithm | State per key | Burst behaviour | Accuracy | Verdict |
|---|---|---|---|---|
| Fixed window (GitHub) | 1 counter | Up to 2× at window edges, then a lockout | Coarse | ✗ |
| Sliding window (Cloudflare) | 2 counters | Smoothed | About 0.003% error (approximate) | Fine, but approximate |
| Token bucket (Stripe) | 2 fields (tokens, last refill) | Configurable | Exact | Fine |
| **GCRA** (redis-cell) | **1 timestamp** | Configurable | Exact, and gives an exact retry-after | ✓ |

GCRA's known weakness is that it needs a consistent clock across nodes. Calling `TIME` inside the
script makes Redis the single clock (ADR-0007 §8). We use our own 15-line script rather than the
redis-cell module (described by its maintainer as "best effort" maintenance, and needing a server
module). Verified: 200 concurrent requests against a burst of 25 allow exactly 25.

### 2. Keys, in layers (Stripe and OWASP): **identity first, IP as a generous floor**

- **Per buyer** (the merchant-signed identity, ADR-0013), the primary key:
  - join: 20/min, burst 10
  - admit: 30/min, burst 10
  - checkout start: 10/min, burst 5
- **Per client IP, a floor only:** joins 300/min, burst 100. Generous because mobile carriers put many real users behind one IP: Cloudflare found such IPs rate-limited 3× more often despite mostly human traffic, and South Asia has among the highest users-per-IP ratios. Scalpers rotate millions of residential IPs anyway (DataDome: 3.2M IPs in one operation), so a strict IP limit hurts humans more than bots.
- **Per process, a concurrency shedder** (Stripe's concurrent-requests limiter): more than N requests in flight on a worker means new ones are answered `429 Retry-After` at once. This keeps a saturated worker serving the requests it already has, instead of slowing everyone down.
- **Alternatives:**
  - IP-only limits: hits CGNAT users and barely touches proxy farms;
  - per-endpoint global limits: one abuser exhausts everyone's quota.

### 3. Overload answers are 429 with `Retry-After`, never 5xx
- The framing NFR: shed with an explicit answer, never a 5xx.
- A rate-limit denial and a shed request both return `429` with an exact `Retry-After` (from GCRA), so clients back off precisely instead of hammering.
- **Alternative:** 503 for shedding, which is semantically fine but violates our own NFR and reads as an outage in monitoring.

### 4. Fail open, with a kill switch
- If Redis errors during a limit check, **allow** the request and log it.
- Limits are on by default and can be turned off by setting (`rate_limits_enabled`).
- **Why (Stripe's rollout advice):** a limiter outage must not become a full outage. Correctness never depends on limits, because Inventory and Checkout enforce every invariant themselves.
- **Alternative:** fail closed, which makes Redis a single point of total failure for the waiting room.

### 5. Client IP: trust `X-Forwarded-For` only when configured
- Behind a CDN or load balancer the socket address is the proxy, so we read the left-most `X-Forwarded-For` entry, but **only** if `trust_forwarded_for` is set.
- Otherwise any client could pick its own IP. Locally, the abuse experiment sets it to simulate many IPs.

## Consequences

- **Good:**
  - Abusers are throttled per identity
  - Shared-IP humans are mostly unaffected
  - Overload degrades into explicit retries
  - A limiter failure can't take the site down
- **Bad:**
  - One Redis round trip per limited request (about 0.2 ms locally)
  - Limits are guesses until real traffic is measured. They're configuration, not code.
  - **IP limits don't stop proxy farms; nothing here does on its own.** That's the identity layer's job (ADR-0013) plus friction (ADR-0017).
- **Revisit when:** M6 shows the limiter's Redis load matters (move to local token buckets with periodic sync), or real traffic data suggests different numbers.
