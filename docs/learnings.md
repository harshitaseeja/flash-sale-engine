# Learnings log

Concepts we picked up along the way, in our own words, newest first.

<!-- Format: ## Concept — one-paragraph explanation, where it showed up, link to ADR/code -->

## Ordered locking only protects you from other ordered lockers

The classic deadlock rule is "always take locks in the same order". Our slow hold path did:
it locked every shard in shard order, and its comment proudly said "no deadlocks". But other
writers (releasing a multi-shard hold, expiring leases) updated the same rows in whatever order the
query plan chose. One ordered party doesn't make a cycle impossible; *every* party must agree. The
alternative is to accept that deadlocks happen, let the database detect them (Postgres aborts one
victim after `deadlock_timeout`), and **retry the victim**, which is safe when the operation is
idempotent. We chose retries, because the ordered alternative costs an extra locking query on every
common single-shard operation. The bug hid for a week because it needed a rare interleaving. Only a
long soak with saved evidence caught it, and only a test that *forces* the interleaving pins it down.
Showed up in: M8 Q7, decision log D-047.

## Pooling beats partitioning for bursty work

We expected giving the checkout API its own CPU cores to fix its slow tail, because surely the
waiting room's polling storm was stealing its CPU. It made things worse. Checkout is idle most of a
sale, then needs everything at once for a few seconds after a release. On shared cores it borrows
the waiting room's idle capacity at that moment; on dedicated cores it queues. This is
**statistical multiplexing**: bursty, uncorrelated loads on a shared pool need less total capacity
than the same loads in separate boxes. Partition for *isolation* (one tenant can't hurt another);
pool for *efficiency*. Separately: when you benchmark, **reset state between runs and alternate the
order**. Our first A/B had 82,601 leftover rows from earlier runs, and the second contender always
ran on the bigger tables.
Showed up in: M8 Q2 ([m8-local-validation.md](experiments/m8-local-validation.md)), decision log D-044.

## X-Forwarded-For: trust it from the right, a fixed number of hops

Each proxy a request passes through *appends* the address it received the request from to
`X-Forwarded-For`. So the header reads left to right as "whatever the client claimed, …, what my
proxies saw". Only the entries your own proxies added can be trusted, and those are the last ones.
Reading the **left-most** entry, as our guard did, lets any client pick its own IP and walk
around per-IP rate limits. The fix is to know how many proxies you run (CDN plus load balancer = 2)
and take the entry that many places from the right. Ours hid because the load test *needed* the
spoofable behaviour to give each simulated buyer its own IP: a harness convenience became a
production hole.
Showed up in: decision log D-039, planning the move behind a CDN ([04-validation-plan.md](04-validation-plan.md)).

## Single-threaded stores turn O(n) into "everyone waits"

Redis runs one command (or Lua script) at a time. That's what makes our scripts atomic, and it's
also why a script that touches half a million entries stops *every* other client for its whole
duration: 1.7 s in our measurement, at T0, the busiest second of a sale. The fix was to move the
randomness to where the work is naturally spread out: each buyer gets a random priority when they
join, so "closing" the pre-queue at T0 is a flag flip (0.25 ms). Find the work your design
concentrates into one moment, and spread it over the moments that are already happening.
Showed up in: ADR-0014 amendment 2, decision log D-037.

## Measure your own "obviously right" decisions

Turning on connection pre-ping (check each pooled database connection before use) sounded like
pure robustness, and I decided it without measuring (D-031). Measuring the reserve call in
isolation showed it cut throughput about 30×: one request takes about 7 pooled connections,
and each paid a ping. The optimistic alternative (let a dead connection fail once, answer
503, and let the idempotent client retry) was then re-verified under a real database restart:
zero errors. The cost of robustness has to be weighed against how often you actually need it,
and against what else already covers that case.
Showed up in: decision log D-036, M6.

## Shed load by Little's Law, or the shedder never fires

Our load shedder refused new requests above 500 in flight per worker. At 8,000 joins/s offered,
throughput *collapsed* from about 2,000/s to 1,290/s with p99 at 824 ms, and the shedder never
triggered. Little's Law said why: about 1,300 req/s × 0.1 s is only about 35 requests in flight
per worker, so the work queued in the event loop instead of in our counter. Sized from the
service's own rate and target latency (64 per worker for the CPU-bound admission-api, 256 for
the gateway-bound checkout-api), the same overload gave about 4,300/s of useful work at p99
137 ms, with the rest told 429. A limit nobody ever reaches isn't a limit.
Showed up in: decision log D-033, M6.

