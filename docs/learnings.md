# Learnings log

Concepts we picked up along the way, in our own words, newest first.

<!-- Format: ## Concept — one-paragraph explanation, where it showed up, link to ADR/code -->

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
