# Decision log

Smaller decisions that don't warrant a full ADR, newest first. Each records the options weighed,
the choice, and why. Significant, hard-to-reverse decisions get an ADR in [adr/](adr/) instead;
this log links to them.

Format: **D-NNN · title** (milestone, date): the options considered, the choice, and the reasoning.

---

**D-047 · Every multi-shard writer retries the deadlock victim; the M2 flake is explained** (M8, 2026-12-08)
- **Found by:** the M8 soak. Batch 3 (fast commits) failed with `deadlock detected` at round 46. Thanks to D-013's evidence capture, the history was saved this time (`.test-failures/linearizability-sharded-round46-…`). M2's unexplained failure, which left no evidence, is almost certainly the same bug.
- **Cause:**
  - the slow hold path locks every shard in shard order, and its comment claimed that meant "no deadlocks";
  - a multi-shard release, commit or revert, and lease expiry, lock shards in **any** order;
  - so the two can form a cycle. Postgres aborts one side. Transitions already retried the deadlock; the slow hold and lease expiry didn't, so the error escaped (a 500, or a failed sweeper pass).
- **Options:**
  - (a) make every writer lock in shard order: an extra `SELECT … ORDER BY shard FOR UPDATE` on every transition, which is the common, single-shard case;
  - (b) retry the deadlock victim everywhere (5 tries, then `LedgerBusy`), the pattern transitions already used.
- **Choice:** (b).
- **Why:** deadlocks happen only on the rare multi-shard path, so (b) costs nothing in the common case. Postgres detects the cycle for us, and the retried statement is idempotent.
- **Verification:** a deterministic regression test forces the cycle and makes the slow hold the victim (`test_slow_hold_survives_being_the_deadlock_victim`). It fails on the old code with the same error as the soak and passes now. Evidence files now also record the random seed, so any future failure can be replayed.

**D-046 · `/serving` asks edges for stale-while-revalidate** (M8, 2026-12-08; amends ADR-0014 §6)
- **Found by:** M8 Q5. With `max-age=1` alone, each expiry let a burst of concurrent misses through to the origin (15–36 req/s at 5–8k req/s of clients), even with request collapsing. With stale-while-revalidate it was flat at 0.5 req/s.
- **Options:**
  - (a) leave it to each CDN's configuration: it works, but it's easy to forget and differs per vendor;
  - (b) a longer `max-age`: fewer expiries, but staler counters for everyone, all the time;
  - (c) `stale-while-revalidate=2` in the origin's `Cache-Control`: a standard directive (RFC 5861) that nginx and major CDNs honour.
- **Choice:** (c).
- **Why:** origin load stops depending on how many people are polling, which is the whole point of caching the counter. The staleness (≤ about 2 s) only affects a UI hint, and `/admit` re-checks on the server.

**D-045 · TC-4 built: 5 transactions → 2 per reserve; the hold and the insert stay separate** (M8, 2026-12-08)
- **Measured:** reserve p50 −25 % with fast commits; **unchanged with 6 ms commits**. The removed transactions were read-only, so none of them waited for a commit. The reserve's two commit waits (hold, insert) remain. The tail and the saturation knee (< 400/s per 4 workers at 6 ms) didn't move.
- **Kept anyway, because:**
  - it fixed a real bug: a double-click with the same idempotency key answered 500;
  - it removes CPU and round trips per request;
  - the code is no more complex, because the retry handling became explicit.
- **Option rejected:** one transaction for the hold and the reservation insert, which would mean one commit wait. It couples Inventory's and Checkout's transactions, undoing ADR-0010's network-safe protocol and blocking TC-5 (Inventory in its own store), all to save about 6 ms of a 100 ms budget.
- **Lesson:** under synchronous replication, count **commit waits**, not transactions. Read-only transactions are cheap; each write commit costs a round trip to the standby.

**D-044 · Don't partition CPU between process roles of one cell; pool it** (M8, 2026-12-08)
- **Found by:** M8 Q2. Six interleaved sales, same harness and same total cores: reserve p99 was **≤ 200 ms co-located** (3 of 3), but ≤ 2.5 s / 500 / 500 ms with admission-api and checkout-api on separate cores. checkout-api idles at 4 % for most of a sale, then pins its cores (210 %) during the burst of reserves just after release.
- **Options:**
  - (a) dedicated cores (or machines) per role, which was ADR-0005's instinct and M6's hypothesis;
  - (b) shared cores within a cell, with each role's concurrency capped by its own shedder (D-033);
  - (c) autoscaling per role.
