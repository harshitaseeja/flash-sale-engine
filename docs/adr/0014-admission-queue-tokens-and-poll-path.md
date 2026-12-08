# 0014. Admission: Redis queue, leased ticker, stock-aware release, signed tickets, cacheable poll path

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude (delegated, objective analysis)
- **Builds on:** D4 (randomised pre-queue, then FIFO), [ADR-0005](0005-modular-monolith-with-separate-process-roles.md) (admission-api isolation), [ADR-0007](0007-tech-stack.md) (poll-path research), [case-studies/README.md](../case-studies/README.md) §1–3

## Context

Admission is our core differentiator: a fair queue that knows about the stock. At Tier B there are
about 500k waiters, and polls arrive at about 50k req/s. Correctness (zero oversell) is
Inventory's job. Admission only has to be *approximately* right, and cheap (case-study
convergence #6).

## Decisions and the alternatives behind each

### 1. Where queue state lives: **Redis**, every key hash-tagged by drop (`adm:{<drop>}:…`)
- **Alternatives:**
  - Postgres: it's the source of truth for stock, but 50k polls/s would hit the same database as the hot inventory rows, which violates the NFR "polls never touch the inventory DB";
  - in-process memory: lost on restart, and not shared across admission-api instances.
- **Why Redis:** O(1) counters, atomic Lua scripts, and the queue being approximate tolerates Redis's weaker durability. The `{drop}` hash tag keeps one drop's keys in one Redis Cluster slot, so its scripts stay atomic if we shard Redis later (Tier C).
- **Accepted risk:** if Redis is lost, queue positions are lost. Stock is safe, because it's in Postgres. Recovery: re-open the drop and let buyers re-join, which is fair because the pre-queue reshuffles.

### 2. Queue model: a pre-queue set, shuffled once at T0, then a FIFO sequence
- Joins before `starts_at` go into a set. The first ticker pass after T0 shuffles them with `secrets.SystemRandom()`, which is unpredictable, so bots gain nothing from joining at a precise moment.
- **One Lua script assigns positions 1..n atomically, *and* appends any buyer who joined the pre-queue while the shuffle was being computed.** Without that, a join racing the shuffle would be lost.
- **Alternatives:**
  - pure FIFO: rewards bots for precise timing (Queue-it and Cloudflare chose randomisation, D4);
  - a lottery at the end: no stable position to show the buyer, which is worse UX.

### 3. Release: a ticker with a **leased leader**, advancing a serving counter
- One ticker per drop advances `serving` at the drop's `release_rate` per second (changeable live, with pause).
- **Leadership is a Redis lease:** `SET key owner NX PX 3000`, renewed every pass. If the leader dies, another ticker takes over within 3 s.
- **Alternatives:**
  - Postgres advisory locks: session-scoped, which breaks through PgBouncer in transaction mode (ADR-0007 §6);
  - a consensus system (etcd): heavy for one counter.
- **A duplicate leader after a pause is harmless:** advancing `serving` is idempotent-ish. Two leaders for one pass admit at most one extra tick's worth, and the stock-aware cap still bounds it.

### 4. Stock-aware cap: **admit only while published available stock exceeds outstanding admits**
- `outstanding` = admission tokens issued and not yet consumed or expired (a sorted set scored by expiry).
- Each pass, the ticker reads Inventory's snapshot (available, held, sold) through an Admission port, `StockSource`. The entrypoint wires it to the Inventory facade, so Admission never imports Inventory.
- Rule: `room = available − outstanding`. Advance `serving` by `min(rate × dt, room, waiting)`. When `available = 0` and `held = 0`, the state becomes **SOLD_OUT**, broadcast in the counter object.
- If holds are released, `available` rises and admission resumes on its own: our differentiator (case studies §3; Shopify v1/v2 kept people waiting 20 minutes after sell-out).
- **Alternatives:**
  - ignore stock (what Queue-it, Cloudflare and AWS do): waiters queue for nothing;
  - stop at "sold ≥ total": too late, because held units come back.