## "Not found" is not "no"

We'd learned that a remote call has three outcomes: yes, no, unknown. Fault injection found a
fourth disguise of "unknown": asking the gateway "did this payment happen?" and hearing "I've
never heard of it". That's a definite answer about *now*, not about the future. The authorise
request was still on its way and landed a moment later. Treating "not found" as "declined"
orphaned an authorised payment. The rule: absence of evidence becomes evidence of absence only
once enough time has passed that nothing could still be in flight (here 60 s, against a 2 s
request timeout). Until then, it's unknown.
Showed up in: M6 fault injection, decision log D-032.

## Health of the parts isn't health of the whole: inject faults into real processes

Ten in-process crash tests and a chaos property test (all green) still missed a race that needs
two *separate processes* (a buyer's request and the sweeper) talking to a slow gateway at once.
`kill -9`, database restarts, a frozen Redis, and two tickers fighting for leadership, all during
a live sale, are what found it. In-process fault injection proves your recovery logic.
Process-level fault injection proves your timing assumptions.
Showed up in: [loadtest/m6_faults.sh](../loadtest/m6_faults.sh).

## Test your tests: mutation checks

A property test that throws random operations at a system and stays green might be proving
nothing: maybe it never reaches the interesting paths. Our chaos test passed with the "void the
payment" step deliberately disabled, because random walks almost never produced an authorised
payment whose lease had expired. The cure is to break the code on purpose (a *mutant*) and
require the test to fail. Then improve the test until it does: here, a rule aimed at the rare
path, plus wider time jumps. Mutation testing measures the tests, not the code.
Showed up in: [test_chaos.py](../tests/checkout/test_chaos.py), decision log D-029.

## Proof-of-work prices identities; it doesn't prove humans

Making every queue join solve a hash puzzle bound to the buyer's identity turns "how many
identities can a bot register" into "how many CPU-seconds can it spend". Measured: 16 bits cost
humans 21 ms and barely slowed a one-core bot (73.5% of the queue). 18 bits halved the bot's share
(42.5%) for under 0.25 s. 20 bits got it to 17% but cost humans over a second at p95. The exchange
rate is the same on both sides, so a bot with 100 cores, a GPU, or a long pre-queue window simply
pays it. The puzzle is a price, not a proof. The real defence is making identities expensive
upstream: the merchant's accounts.
Showed up in: [m5 experiment](experiments/m5-abuse-controls.md), ADR-0017 amendment 1.

## GCRA: rate limiting with one number

GCRA stores a single timestamp per subject, the "theoretical arrival time" of the next request
at the allowed rate. A request is allowed if it isn't earlier than that time minus the burst
allowance; allowing it pushes the time forward by one interval. It behaves like a continuously
refilling token bucket, but there's no refill to write, and it gives an exact retry-after for
free. Its classic weakness (it needs one consistent clock) disappears if the check runs inside
Redis using Redis's own `TIME`. 200 concurrent requests against a burst of 25 let exactly 25
through.
Showed up in: [ratelimit.py](../src/flashsale/edge/ratelimit.py), ADR-0016.

## Rate-limit identities, not just IPs

A strict per-IP limit punishes the wrong people. Mobile carriers put many real users behind one
shared IP (Cloudflare: such IPs are rate-limited 3× more often), while scalpers rotate millions of
residential proxy IPs. Our IP rule is a generous floor (it still cut a free bot from 22,043 to 995
identities in M5). The real limits are keyed on the merchant-vouched buyer identity.
Showed up in: ADR-0016, M5 S1.

## Test the composition, not just the parts

Every unit and integration test passed while the real `checkout-api` had no checkout routes at
all. Two scripted edits had silently matched nothing, and the formatter then removed the
"unused" imports, so lint stayed green too. The tests built facades directly, so none of them
ever touched the composed app. The first M4 load test found it: 0 orders, a 404 on
`POST /checkout`. The fix was cheap: one test asserting each app's published OpenAPI routes, and
one end-to-end journey over HTTP through the real apps. A second lesson about tooling: a scripted
find-and-replace that doesn't assert it matched is a silent no-op waiting to happen.
Showed up in: [test_entrypoint_routes.py](../tests/test_entrypoint_routes.py), M4.

## "Authorised" doesn't always mean "held"

Card networks separate *authorise* (reserve the funds) from *capture* (move them). We designed
around that, so that a buyer who lost their unit would never see a charge. Then the research
showed that on Razorpay, which covers most Indian buyers, an "authorised" payment has **already
left the buyer's account**. There is no void, only a fee-free auto-refund days later, and UPI
has no general-purpose hold at all. The same API word means different money movements on
different rails. The design survived, because the port's `void` means "make sure this never
becomes a sale, as cheaply as possible", but its promise to buyers had to be made smaller.
Verify the semantics of an external system before designing around its vocabulary.
Showed up in: [ADR-0009](adr/0009-authorize-then-capture.md).

## Decide, then act: obligations make crashes boring

Checkout never calls Inventory or the gateway and *then* records what it did. It first records
the decision as an **obligation** (release the hold, void the payment, revert the sale) in the
same save as the state change, and then carries it out. If it dies in between, the obligation
is still there, and the sweeper does it. Every obligation is idempotent, so doing it twice is
harmless. That's why ten crash-injection points all recovered to the right state with no special
recovery code: recovery is just "run the normal step again".
Showed up in: [reservation.py](../src/flashsale/checkout/domain/reservation.py), ADR-0015.

## Reconcile: check invariants instead of trusting the protocol

ADR-0010 argued, on paper, that Checkout and Inventory can never disagree for long. A
reconciliation job checks it in practice: every CONFIRMED reservation has a COMMITTED hold, every
COMMITTED hold has a reservation, and so on. On its first run it found a real gap: a lost hold
left its stock active until the next lease sweep. Protocols are arguments; reconciliation is
evidence. Run it after every test, and periodically in production.
Showed up in: `CheckoutFacade.reconcile`, decision log D-020.

## Test the crash *after* the call, not just before it

"The process died before calling Inventory" is easy: nothing happened, so retry. The hard case
is "Inventory did the work and the process died before hearing about it": the world changed,
but our records don't show it. Wrappers that crash *after* the real call (`crash_after`)
reproduce that deterministically. It's only safe because every step is idempotent (commit
twice returns SOLD twice, not an error), so the sweeper's retry converges.
Showed up in: [test_crash_recovery.py](../tests/checkout/test_crash_recovery.py).

