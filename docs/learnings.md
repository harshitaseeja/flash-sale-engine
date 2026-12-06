# Learnings log

Concepts we picked up along the way, in our own words, newest first.

<!-- Format: ## Concept — one-paragraph explanation, where it showed up, link to ADR/code -->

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