- **Choice:** (b) for the laptop and for sizing a cell. (c) where the platform allows it, because it's (b) with elastic capacity.
- **Why:** bursty loads that aren't correlated share capacity better than they partition it. When checkout bursts, admission is quiet, and vice versa. Dedicated capacity is still right for *isolation* (TC-1 cells, blast radius); it's wrong for *efficiency* inside one cell. M6's reserve miss was the burst meeting checkout's CPU cost per request, not interference from the polling storm. **ADR-0005's separate process roles stay:** they're about deploying and scaling independently, not about pinning cores.

**D-043 · Pacing by the merchant's payment-gateway limit moves from Tier C (TC-7) to Tier B** (M8, 2026-12-08)
- **Found by:** M8 Q3 desk research. Stripe's documented defaults are 100 req/s per account, **25 req/s per endpoint** and 50 requests in flight, and its docs name flash sales as a cause of rate limiting and ask for **6 weeks' notice** to raise them. Razorpay publishes no number; raising it goes through support, case by case.
- **Consequence:** on default limits one merchant sells at most about **25 orders/s**, 80× below the 2,000 holds/s Inventory was designed for (D-007). The gateway, not our database, sets a drop's sell rate.
- **Options:**
  - (a) keep it in Tier C, and let gateway 429s become UNKNOWNs. Safe (ADR-0015), but buyers wait, stock sits in holds that can't be paid for, and the sweeper does the work;
  - (b) cap admission's release rate at the merchant's gateway throughput, and add a per-merchant concurrency cap on gateway calls in Checkout;
  - (c) queue payments inside Checkout. That only moves the wait to after the hold, which ties up stock.
- **Choice:** (b), plus an operational rule: before a large drop, get the merchant's gateway limit confirmed and raised weeks ahead.
- **Why:** admission is the one place where waiting costs nothing: no stock is held, and nothing is half done. Little's Law gives the cap: buyers in checkout ≈ release rate × checkout time, so release rate ≤ the gateway's orders/s. Not built yet; it goes on the follow-up list with TC-7's design.

**D-042 · The shard count is sized from measured commit latency, not fixed at 16** (M8, 2026-12-08; amends ADR-0012)
- **Found by:** M8 Q1. One hot row runs at 77–86 % of 1 ÷ commit latency, and N shards at about 0.7 × N ÷ commit latency, until Postgres's CPU ceiling (about 3–4k holds/s on 2 cores). 16 shards stop meeting the required 4,000/s once commits take more than about 3 ms.
- **Options:**
  - (a) keep 16: fine on a fast local disk, too few on a synchronously replicated cloud database;
  - (b) a large fixed number (128): wasted CPU, and slower below the CPU ceiling (64 was often slower than 32);
  - (c) size it: **shards ≥ target holds/s × commit latency ÷ 0.7**, rounded up to a power of two, using commit latency measured on the target database.
- **Choice:** (c). 16 stays the default for local runs.
- **Why:** the measured curve gives the formula directly. Over-sharding costs CPU, which is the other limit. Add Postgres CPU first when the CPU ceiling binds.

**D-041 · Separate the CPUs by containerising the roles, not by a second machine** (M8 plan, 2026-12-06)
- **Question:** M6's reserve p99 miss (≤ 1 s) is blamed on 2,000 polling buyers sharing CPUs with checkout. How do we test that without separate machines?
- **Options:**
  - (a) a second computer on the LAN: real separation, but no second machine is assumed;
  - (b) cap the Docker VM's CPUs and leave the apps on macOS: macOS can't pin processes to cores, so the apps still float;
  - (c) one app image, each role in its own container with its own `cpuset` inside the Docker VM.
- **Choice:** (c).
- **Why:** it's the only free option that removes contention *and* moves the APIs onto Linux's listen backlog, another M6 open item. **Limit:** the VM's virtual CPUs float between macOS performance and efficiency cores, so results are compared co-located vs isolated on the same harness, three runs each, never as absolute numbers.