## Released isn't claimed: count what you've promised, not just what's been taken

Our waiting room admitted buyers only while `available − admitted > 0`. But advancing the queue
*promises* a turn before the buyer claims it: they're polling, and arrive seconds later. Every
pass in between saw the same room and promised it again, so a 100-unit drop "invited" all 2,000
waiters. The fix is to treat promises as first-class: record each invitation with an expiry, and
count open invitations as spoken for. Any system that hands out rights to a scarce resource has
this shape (coupons, seat offers, rate-limit tokens): the window between "offered" and "taken" must
be accounted for.
Showed up in: [ADR-0014 amendment 1](adr/0014-admission-queue-tokens-and-poll-path.md), M3 E1.

## Tests check the rules you wrote; experiments check the world you didn't imagine

Admission's policy function had 12 passing unit tests and the store had 20 passing integration
tests. Both were right about what they checked. Only 2,000 simulated buyers, each taking a few
seconds to notice their turn, exposed that "outstanding" was defined wrongly. That's why every
milestone here ends with an experiment, not just a green test run.
Showed up in: M3.

## The listen backlog

When a server calls `listen()`, the operating system queues connections the application hasn't
accepted yet. The queue's maximum is set by the OS (128 by default on macOS). A burst of new
connections larger than that gets dropped *before the application sees it*: no log line, no error,
just clients that time out. At a flash sale's opening second this is a real failure mode. Tune it
on servers (Linux `net.core.somaxconn`), and make clients retry with jitter.
Showed up in: M3 E1 (958 dropped connections at 2,000 simultaneous buyers).

## Sharded counters

One hot counter row can only be changed by one transaction at a time, and each change keeps the
row locked until its commit is durable. So one row manages at most about 1 ÷ commit latency
writes per second, however many servers you add. Splitting the counter into N rows ("shards")
gives N independent locks.