### 5. Tickets and admission tokens: **our own compact HMAC format**, standard library only
- **Queue ticket** (from join): `{drop, buyer, pos}`, signed. The browser keeps it and presents it at admit.
- **Admission token** (from admit): `{drop, buyer, max_units, exp}`, signed with the platform secret. Checkout verifies it with no network call (case-study convergence #2), and eligibility is baked in at issue (#3).
- **Alternatives:**
  - JWT through a library: a new dependency, plus algorithm-confusion pitfalls (`alg: none`, RS/HS mix-ups) for features we don't need;
  - opaque random tokens looked up in Redis: a network call to verify, on the checkout path.
- **Why our own:** one fixed algorithm (HMAC-SHA256), with constant-time comparison (`hmac.compare_digest`) and expiry checked on every verify.

### 6. Poll path: **a cacheable counter object, plus the position carried in the ticket**
- `GET /a/drops/{d}/serving` returns `{serving, state, poll_after_ms, prequeue_assigned, updated_at}` with `Cache-Control: public, max-age=1, stale-while-revalidate=2` (the `stale-while-revalidate` part was added after M8 Q5; decision log D-046). It's keyed by drop only, with no cookies or query parameters in the cache key.
- The browser compares `serving ≥ ticket.pos` itself. That comparison is **only a UI hint**: `POST /admit` re-checks on the server, is idempotent per buyer, and returns the same token while it's valid.
- `poll_after_ms` comes from the server, with jitter, and grows with the distance to the front.
- **Alternatives:**
  - per-buyer status polls to our servers (Queue-it): 50k req/s of origin traffic;
  - push over WebSockets (SeatGeek): 500k long-lived connections to hold.
- **Why:** it's AWS's reference design (research report, decision 7). With a CDN in front, origin load is about (edge caches ÷ TTL). Locally there's no CDN, so M3 measures the origin's own capacity for this endpoint, which is the worst case.

## Amendment 1 (2026-12-06, M3 experiment E1): count invitations, not just admissions

**What broke:** §4 counted only *admissions* as outstanding. Releasing a position gives the buyer
an invitation, but nothing is recorded until they call admit, which takes seconds because they
poll. Meanwhile every ticker pass saw the same `room` and released it again. With 2,000 waiters
and 100 units, `serving` ran to 2,000.

**Options:**
- (a) admit the first buyers to call admit, ignoring order: a stampede, which breaks fairness;
- (b) release only after confirming previous invitations were taken: stalls on buyers who walked away;
- (c) **record each released position as an invitation with a TTL, count open invitations as outstanding, and expire them so absent buyers pass their turn on.**

**Choice:** (c).
- Invitations live in `adm:{D}:released` (position → expiry); the TTL is 60 s, three maximum poll intervals.
- Admit is one atomic Lua script: it consumes the caller's invitation, or, if theirs expired, admits only while stock nobody has claimed remains. Otherwise it answers `turn_expired` (409).
- The ticker now publishes its stock snapshot into Redis each pass, so admit can decide this without Postgres.
- `serving` now means "turns given out" and can exceed the stock when buyers don't show up. That's correct.

**Known transient, removed in M4:** an admitted buyer who holds is counted twice until Checkout
consumes their admission.

## Amendment 2 (2026-12-06, found while preparing M7): no shuffle step at T0

**What was wrong:** §2 shuffled the whole pre-queue at T0 in one Lua script. Redis is
single-threaded, so while that script runs **every request for every drop on that Redis waits**.
Measured on this laptop:

| Pre-queue size | Fetching the members | The assignment script (Redis blocked) |
|---|---|---|
| 50k | 102 ms | 121 ms |
| 500k (Tier B) | 1,137 ms | **1,733 ms** |

That's a 1.7 s stall at the busiest moment of the sale, which breaks the poll NFR (p99 < 200 ms)
exactly at T0. The M3 tests used only 200 buyers, so they couldn't see it.

**Options:**
- (a) shuffle in chunks: still O(n) at T0, and the chunks race joins;
- (b) shuffle in the ticker and write positions with pipelines: the same data movement;
- (c) **draw each buyer's random priority when they join** (server-side, `secrets.randbits(52)`, so a bot can't pick it). The pre-queue becomes a sorted set ordered by that random score. At T0 the ticker only flips the "closed" flag. Positions are computed lazily: the buyer's rank among the scores, O(log n), or FIFO after the whole pre-queue for later joiners.

**Choice:** (c).
- **Same fairness:** a uniformly random order for the pre-queue, then FIFO, and the integration tests' τ ≈ 0 and FIFO checks still pass.
- **No T0 work:** closing a 500k pre-queue takes **0.25 ms**. A post-T0 position lookup has p50 0.22 ms and p99 1.2 ms.
- **No boundary race:** joining and closing are atomic scripts on the same Redis.

## Consequences

- **Good:**
  - Polls never touch Postgres
  - The admission-api process imports only `admission` and `shared` (enforced)
  - Admission stops itself at sell-out and resumes when stock returns
- **Bad:**
  - Queue state is not durable (accepted, see §1)
  - The ticket reveals the buyer's position (normal practice: AWS and Queue-it show it)
  - The cap can over-admit by up to one ticker interval's release between snapshots. Harmless: Inventory refuses with "sold out", and those buyers see a sold-out page.
- **Revisit when:**
  - M5 shows admit-endpoint abuse (rate limits go there)
  - Tier C needs per-region queues (M7)
