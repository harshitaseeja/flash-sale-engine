# 0015. Checkout runs the saga itself: synchronous in the request, finished by a sweeper

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude (delegated, objective analysis)
- **Builds on:**
  - [ADR-0002](0002-reservation-state-machine-with-two-deadlines.md) (states, deadlines)
  - [ADR-0003](0003-multi-unit-reservations-and-purchase-limits.md) (limits)
  - [ADR-0009](0009-authorize-then-capture.md) (authorise/capture)
  - [ADR-0010](0010-inventory-owns-leased-hold-checkout-owns-reservation.md) (protocol with Inventory)
  - [ADR-0014](0014-admission-queue-tokens-and-poll-path.md) (admission tokens)

## Context

ADR-0010 fixed *what* happens: hold, then reserve, then authorise, then commit, then capture,
with compensation (void, revert, release) and three outcomes per remote call. This ADR fixes
*how it runs*: who drives each step, when, and how a crash halfway through is finished.

## Decisions and the alternatives behind each

### 1. Orchestration, by the Reservation aggregate, not choreography
- **Alternative: choreography.** Each context reacts to events: Inventory emits `HoldCommitted`, Payments reacts by capturing, and so on.
- **Why not:** the state machine would be spread across three contexts and an event log. Answering "where is this order?" would mean reconstructing it from events, and the failure paths (void on a refused commit, revert on a failed capture) would each need their own event wiring.
- **Orchestration** keeps the whole journey in one aggregate with one table, at depth 1 (ADR-0006).

### 2. The buyer's request drives the saga synchronously; a sweeper finishes anything left
- **The `pay` request:**
  1. authorise (the buyer waits for the card result anyway);
  2. move to `CAPTURING`, which is persisted *before* any further remote call;
  3. `Inventory.commit`;
  4. capture;
  5. `CONFIRMED`, with `order.placed` through the outbox.
- **If anything is unknown, or the process dies,** the reservation sits in a persisted state, and the **checkout sweeper** re-drives it. Every step is idempotent (hold ids, idempotency keys, guarded transitions), so repeating a step is safe.
- **Alternatives:**
  - fully asynchronous: the request only records intent and a worker does everything. The buyer then polls for the result, which adds latency and a poll endpoint, for no correctness gain;
  - synchronous only, with no backstop: a crash between commit and capture would leave a unit sold with no money, forever.

### 3. Optimistic concurrency on the Reservation (a `version` column)
- The request and the sweeper can touch the same reservation; for example, the sweeper times out PAYMENT_PENDING just as an authorisation arrives.
- Each save is `UPDATE … WHERE version = :read_version`. The loser reloads and re-decides from the new state.
- **Alternative:** `SELECT … FOR UPDATE`, which holds a row lock across gateway calls that take seconds. Contention per reservation is low, which is exactly where optimistic concurrency fits (ADR-0006, depth 1).

### 4. Limits are enforced where they can't be raced
- **One active reservation per buyer per drop:** a partial unique index on active states. Two tabs racing: one insert loses, and its hold is released immediately (ADR-0010 §3a).
- **`max_units_per_buyer`:** checked when the reservation is created, by summing the buyer's confirmed and active quantities in the same transaction as the insert. The unique index serialises a buyer's reservations, so the sum can't be raced.
- **Quantity per order:** the admission token carries `max_units_per_order`, issued at admit time (ADR-0014 §5).

### 5. The price is a snapshot
The Drop now carries `unit_price_minor` and `currency` (minor units: paise and cents, never
floats). The reservation copies them when it's created, so a merchant can't change the price
mid-checkout. This is ADR-0008's per-drop product snapshot.

### 6. Payment confirmation comes from the gateway's synchronous answer, plus status queries; no gateway webhooks
- ADR-0008 left open how platform partners receive gateway webhooks, and suggested polling the payments API.
- The authorise call answers synchronously. An "unknown" (timeout) is resolved by the sweeper querying status with the attempt's idempotency key.
- **Revisit** when real gateway webhooks for connected accounts are confirmed. They'd shorten how long an unknown outcome stays unresolved; they wouldn't change correctness.

### 7. Admission is consumed when the reservation is created
Checkout calls `Admission.consume` right after a successful hold and insert. That removes M3's
double count: an admitted buyer who holds stops counting as outstanding within milliseconds.

### 8. The hold's lease is `now + X + Y + 2 min`
This is ADR-0010's lease. The 2-minute grace covers "query the gateway before releasing" when Y
passes (ADR-0002 rule 4).

## Consequences

- **Good:**
  - One table answers "where is every order?"
  - Every crash point is recoverable by re-running idempotent steps
  - The buyer gets an answer in one request on the happy path
- **Bad:**
  - The checkout-api holds a request open while the gateway authorises (up to the client timeout). That's bounded by an httpx timeout, after which the outcome is "unknown", the buyer is told "pending", and the sweeper resolves it.
  - The sweeper's work grows with stuck reservations, so it needs an index on (state, deadline).
- **Revisit when:**
  - gateway latency makes synchronous authorisation exhaust checkout-api workers (M6 load);
  - real gateway webhooks are available (§6).