The price:
- reading the total means summing N rows;
- a request needing more than one shard holds can't be served by any single shard (**fragmentation**), so you need a fallback that takes from several shards, or you'll wrongly answer "sold out".

We measured about N× scaling (8 shards ≈ 8×, 32 shards ≈ 28×) under a slow disk.
Showed up in: [ADR-0012](adr/0012-inventory-store-sharded-postgres-counters.md).

## `SKIP LOCKED`, and why it decays

`SELECT … FOR UPDATE SKIP LOCKED` lets each worker grab rows nobody else has locked, so workers
never wait for each other. It's the classic Postgres work-queue trick, and Shopify's inventory
design. But every claimed row leaves a dead index entry behind (Postgres MVCC keeps old versions
until vacuum). Later scans step over a growing graveyard, and throughput sank 33% within 60 s in
our test. Queues built this way need aggressive vacuum, partitioning, or rows that are deleted
rather than updated.
Showed up in: [m2 experiment](experiments/m2-choose-inventory-store.md) §4.3.

## Statistics are part of performance

Postgres picks a query plan from table statistics. A table that just received 2M rows has none
until `ANALYZE` runs, so the planner guessed badly and a fresh unit pool ran at 9.6 tx/s, against
11,000+ once analysed. Anything that bulk-loads and is queried immediately should `ANALYZE` itself.
Showed up in: M2, decision log D-012.

## Emulations lie in specific ways; measure the emulation itself

We emulated a 1 ms disk flush with `pg_sleep(0.001)` while holding the lock. Measuring the
emulation showed it actually held locks for about 4.3 ms (sleep overshoot plus extra round trips).
The conclusions still held, because the winner cleared the target under a *harsher* condition,
but we only know that because we measured the emulation instead of trusting its parameter.
Showed up in: M2 §4.2.

## A connection pooler can *raise* hot-row throughput

PgBouncer was expected to be neutral for a hot row. It was 6–20% faster at 32–128 clients,
because its 40 real connections cap how many writers fight over the row's lock. Bounding
concurrency at a contended resource beats letting everyone pile in; it's the same lesson as M1's
"throughput falls past 8 writers".
Showed up in: M2 §4.1.

## READ COMMITTED: each statement sees its own snapshot

At Postgres's default isolation level, a *transaction* doesn't get one consistent view of the
data; each *statement* gets a fresh snapshot. Our guarded `commit` ran
`UPDATE holds … WHERE state = 'active'`, matched nothing because the hold's INSERT hadn't
committed yet, then ran `SELECT state` a moment later and saw `active`. Two statements in one
transaction saw two different worlds. The code concluded "not moved, but active, so refused",
and refused a perfectly valid hold.

Every other test passed: the model test (one operation at a time), the end-state concurrency
tests, and the CHECK constraints. Only the **linearizability check**, which asks whether every
individual answer can be explained by some legal order, caught it. The fix: when the read-back
says the guarded statement *should* have matched, run it again instead of answering from the
read-back.
Showed up in: [postgres_guarded.py](../src/flashsale/inventory/adapters/postgres_guarded.py), M1.

## Pessimistic vs optimistic concurrency control

- **Pessimistic** (`SELECT … FOR UPDATE`): assume conflict. Lock first, so others wait. You never
  redo work, but the lock is held for as long as your transaction runs, including every network
  round trip and every line of Python in between.
- **Optimistic** (`REPEATABLE READ` / `SERIALIZABLE`): assume no conflict. Run freely, and the
  database aborts you at write time if someone else changed what you read, so you retry. Cheap
  when conflicts are rare; under a flash sale on one row, conflicts are *constant*. Most of the
  work is thrown away, and retries add even more contention. In M1's in-process test, 300 buyers
  produced 9–15 requests that gave up after 10 attempts.
- **Neither**: make the check part of the write (`UPDATE … WHERE available >= n`). There is
  nothing stale to protect, so no lock across round trips and no retries.

## Race bugs get worse exactly when you're busiest

A race window is the time between "read" and "write". How many requests overlap inside it is
Little's Law again: in flight = arrival rate × time in system. When the system slows down
(a spike, a GC pause, a saturated pool), time in system grows, more requests overlap, and a race
that was rare becomes the norm.