**D-040 · Emulate commit latency with a synchronous standby behind a latency proxy** (M8 plan, 2026-12-06)
- **Question:** the cloud run's first question was commit latency on a real network disk. How do we answer it for free?
- **Options:**
  - (a) slow the disk itself (`dm-delay`): not available inside Docker Desktop's VM;
  - (b) Postgres `commit_delay`: the wrong mechanism. It waits so that commits can batch, and it does nothing when few backends are committing;
  - (c) `pg_sleep` inside test transactions: holds locks, but skips group commit and the WAL path;
  - (d) a synchronous streaming standby whose replication connection goes through Toxiproxy with a latency toxic;
  - (e) a free-tier cloud VM: one real point on a tiny instance.
- **Choice:** (d) for the curve. (e) is optional, as calibration (04 §4).
- **Why:** with `synchronous_commit = on`, every commit waits for a round trip to the standby while still holding its row locks. That is exactly the cost a Multi-AZ database adds, and group commit still applies. A curve at 0–8 ms answers the real question ("what does commit latency do to us?") for any disk, which one rented point can't. The same standby also gives us a failover fault (04 §3.5).

**D-039 · Client IP comes from a fixed number of trusted hops, counted from the right** (M8 plan, 2026-12-06)
- **Found by:** planning where the API would sit behind a CDN and a load balancer. `RequestGuard.client_ip` reads the **left-most** `X-Forwarded-For` entry. Every proxy *appends* to that header, so the left-most entry is whatever the client sent: **anyone can choose their own IP and escape the per-IP limits** (ADR-0016).
- **Options:**
  - (a) left-most entry (today): spoofable;
  - (b) right-most entry: correct behind exactly one proxy, wrong behind a CDN plus a load balancer;
  - (c) `trusted_proxy_hops: int`: take the entry that many places from the right; 0 means use the socket's address;
  - (d) parse a provider-specific header (`CloudFront-Viewer-Address`, `CF-Connecting-IP`): exact, but ties the code to one vendor.
- **Choice:** (c). Production behind a CDN and a load balancer is 2. Load tests set one more hop, explicitly, so that k6's per-buyer addresses count.
- **Why:** it is correct for any proxy chain we configure, and it can't be forged beyond the hops we trust. Our M6 load tests relied on the spoofable behaviour, which is how the bug hid: the harness needed it, so nobody questioned it. Implement in 04 §3.0, with a test that a forged left-most entry is ignored.

