# 0002. A reservation is a state machine with two fixed deadlines

- **Status:** Accepted (2026-11-29)
- **Date:** 2026-11-28
- **Deciders:** Harshit, Claude
- **Amended by:** [ADR-0009](0009-authorize-then-capture.md) (rule 5, proposed) and [ADR-0010](0010-inventory-owns-leased-hold-checkout-owns-reservation.md) (rule 7, plus the `CAPTURING` and `FAILED` states)

## Context

When a buyer clicks **Checkout**, we atomically take units out of available stock. From there
the buyer still has to enter an address, pick a payment method, maybe apply a coupon, and then pay.
Paying involves OTP, 3-D Secure, or approving a UPI request in another app, plus a gateway whose
answer can arrive late or come back as "unknown".

Every minute a unit sits in a hold is a minute no one else can buy it. Abandoned holds slow the
sale down, and holds that are never paid are how scalpers hoard stock. A hold that expires while a
payment is still in flight means we may take money for a unit we've already given to someone else.

The case studies found no published industry number for an inventory hold. (Ticketmaster's
10 minutes is a hold on your *turn to shop*, not on tickets.) Shopify and our hot-inventory
research both say expiry must be driven by a sweeper we control, not by Redis key-expiry events.

## Decision drivers

- Zero oversell, and no stranded units
- A real buyer mid-OTP must not lose their unit
- Limit how long abandoned or hoarded units stay locked
- Every exit path must be explicit so it can be tested (DDD: the reservation is an aggregate with invariants)

## Options considered

### Option A: A single expiry timestamp (`expires_at`)
- **Pros:** trivial to build
- **Cons:** can't tell "typing an address" from "payment in flight", and the late-payment case has no clean home

### Option B: State machine with one deadline for details (X) and one for payment (Y). Harshit's proposal
- **Pros:** matches the real buyer journey, and each phase gets a timeout suited to it. The payment phase is where the external, slow, uncertain part lives
- **Cons:** more states and transitions to build and test

### Option C: First to pay wins (no hold)
- **Pros:** nothing is ever stranded
- **Cons:** people pay and then lose, which means mass refunds. Rejected in the hold discussion.

## Decision

**Option B.**

```
                 submit payment                 gateway: success
   HELD ───────────────────────────▶ PAYMENT_PENDING ─────────────────▶ CONFIRMED
    │  (details deadline = t0 + X)       │  (payment deadline = t1 + Y)
    │                                    │  gateway: declined → may retry, same deadline
    │ X passes / buyer cancels           │ Y passes and no success
    ▼                                    ▼
 RELEASED(expired | cancelled)       RELEASED(payment_timeout)
                                         │
                                         └─ success arrives after release → REFUND (compensation)
```

Rules:

1. **X and Y are set per drop by the merchant**, within platform bounds.
   Proposed defaults: X = 5 min, Y = 5 min. Proposed bounds: X between 2 and 15 min, and Y between 3 and 10 min. Y's floor exists because OTP or UPI approval needs real time.
2. **Deadlines are set once and never extended.** The details deadline is fixed when the
   reservation is created. The payment deadline is fixed the first time the buyer proceeds to
   payment. The buyer may go back and edit their address, but no timer resets. Otherwise,
   bouncing between screens becomes a free hold extension.
3. **A declined payment can be retried within the same Y window**, with only one payment
   attempt in flight at a time. Each attempt carries an idempotency key, so a retried request
   never causes a double charge.
4. **When Y passes, ask the gateway before releasing.** If it says paid, confirm. If it says
   failed or not started, release. If it says unknown, release anyway: the stock must keep moving.
5. **A late success after release is refunded automatically.** This is planned compensation, not
   an error path. It is our first saga step (M4).
6. **Expiry is driven by a sweeper over an index of deadlines.** Redis key-expiry or keyspace
   events never trigger it, because they can fire late or be dropped.
7. ~~Every transition into `RELEASED` returns *all* of the reservation's units to stock in the same
   atomic step that changes the state.~~ **Superseded by ADR-0010:** the Reservation moves to
   `RELEASED` first, then Inventory releases *all* units of the hold (idempotent, retried). The
   hold's lease guarantees the units come back even if that call is lost.

## Why not the others

- **A:** it merges two phases that have very different risks into one number, and the late-payment case gets no state of its own.
- **C:** paying and then losing is the worst experience we could give a buyer.

## Consequences

- **Good:** each failure mode is a named transition we can load-test. Merchants can tune the risk per drop.
- **Bad / accepted risk:**
  - The worst-case lock time for a unit is X + Y plus the sweeper interval.
  - Some buyers will be refunded after a late success, and we will need a notification for that.
- **Revisit when:** load tests show the share of abandoned holds is high enough that the sale drags. Shorten the default X first.

## References

- [case-studies/README.md](../case-studies/README.md), [hot-inventory-techniques.md](../case-studies/hot-inventory-techniques.md) (sweeper versus keyspace events), [ticketing.md](../case-studies/ticketing.md)