In M0 the same 1,000 req/s oversold by 183 units at 1 ms median latency, and by 3,651 units when
p99 latency spiked to 621 ms. A second lesson: the lost update corrupted the counters themselves,
which kept saying `held = 100`. Only adding up the hold records showed the truth. **Audit against
the records, never against the counter you suspect.**
Showed up in: [experiments/m0-naive-oversell.md](experiments/m0-naive-oversell.md).

## Open vs closed load models (coordinated omission)

A **closed** load generator runs a fixed number of virtual users, and each waits for its reply
before sending again. When the server slows down, the generator automatically sends *less*, so the
slowest moments get the fewest samples and the reported p99 looks far better than what real users
felt. Gil Tene named this **coordinated omission**. Real flash-sale traffic is **open**: buyers
keep arriving (and refreshing harder) no matter how slow the server is. Use an arrival-rate
generator (k6's arrival-rate executors, wrk2) that sends N requests a second regardless of
response time, and record latency in HdrHistograms.

Also: don't run the load generator on the same machine as the system under test. The two compete
for CPU, and that can change which design looks faster, not just the absolute numbers.
Showed up in: [ADR-0007](adr/0007-tech-stack.md) §11.

## Linearizability

A concurrent system is **linearizable** if every history of overlapping operations can be
explained by *some* one-at-a-time order of those operations that respects real time: if A
finished before B started, A comes first. Checking only end-state totals ("sold ≤ total")
catches gross overselling but misses wrong individual answers, such as a hold reported as
successful that never took stock. A linearizability checker takes the recorded history
(who called what, when it started and finished, what it returned) and searches for a valid
ordering against the reference model.
Showed up in: [ADR-0007](adr/0007-tech-stack.md) §10, [ADR-0006](adr/0006-hexagonal-per-context-ddd-where-it-pays.md).

## Where the aggregate pattern stops working

A DDD aggregate is loaded, modified in memory, and saved, so its rules can be checked in plain
code. That quietly assumes **low contention**. When thousands of requests per second hit the
same aggregate (one drop's stock), load, modify, save becomes the lost update. The only fixes
are a row lock (everyone waits in line) or optimistic versioning (most requests fail and retry),
and both collapse under that load.

For hot data, the invariant has to be enforced by the store in **one atomic step** (a guarded
`UPDATE`, or a Lua script). The domain model doesn't disappear; it becomes the **specification**
(a reference model) that the store code is tested against. The aggregate pattern stays the right
tool where each instance is touched by one user at a time, like a buyer's `Reservation`.
Showed up in: [ADR-0006](adr/0006-hexagonal-per-context-ddd-where-it-pays.md).

## Model-based testing

Write a simple, obviously correct in-memory version of a component (the **reference model**).
Then let a property-testing library (Hypothesis) generate thousands of random operation sequences
and run each one against both the model and the real implementation, asserting that they always
agree and that the invariants hold after every step. It finds edge cases nobody thought to write
a test for, and it lets you swap implementations (Postgres to Redis) with evidence that behaviour
didn't change. Concurrency needs separate stress tests, since the model runs one step at a time.
Showed up in: [ADR-0006](adr/0006-hexagonal-per-context-ddd-where-it-pays.md) (Inventory adapters).

## Modular monolith and process roles

"Monolith vs microservices" hides two separate choices: **how the code is split** (modules or
repos) and **how it's deployed** (one process type or several). A modular monolith is one codebase
with enforced module boundaries, started through several entrypoints (**process roles**). Each
role scales and crashes on its own. That gives most of what people want from microservices,
independent scaling and contained failures, without network calls between our own modules or a
pipeline per service.

What keeps a later split cheap:
- **Data ownership.** One schema per module, with no cross-module joins or foreign keys.
- **Facades that act as if they were remote.** Plain data in and out, and idempotent calls.

Skip those and you get a "distributed monolith": separate services that still have to deploy
together because they share tables.
Showed up in: [ADR-0005](adr/0005-modular-monolith-with-separate-process-roles.md).

## Three outcomes of a remote call

Every call to another system (a gateway, another context, another store) ends in one of
**three** outcomes, not two:
- **Success.**
- **Failure.**
- **Unknown:** a timeout, a 5xx, or a dropped connection. The other side may or may not have done the work.

"Unknown" is the dangerous one. Treating it as failure leads to double actions, such as charging
twice or releasing a sold unit. Treating it as success leads to phantom actions. The right move is
to **ask** (query the status) and then **retry with the same idempotency key**, so the retry can't
do the work twice. A design isn't finished until each of the three has a written answer.
Showed up in: capture after authorisation ([ADR-0010](adr/0010-inventory-owns-leased-hold-checkout-owns-reservation.md) §3d).

## Leases and the single referee

When two systems can't change together in one transaction, two ideas replace atomicity:
- **A lease** is a claim that expires on its own unless it's completed. If the claimant crashes, nobody has to clean up; the resource comes back by itself. That gives a **known upper bound** on how long things can be wrong.
- **A single referee** settles races. When "the buyer paid" and "the hold expired" happen at almost the same moment, exactly one system decides, atomically: Inventory's `commit` checks "still active and within its lease". Everyone else accepts its answer.

The third ingredient is **ordering**: when you can't avoid a failure window, choose the order of
steps so that the window you're left with is the cheap, invisible one. Commit, then capture,
leaves "a unit back in stock late". Capture, then commit, would leave "a buyer charged for nothing".
Showed up in: [ADR-0010](adr/0010-inventory-owns-leased-hold-checkout-owns-reservation.md).

## Rollback vs compensation (2PC vs saga)

"Make two systems change atomically, and roll back both if either fails" is the *distributed
transaction* problem. **Two-phase commit (2PC)** solves it literally:
1. A coordinator asks every system to *prepare* (promise it can commit).
2. Then it tells all of them to commit.

It needs every participant to support "prepare". Redis and payment gateways don't. It also blocks
everyone if the coordinator dies mid-protocol. The alternative is a **saga**: each system commits
its own step for real, and failures are undone by a **compensating action** (release the hold,
void or refund the payment).

Compensation ≠ rollback:
- Other people may already have *seen or acted on* the intermediate state.
- Some things can't be un-done, only offset. A card charge can be refunded, not erased.

Sagas also need durable intent (outbox, leases), so a crash mid-saga is finished by someone
rather than forgotten, and idempotent steps, so retries after an "unknown" outcome are safe.
Showed up in: the Hold vs Reservation debate ([01-architecture.md](01-architecture.md) §3).

## Lost update

Two requests both read `stock = 1`, both decide "there's one left", and both write `stock = 0`.
Two units are sold and the counter only dropped by one. This happens whenever the decision is made
in application code between a read and a write. The fix is to make the database check and change
in one step (`UPDATE … SET qty = qty - 1 WHERE qty >= 1`), or to lock the row before reading it.
Showed up in: [hot-inventory-techniques.md](case-studies/hot-inventory-techniques.md). M0 will reproduce it on purpose.

## Dual write and the outbox pattern

If one action has to update two systems (e.g. Postgres and Redis), there is no transaction across
them. A crash between the two writes leaves them disagreeing, which means oversold or stranded
stock (this is why Shopify left Redis). The outbox pattern writes the business change *and* an
"event to publish" row in the **same** database transaction. A separate relay then delivers those
events to the other system, retrying until it succeeds, so consumers must be idempotent.
Showed up in: [case-studies/README.md](case-studies/README.md).

## Little's Law

The average number of things in a system = arrival rate × average time each one spends inside
(L = λW). For a waiting room: if the checkout can handle 2,000 concurrent shoppers and a checkout
takes about 4 minutes, release about 500 people per minute. Queue-it uses this to size its release rate.
Showed up in: [virtual-waiting-rooms.md](case-studies/virtual-waiting-rooms.md).

## Percentile latency (p50 / p95 / p99)

Sort every request's response time from fastest to slowest. **pN** is the time that N% of
requests finish within. If p99 = 200 ms, then 99% of requests took 200 ms or less and 1% took
longer. Averages hide the slow tail: 99 requests at 10 ms plus one at 5 s averages about 60 ms,
which looks healthy while one user waited 5 seconds. The tail matters more at scale, because
1% of 50k req/s is 500 slow responses *every second*. A queue page polled about 200 times per
user will hit its p99 for nearly everyone. Percentiles can't be averaged across servers;
merge histograms instead.
Showed up in: NFRs in [00-problem-framing.md](00-problem-framing.md).