**D-038 · No paid cloud: validate at zero spend, by curves instead of a single full-size point** (M8 plan, 2026-12-06; **replaces ADR-0007 §11's M6 cloud runs**)
- **Constraint:** Harshit: this is a learning project and no money is spent.
- **Options:**
  - (a) the paid run: costed at about $130, AWS Mumbai, 3 sessions. Ruled out by the constraint;
  - (b) free credits or always-free tiers for the whole run: small instance types only (for example AWS's free plan), so not Tier B either. It also needs a new account and a card on file;
  - (c) skip validation and write the retrospective now: leaves M6's open NFR and the commit-latency question unanswered;
  - (d) reproduce each *mechanism* on the laptop at small scale, measure how the result changes with the variable that matters (commit latency, CPU contention, cache TTL, Redis cores), and read the real environment's value off that curve from published figures. (b) is used optionally, for one calibration point.
- **Choice:** (d), plan in [04-validation-plan.md](04-validation-plan.md).
- **Why:** almost every cloud question was a question about a mechanism, and mechanisms reproduce at small scale. What doesn't reproduce is stated as an **accepted gap** (full Tier B volume, ALB warm-up, real CDN POPs, RDS DNS failover), not quietly dropped.

**D-037 · Benchmark at target scale before trusting a design that touches "all of X" at once** (M7 prep, 2026-12-06)
- **What happened:** ADR-0014's T0 shuffle passed every test at 200 buyers, but blocked Redis for 1.7 s at 500k (amendment 2).
- **Choice:** any single operation over a whole collection (a shuffle, a scan, "release everyone") gets a quick benchmark at the target tier's size before it's accepted.
- **Why:** correctness tests run at toy sizes by necessity, and O(n) work inside a single-threaded store is invisible until n is real.

**D-036 · No connection pre-ping on the API hot path; dead connections are handled optimistically** (M6, 2026-12-06; **supersedes D-031 for API processes**)
- **Found by:** measuring the reserve NFR in isolation (`loadtest/m6_reserve.sh`). With pre-ping, `POST /checkout` saturated at about 200 req/s (p99 2.6 s). Without it: p99 **86 ms** at 200/s, and 50 ms at 50/s. One reserve takes about 7 pooled connections, and each paid a ping.
- **Options:**
  - (a) keep pre-ping, the "pessimistic" approach: about 30× less reserve throughput;
  - (b) optimistic: no ping. A request on a connection killed by a DB restart fails once, SQLAlchemy discards that connection, the request answers `503 Retry-After` (D-030), and the client retries, which is safe because every request is idempotent;
  - (c) recycle pool connections on a timer: doesn't help with restarts.
- **Choice:** (b) for `checkout-api` (`db_pool_pre_ping=False`). The low-volume background roles keep pre-ping.
- **Why:** D-031 traded a large, constant cost for a small, rare benefit. I made D-031 earlier the same day without measuring it; this decision is the measured correction. The fault-injection re-run (Postgres restart mid-sale) verifies that (b) still ends clean.

**D-035 · Warm the database pool at startup** (M6, 2026-12-06)
- **Options:** (a) open connections lazily; (b) open the pool's connections in the app's lifespan.
- **Choice:** (b).
- **Why:** the drop's opening second is the worst moment to pay for connecting. Honest note: the warm-up was tested as the explanation for the reserve call's slow tail, and **didn't fix it** (pre-ping did, D-036). It stays because it's correct practice and costs nothing at runtime.

**D-034 · The sweeper gives a live request time to finish before stepping in** (M6, 2026-12-06)
- **Found by:** the NFR run. The sweeper drove a CAPTURING reservation while the buyer's request was finishing it. Both steps are idempotent, so the stock and money stayed right, but the slower writer's version conflict reached the buyer as a 500.
- **Options:** (a) row locks across gateway calls (rejected in ADR-0015); (b) accept occasional 500s; (c) give each actor its own lane.
- **Choice:** (c):
  - The sweeper leaves CAPTURING alone for 10 s after its payment started, and the same for fresh PENDING attempts (D-032).
  - A request that still loses a race reloads and **reports the current state** instead of erroring, since someone is finishing the job.

**D-033 · Load shedding sized per app with Little's Law** (M6, 2026-12-06)
- **Found by:** the NFR overload run. With one global cap of 500 in flight per worker, the shedder **never fired**. At 8,000 joins/s offered, goodput *fell* from about 2,000 to 1,290/s with p99 824 ms: the classic overload collapse.
- **Sizing:** in flight = rate × time in system.
  - admission-api is CPU-bound: about 500 req/s per worker at about 0.1 s gives about 50, so **64**.
  - checkout-api mostly waits on the gateway (about 0.6 s per pay), where requests in flight cost little CPU, so **256**.
- **Options:** (a) one global number; (b) per-app caps from Little's Law; (c) adaptive shedding on queueing delay (CoDel-style).
- **Choice:** (b) now. (c) is the better long-term answer: it adapts to the real service time instead of an estimate. Revisit with cloud measurements.

**D-032 · "Not found" at the gateway is not "declined"** (M6, 2026-12-06)
- **Found by:** process-level fault injection.
- **What happened:**
  - A buyer's request was still authorising when the sweeper asked the gateway about the same attempt. The gateway hadn't recorded it yet and answered 404.
  - The payments ACL mapped 404 to DECLINED. The authorisation then succeeded, and the request's save hit a version conflict (500).
  - Nobody ever looked again, so **an authorised payment was left with no order**.
- **Options:**
  - (a) keep 404 = declined and make the sweeper wait longer, which only narrows the window;
  - (b) never conclude anything from 404, which leaves "crashed before sending" unresolved forever;
  - (c) keep "not found" as its own outcome, and let the aggregate decide from the attempt's age.
- **Choice:** (c), plus three supporting changes:
  1. 404 → `NOT_FOUND`. The Reservation treats it as UNKNOWN while the attempt is under 60 s old (far beyond the 2 s request timeout), and as "never arrived" (declined) after that.
  2. A PENDING attempt younger than 10 s is left to its request; the sweeper doesn't race it.
  3. Unresolved attempts are still checked **after** the reservation is released, so a late success is found and voided.
  4. The request re-applies the gateway's answer after a version conflict instead of returning 500.
- **Why:** it's the "three outcomes of a remote call" lesson, applied one level deeper. *Not yet seen* is a third outcome too.
- A regression test fails on the old mapping and passes on the new one.

**D-031 · Connection pools check connections before use (`pool_pre_ping`)** (M6, 2026-12-06)
- **Options:** (a) no check, so after a Postgres restart every pooled connection fails one request; (b) a cheap ping when a connection is taken from the pool.
- **Choice:** (b).
- **Why:** the cost is one round trip per checkout of a connection. The alternative is one failed buyer request per dead connection after any database restart or failover, at exactly the moment the system is fragile. M6's Postgres-restart fault measures the effect.

**D-030 · A dependency outage is 503 with `Retry-After`; overload is 429; a bug stays 500** (M6, 2026-12-06)
- **Options:** (a) let connection errors surface as generic 500s; (b) map them to 429 like overload; (c) 503 `temporarily_unavailable` with `Retry-After`.
- **Choice:** (c).
- **Why:**
  - (a) makes a Redis blip look like our bug in monitoring, and gives clients no retry guidance.
  - (b) misleads: the client isn't sending too much.
  - (c) says exactly what happened and when to retry. The framing NFR's "never 5xx" is about *overload*, which stays 429. An outage is honestly a 503.

**D-029 · The chaos test is itself tested with mutants** (M6, 2026-12-06)
- **Options:** (a) trust a green property test; (b) deliberately break the code and require the test to fail.
- **Choice:** (b).
- **Why:**
  - The first version passed with **voids disabled**: its random walks rarely reached the lost-hold path.
  - With a targeted rule ("payment succeeds, answers lost"), time jumps past a full lease, and 60 examples of 40 steps, it now fails on two mutants: voids skipped (a payment left `authorized`) and hold releases skipped (reconciliation fails). It passes on the real code.

**D-028 · The abort switch is a CLI, not an HTTP admin endpoint** (M6, 2026-12-06)
- **Options:** (a) an authenticated admin API; (b) a local CLI that whoever holds Redis credentials can run.
- **Choice:** (b).
- **Why:** an HTTP endpoint that can stop every drop is a high-value target, needing its own auth, audit and rate limits. The operators who'd use it already have infrastructure access.
- The switch takes effect at admit immediately (not on the next tick). Buyers keep their positions, and checkouts already under way finish.

**D-027 · Overload is answered 429, not 503** (M5, 2026-12-06)
- **Options:** (a) 503 for shed load; (b) 429 with `Retry-After` for both rate limits and the concurrency shedder.
- **Choice:** (b).
- **Why:** the framing NFR says overload must never be a 5xx. 429 plus an exact `Retry-After` (from GCRA) tells clients precisely when to come back, and keeps monitoring's error rate meaning "broken", not "busy".

**D-026 · The HTTP edge is its own package (`flashsale.edge`)** (M5, 2026-12-06)
- **Options:** (a) in the shared kernel; (b) in `platform` (the outbox's package); (c) its own package.
- **Choice:** (c).
- **Why:** the shared kernel must stay framework-free. `admission-api`'s contract forbids `platform`, because it would pull in Postgres code. The edge needs FastAPI and Redis but no context. An import contract enforces that it knows no bounded context.

**D-025 · Fault injection by wrapping adapters, not with external tools** (M4, 2026-12-06)
- **Options:**
  - (a) Toxiproxy, or killing real processes (a new download, and timing-dependent);
  - (b) `FaultyGateway` / `FaultyLedger` wrappers that raise `InjectedCrash` before or after the real call, or turn its answer into UNKNOWN.
- **Choice:** (b) for the crash table.
- **Why:** every point in ADR-0010's crash table can be hit *deterministically*, including "the work happened but the caller never heard" (`crash_after`), which is the hardest case and the one process-kill tests hit only by luck. This is ADR-0005 rule 2 paying off: facades behave as if remote, so they can fail as if remote.
- Real process kills are left for M6.

**D-024 · `order.placed` reaches the merchant through composition in the wiring** (M4, 2026-12-06)
- **Options:** (a) copy `merchant_id` onto every Reservation; (b) Checkout calls Merchant; (c) the relay's handler looks up the drop's merchant through the Drop facade and calls the Webhook facade.
- **Choice:** (c).
- **Why:** Checkout stays ignorant of merchants (the independence contract holds), and no data is duplicated. The entrypoint is the one place allowed to know several contexts (ADR-0006 rule 3).

**D-023 · Webhooks: one delivery per endpoint through the outbox, auto-disable after 10, HTTPS only** (M4, 2026-12-06)
- **Options:**
  - (a) deliver inline in the request;
  - (b) one outbox event that posts to all of a merchant's endpoints;
  - (c) fan out into one outbox delivery per endpoint.
- **Choice:** (c).
- **Why:**
  - (a) makes the buyer's confirmation wait on the merchant's server.
  - (b) lets one bad endpoint block or re-send to the good ones.
  - (c) gives each endpoint its own retries and backoff.
- **Other rules:**
  - Auto-disable after 10 consecutive failures (Tito's documented number), so a dead endpoint stops consuming retries.
  - Signature `t=…,v1=HMAC(secret, t.body)`, with a 5-minute replay window on the merchant's side.
  - HTTPS only (localhost allowed), so the payload and signature can't be read or replayed off the wire.

**D-022 · Checkout sessions are signed tokens, not server-side sessions** (M4, 2026-12-06)
- **Options:** (a) a session table; (b) cookies backed by Redis; (c) an HMAC-signed `{reservation, buyer, exp}` token in `X-Checkout-Session`.
- **Choice:** (c).
- **Why:** there's no state to store or expire, verification needs no I/O, and it uses the same primitive as tickets and admission tokens (`shared.signed`). It's scoped to one reservation, so a leaked token exposes only that reservation.

**D-021 · After a payment timeout, ask the gateway immediately, in the same request** (M4, 2026-12-06)
- **Options:** (a) leave UNKNOWN for the sweeper; (b) one immediate status query, then leave it to the sweeper if it's still unknown.
- **Choice:** (b).
- **Why:** most timeouts are slow answers, not lost payments. In tests, the immediate query resolved the `tok_slow` case and confirmed the order without the buyer waiting for a sweep. The cost is at most one more timeout's worth of request time.

**D-020 · A lost hold releases the hold itself, rather than waiting for the lease sweeper** (M4, 2026-12-06)
- **Options:** (a) rely on Inventory's lease expiry (ADR-0010's backstop); (b) also record a RELEASE_HOLD obligation.
- **Choice:** (b).
- **Why:** reconciliation flagged "RELEASED but hold is active" until the next lease sweep. Release is idempotent, so (b) returns the stock immediately and makes every RELEASED reservation settle the same way. The lease stays as the backstop under the backstop.

**D-019 · Load-test clients retry dropped connections** (M3, 2026-12-06)
- **Options:** (a) count status-0 responses as product errors; (b) raise macOS's `kern.ipc.somaxconn` (a system setting); (c) have clients retry with jittered backoff, as browsers do.
- **Choice:** (c).
- **Why:** at 2,000 simultaneous clients, 958 requests got no response at all: the laptop's 128-entry listen backlog overflowed. The server logged nothing, because it never saw them. (b) changes the user's machine for a test. Retries model real clients and still record the count (`retried`).
- The cloud run in M6 must check the server's backlog settings.

**D-018 · Invitations expire after 60 s** (M3, 2026-12-06)
- **Options:** 15 s, 60 s, or 5 min.
- **Choice:** 60 s.
- **Why:** buyers poll every 1–20 s depending on distance (ADR-0014 §6). 60 s covers three maximum intervals, so an attentive buyer never misses their turn, while one who walked away blocks a unit for at most a minute.
- A buyer who returns late is still admitted if unclaimed stock remains (`turn_expired` otherwise).

**D-017 · Redis connections come from a blocking pool** (M3, 2026-12-06)
- **Options:** (a) redis-py's default pool, which *raises* when exhausted; (b) a blocking pool that waits up to 2 s for a free connection.
- **Choice:** (b).
- **Why:** the "joins racing the shuffle" test hit `MaxConnectionsError` with only 100 concurrent joins. In production that would be a 500 at the busiest moment. Bounded waiting at a shared resource is the same lesson as PgBouncer (D-004).

**D-016 · A minimal Merchant context arrives in M3, not M4** (M3, 2026-12-06)
- **Options:** (a) stub merchants inside Drop; (b) the real Merchant Integration context, but only what M3 needs: registration, an API key, and the buyer-token secret.
- **Choice:** (b).
- **Why:** buyer tokens (ADR-0013) need per-merchant secrets now, and merchant API keys guard the Drop endpoints. A stub inside Drop would have to be torn out in M4. Gateway connections and webhook endpoints still arrive in M4.
- **API keys:** stored as SHA-256 hashes, never in plain text. Lookup is by hash; the key is 32 random bytes, so there's nothing to brute-force.

**D-015 · One platform outbox, delivered by a polling relay to registered handlers** (M3, 2026-12-06)
- **Options:**
  - (a) an outbox table per context;
  - (b) one `platform.outbox` table that every context's adapters write to in their own transaction;
  - (c) direct calls between contexts (a dual write).
- **Choice:** (b).
- **Why:** the first event that crosses stores (`DropScheduled`: Postgres → Redis, ADR-0014) appears in M3. (c) is the dual-write problem. (a) multiplies relays for no isolation benefit: the outbox is plumbing, not domain. It lives in the `platform` schema, so no context's schema is shared.
- **Relay design** (ADR-0007 §7):
  - batched `FOR UPDATE SKIP LOCKED`;
  - **delete** delivered rows rather than flag them (Postgres-as-queue bloat);
  - at-least-once delivery, so every handler is idempotent;
  - a handler that keeps failing leaves its event in place with an attempt count and backoff, and later events still flow.

**D-014 · ADR-0005 rule 4 amended: drop-scoped keys are enough** (M3, 2026-12-06)
- **Options:** (a) put `merchant_id` on every Inventory and Admission row and key; (b) scope rows and keys by `drop_id`, and put `merchant_id` only on merchant-level tables.
- **Choice:** (b).
- **Why:** a drop belongs to exactly one merchant (the Drop context records it), so routing a tenant elsewhere later only needs a drop → merchant lookup. Copying `merchant_id` onto every hot row adds width and an invariant (it must match Drop's) for no capability. The rule's goal, "split tenants by routing, not migration", still holds.

**D-013 · The linearizability test writes evidence on failure** (M2, 2026-12-06)
- **Options:** (a) treat the one unexplained sharded failure as noise; (b) keep hunting with no new information; (c) make every future failure self-documenting.
- **Choice:** (c), after about 18,000 clean rounds and ruling out a shard-order deadlock.
- **Why:** intermittent concurrency bugs are found from evidence, not by rerunning. The failure is tracked as an open item in ADR-0012 and M6.

**D-012 · Unit pools run `ANALYZE` right after they're created** (M2, 2026-12-06)
- **Options:** (a) rely on auto-analyze; (b) `ANALYZE` in `create_pool`.
- **Choice:** (b).
- **Why:** measured at 9.6 tx/s for the first 10 s without it, and 6,400 tx/s at once with it.

**D-011 · The Inventory sweeper is a use case plus a thin process role** (M2, 2026-12-06)
- **Options:** (a) a Postgres scheduled job (pg_cron); (b) a sweep inside each API request; (c) `sweep_once()` in the application layer, with a loop in `entrypoints/sweeper.py`.
- **Choice:** (c).
- **Why:**
  - (a) adds an extension and puts domain timing in the database;
  - (b) makes request latency pay for the backstop, and it stops when traffic stops;
  - (c) is testable with a fake clock, safe to run as several instances (expiry is a guarded statement), and keeps working if a pass fails.
- A partial index on active holds' `lease_until` (migration 0004) keeps the global "who is due?" query cheap.

**D-010 · Store comparisons run in pgbench, not through the API** (M2, 2026-12-06)
- **Options:** (a) compare stores through the HTTP API with k6; (b) compare them in `pgbench` with the same SQL.
- **Choice:** (b).
- **Why:** in M1 and M2 the API saturated at about 1,500 holds/s on this laptop whatever was behind it: direct or PgBouncer, 4 or 8 workers. The database ran 6–8k/s. API runs would measure the laptop, not the store. API runs stay for correctness (oversell audits) and end-to-end latency.

**D-009 · The unit pool never answers "sold out" from a SKIP LOCKED miss alone** (M2, 2026-12-06)
- **Options:**
  - (a) Shopify's behaviour: a SKIP LOCKED miss means sold out;
  - (b) confirm with a plain snapshot count, retry if units exist, and answer "busy" after 5 tries.
- **Choice:** (b).
- **Why:** (a) tells buyers "sold out" while a unit is only *locked* by a claim that may roll back. That answer can't be explained by any legal order, so it isn't linearizable. (b) costs one extra cheap read, and only on the miss path.

**D-008 · Sharded holds wait on one random eligible shard; fragmentation falls back to taking from several shards** (M2, 2026-12-06)
- **Shard pick:**
  - (a) `SKIP LOCKED` across shards: buyers never wait, but when every eligible shard is locked they fall to the slow path, which serialises *everything*;
  - (b) wait on one randomly chosen eligible shard: waiting is spread across N rows, as sharding intends.
  - Choice: (b).
- **Fragmentation:**
  - (a) answer "sold out" when no single shard fits;
  - (b) lock all shards in shard order and take units from several.
  - Choice: (b), because (a) breaks the reference model (ADR-0003 all-or-nothing). The model-based test caught exactly that when the fallback was disabled: 2 units in 2 shards, hold 2, "sold out".
- **Before the slow path:** a lock-free snapshot sum. If it says "not enough", answer "sold out" without locking anything. That keeps the sold-out flood off the slow path (M1 finding 4).

**D-007 · Target hold rate: design for 2,000 holds/s per drop, require 4,000/s** (M2, 2026-12-06)
- **Options:** (a) size Inventory for the 50k req/s spike; (b) derive the rate from what Admission lets through.
- **Choice:** (b), using Little's Law on a 50,000-unit Tier B drop: about 100 holds/s average, 10× burst, 2× safety margin, then 2× headroom.
- **Why:** only admitted buyers hold, so sizing for the poll spike over-engineers the hot path by about 25×. The assumptions are listed in [m2-choose-inventory-store.md](experiments/m2-choose-inventory-store.md) §1, so they can be challenged.

**D-006 · Local check script instead of hosted CI** (M2, 2026-12-06)
- **Options:** (a) push to GitHub and use Actions; (b) a local `./check.sh` that runs lint, format, types, import contracts and tests.
- **Choice:** (b).
- **Why:** the repo is deliberately local-only (no remotes). `./check.sh --315` adds a Python 3.15 test run (ADR-0007 §1). It hasn't been run yet, because it needs the 3.15 interpreter.

**D-005 · Real-disk commit latency is deferred to M6; M2 emulates it** (M2, 2026-12-06, with Harshit)
- **Options:** (a) rent a cloud VM now; (b) emulate a slow flush with `pg_sleep` while holding locks, and measure for real in M6.
- **Choice:** (b).
- **Why:** no spending until M6. The emulation captures the mechanism (lock held for longer). It ignores group commit, which would only help the multi-row layouts.

**D-004 · PgBouncer from our own image** (M2, 2026-12-06, with Harshit)
- **Options:** (a) a community image (`edoburu/pgbouncer`); (b) `debian:trixie-slim` plus Debian's package; (c) no pooler.
- **Choice:** (b), which gives PgBouncer 1.24.1.
- **Why:** trusted sources only; 1.24 has prepared statements on by default.
- **Result:** no hot-row cost, 6–20% *more* throughput at 32–128 clients (it caps real connections, so fewer writers fight over the row), and zero prepared-statement errors with asyncpg's cache on.

**D-003 · Linearizability checker written in Python (not Porcupine)** (M1, 2026-12-06)
- **Options:** (a) export histories to Porcupine (Go); (b) a small Wing & Gong search in Python.
- **Choice:** (b).
- **Why:** it's one language, it reuses the `StockPool` model directly, and our histories are small (30 operations). It has its own tests (`tests/support/test_linearizability_checker.py`). It found a real bug on its first run.

**D-002 · Guarded transitions re-run when the read-back contradicts them** (M1, 2026-12-06)
- **Options:** (a) answer from the read-back; (b) do the state read inside the same statement; (c) retry the guarded statement when the read-back says it should have matched.
- **Choice:** (c).
- **Why:** (a) is the bug that was found. (b) doesn't work at READ COMMITTED, because after a lock wait the UPDATE sees the latest version while the read uses the statement's snapshot. (c) is simple and bounded (5 attempts, then "busy").

**D-001 · The naive adapter is kept as a permanent negative control** (M1, 2026-12-06)
- **Options:** (a) delete it after M0; (b) keep it with strict `xfail` marks.
- **Choice:** (b).
- **Why:** it proves the concurrency and linearizability tests can still detect the bug they exist for. If it ever "passes", strict mode fails the run.
