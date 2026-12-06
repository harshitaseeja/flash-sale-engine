# 0010. Inventory owns a leased `Hold`; Checkout owns the `Reservation`; no shared transaction

- **Status:** Accepted (2026-12-02)
- **Date:** 2026-12-02
- **Deciders:** Harshit, Claude
- **Amends:** [ADR-0002](0002-reservation-state-machine-with-two-deadlines.md) rule 7 ("release returns units in the same atomic step") and adds the `CAPTURING` and `FAILED` states
- **Related:** [ADR-0003](0003-multi-unit-reservations-and-purchase-limits.md), [ADR-0009](0009-authorize-then-capture.md), [01-architecture.md](../01-architecture.md) §3

## Context

ADR-0002 calls the whole thing a "reservation", but it holds two concerns that behave very differently:

| Concern | Nature | Where it must live |
|---|---|---|
| **Stock math**: N units go from *available* to *held*, then to *sold* or back to *available* | Tiny, atomic, the hottest code we have. May move to Redis in M2 | Inventory |
| **The buyer journey**: deadlines X and Y, payment attempts, voids, refunds | Slow, and talks to external systems that answer success, failure, or *unknown* | Checkout |

Once they are split, any transition that touches both (release, sell) spans two contexts, and
possibly two stores. Harshit's starting requirement was: *if the reservation goes HELD → RELEASED,
inventory must do the same, atomically.* The question is how to meet the **intent** of that
(never oversell, never strand stock, never take money for a unit we can't give) when the two
sides can't share a transaction.

## Decision drivers

- Zero oversell (non-negotiable), and no unit stranded for longer than a known bound
- The hot path must be able to move stores (M2) without redesigning Checkout
- "Modify one aggregate per transaction" (Vaughn Vernon): each context commits only its own state
- When something fails, the failure that's left behind should be the cheap, invisible kind
- Every remote call can succeed, fail, or end **unknown**, and each of those three needs an answer

## Options considered

### Option A: One `Reservation` aggregate inside Inventory
- **Pros:** one transaction, no cross-context protocol at all
- **Cons:** payment state, deadlines and gateway retries end up in the hottest code we own. Moving stock to Redis would mean moving the whole state machine with it.

### Option B: Split the aggregates, but share one Postgres transaction (unit of work)
Claude's first proposal.
- **Pros:** the two sides agree instantly, and it's the least code in M0 and M1
- **Cons:**
  - Two aggregates in one transaction couples the contexts at the database level
  - The transaction (and its lock on the hot stock row) lasts as long as Checkout's own writes do
  - **It stops working the moment Inventory leaves Postgres** (M2 candidate: a Redis Lua gate). We'd have to redesign the protocol in the middle of load-testing, which is the worst time to do it.

### Option C: Split, each side commits alone, Inventory is the single referee, holds carry a lease
- **Pros:**
  - The hot path is store-agnostic, so M2 can swap stores without touching Checkout
  - One aggregate per transaction
  - Every disagreement window has a known upper bound and resolves without a human
- **Cons:** more states, more operations, and short windows where the two sides disagree (listed below). We have to reason about orderings explicitly.

## Decision

**Option C.**

### 1. Inventory owns `Hold`, and knows nothing about payments or deadlines

| Operation | Effect on `StockPool` | Result | Notes |
|---|---|---|---|
| `hold(drop_id, n, hold_id, lease_until)` | available → held (all-or-nothing, ADR-0003) | `HELD` or `SOLD_OUT(remaining)` | |
| `release(hold_id)` | held → available | `RELEASED` | A no-op if already released or expired |
| `commit(hold_id)` | held → sold | `SOLD` or `REFUSED` | `SOLD` **only if** the hold is `ACTIVE` **and** `now < lease_until`, checked in one atomic step |
| `revert(hold_id)` | sold → available | `REVERTED` | Compensation for a capture that definitely failed |

- **Every operation is idempotent by `hold_id`.** Calling it twice returns the same result and changes stock once.
- **Hold states:** `ACTIVE → RELEASED | EXPIRED | COMMITTED`, and `COMMITTED → REVERTED`.
- **The lease.** `lease_until = t0 + X + Y + grace`. Checkout computes it, because X and Y are its concepts, and Inventory just stores a timestamp. The lease is only computable this way because deadlines are never extended (ADR-0002 rule 2). `grace` covers the "ask the gateway before releasing" step from ADR-0002 rule 4. A starting value of 2 minutes gets tuned under fault injection.
- **Inventory's clock is the authority.** `commit` compares against its own clock rather than trusting a caller's. It also checks the time itself instead of waiting for the sweeper to mark the hold `EXPIRED`, so a hold the sweeper hasn't reached yet still can't be committed. In practice: `clock_timestamp()` (never `now()`) in Postgres, and `redis.call('TIME')` inside the Lua script in Redis (ADR-0007 §8).
- **Inventory's own sweeper** moves expired leases back to available. This is the backstop that makes every Checkout crash safe.

### 2. Checkout owns the `Reservation` state machine

It extends ADR-0002:

```
HELD ──▶ PAYMENT_PENDING ──authorised──▶ CAPTURING ──captured──▶ CONFIRMED
 │              │                            │
 │              │                            ├─ commit REFUSED ──▶ void auth ──▶ RELEASED(lost_hold)
 │              │                            └─ capture definitely failed ──▶ revert ──▶ FAILED
 ▼              ▼
RELEASED(expired | cancelled)   RELEASED(payment_timeout)
```

`CAPTURING` means "the buyer is authorised, and we're finishing up". A worker drives it with
idempotent steps only (commit, then capture), so recovering after a crash just means running the
same steps again.

### 3. The sequences, each ordered so that the leftover failure is the cheap one

**a. Start checkout**
1. Check the per-buyer limits (a cheap read).
2. Derive `hold_id` deterministically from the checkout request's idempotency key. A retried request then finds the *same* hold instead of taking a second one.
3. Call `Inventory.hold(n, hold_id, lease_until)`. On `SOLD_OUT`, stop. Nothing was written, so losers cost almost nothing.
4. Insert the Reservation as `HELD`, with a unique constraint on (buyer, drop) for active reservations. If that insert conflicts, because the buyer has two tabs open, call `release(hold_id)`.

| Crash point | What's left | How it resolves |
|---|---|---|
| After 3, before 4 | A hold with no Reservation | The lease expires and the stock returns (bounded by X + Y + grace) |

**b. Proceed to pay:** `HELD → PAYMENT_PENDING`. This is Checkout only, with no Inventory call.

**c. Payment authorised** (ADR-0009 path)
1. `PAYMENT_PENDING → CAPTURING`. This records the intent *before* any remote call.
2. Call `Inventory.commit(hold_id)`.
   - `SOLD`: continue to step 3.
   - `REFUSED` (the lease ran out): void the authorisation and go to `RELEASED(lost_hold)`. No money moved.
3. Capture, with an idempotency key. See the three outcomes below.
4. `CONFIRMED`. `OrderPlaced` goes into the outbox in the same transaction.

**Why commit before capture:**

| Order | If the second step fails | Who notices |
|---|---|---|
| **Commit, then capture** (chosen) | The unit is sold with no money behind it, so we `revert` it to stock | Nobody, except a unit coming back to the pool late |
| Capture, then commit | Money is taken with no unit to give, so we refund | The buyer: charged, then told "sorry", then waits days |

**d. The three outcomes of capture**

| Outcome | Action |
|---|---|
| Success | `CONFIRMED`, then `OrderPlaced` |
| **Unknown** (timeout, 5xx) | Stay in `CAPTURING`. Query the gateway's status, then retry with the **same** idempotency key. Never treat unknown as failure |
| Definite failure (authorisation expired, connection revoked, refused) | `Inventory.revert(hold_id)`, then `FAILED`. Tell the buyer "payment couldn't be completed". The merchant never hears about it |

**e. Abandon, cancel, or timeout**
1. The Reservation moves to `RELEASED(...)` and commits. Checkout's word is now final.
2. Call `Inventory.release(hold_id)` and retry it on errors.

If step 2 is lost (a crash, or Inventory being down), the stock is **briefly unavailable** until the
lease ends. It is never oversold. We release *after* updating the reservation because the opposite
order fails worse: stock given away while the buyer's screen still says "you have it".

**f. A late payment success after release:** commit is `REFUSED`, so we void the authorisation, or
refund where authorise-then-capture isn't supported (ADR-0009). We **don't** try to re-hold, even
if stock is still available: deadlines are deadlines (ADR-0002 rule 2).

### 4. Invariants across the two contexts

These are not guaranteed transactionally. A reconciliation check enforces them, and they become
property tests in M6.

- Reservation `CONFIRMED` ⇒ its hold is `COMMITTED`
- Hold `COMMITTED` ⇒ its Reservation is `CAPTURING`, `CONFIRMED`, or (after a `revert`) `FAILED`
- Any disagreement is bounded by `lease_until`, or by the capture retry window, and must not outlive it

## Why not the others

- **A:** it trades a cross-context protocol for a hot path that can't be optimised or moved on its own. The hot path is our core subdomain, and the payment journey is supporting. They shouldn't share a lock.
- **B:** it gives the right answer only while both live in one Postgres database. It quietly builds an assumption into Checkout that M2 is likely to break, and it holds the hot row's lock for the length of Checkout's writes.

## How our positions moved (recorded per CLAUDE.md)

- **Harshit** started from "release in the reservation and release in inventory must be atomic". In C, that becomes "**never wrong, and only briefly out of sync, within a known bound**". Atomicity isn't available across stores, but its purpose (no oversell, no lost stock) is.
- **Claude** first proposed B as "pragmatic for M0". Walking through the crash points showed that B hides the problem rather than solving it, and that C's leases and single referee cost little in M0.
- We converged on C. If M1 numbers show C's extra round-trips matter at Tier B, revisit.

## Consequences

- **Good:**
  - Inventory can be built, tested and benchmarked alone, so M2's store choice doesn't touch Checkout
  - Every crash point is covered by either a lease or an idempotent retry. No step needs a human
  - Each transaction touches exactly one aggregate
- **Bad / accepted risk:**
  - More states (`CAPTURING`, `FAILED`, hold `REVERTED`) and four Inventory operations to test
  - A lost `release` strands stock for up to X + Y + grace (about 12 minutes with the defaults). Stock-aware admission sees it as held until then
  - A capture that fails *after the drop ends* reverts the unit into a pool nobody is buying from. That's a lost sale, and a rare one
  - Two sweepers (Checkout deadlines and Inventory leases). Their timings must keep `lease_until` safely after Y + the gateway check
- **Revisit when:**
  - M2 picks a store. The `Hold` contract should survive unchanged; if it doesn't, this ADR was wrong
  - Fault injection (M6) shows lost releases strand meaningful stock. Then put `release` in Checkout's outbox, in the same transaction as `RELEASED`
  - `grace` proves too short when the gateway is slow

## References

- Vaughn Vernon, *Effective Aggregate Design* (one aggregate per transaction)
- [hot-inventory-techniques.md](../case-studies/hot-inventory-techniques.md): sweeper rather than keyspace events, and Shopify's Redis + SQL atomicity problem
- [merchant-integration-models.md](../case-studies/merchant-integration-models.md): manual capture for flash sales
- [learnings.md](../learnings.md): rollback vs compensation, three outcomes of a remote call, leases
