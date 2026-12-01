# 0009. Authorise at payment, capture only after stock is confirmed

- **Status:** Proposed
- **Date:** 2026-11-29
- **Deciders:** Harshit, Claude
- **Amends:** [ADR-0002](0002-reservation-state-machine-with-two-deadlines.md) rule 5 ("late success → refund")

## Context

ADR-0002 handles a payment that succeeds *after* its hold was released by refunding it. Refunds
are slow for the buyer (days), cost the merchant fees, and look terrible ("I paid and lost").
Card networks support two steps:
- **Authorise:** the bank reserves the funds on the buyer's card.
- **Capture:** the money actually moves.

Shopify's flash-sale guide recommends manual capture. CrowdHandler's Shopify integration voids or
captures depending on whether the order was legitimate. See
[merchant-integration-models.md](../case-studies/merchant-integration-models.md).

## Options considered

### Option A: Charge immediately (auto-capture), refund on a late success
- **Pros:** simple, and works for every payment method
- **Cons:** real money moves and comes back. Slow for buyers, and fees for merchants

### Option B: Authorise in `PAYMENT_PENDING`, capture on `CONFIRMED`
- **Pros:**
  - A late success becomes a **void** (cancelling the authorisation). No money ever moved, so the buyer just sees a hold disappear
  - `CONFIRMED` can require "capture succeeded", which is a cleaner invariant
- **Cons:**
  - One more gateway call and state
  - Authorisations expire if not captured, so captures must not lag
  - Not every payment method supports separate authorise and capture

## Decision (proposed)

**Option B where the payment method supports it, and Option A as the fallback.** The reservation
state machine gains an internal step:

```
PAYMENT_PENDING ──authorised──▶ CAPTURING ──commit SOLD, captured──▶ CONFIRMED
                                   ├─ commit REFUSED (lease gone) ──▶ VOID the authorisation ──▶ RELEASED(lost_hold)
                                   ├─ capture unknown ──▶ query status, retry with the same idempotency key
                                   └─ capture definitely failed ──▶ Inventory.revert ──▶ FAILED
```

Capture is **not** guaranteed after a successful authorisation. The authorisation can expire, the
merchant can revoke our gateway connection, the gateway can time out, or the bank can refuse. The
order (commit, then capture) and the handling of all three capture outcomes are decided in
[ADR-0010](0010-inventory-owns-leased-hold-checkout-owns-reservation.md) §3. This ADR only decides
*whether* we split authorise from capture.

## Open questions, which must be verified before we accept this

1. **UPI.** UPI is the dominant payment method in India. Does Razorpay support separate authorise and capture for UPI, or only for cards? If only cards, then for most Indian buyers the refund path in ADR-0002 is still the main path.
2. How long does an authorisation stay valid before it must be captured, for Razorpay and for Stripe?
3. Can the Payments port describe both behaviours per payment method without leaking gateway details into Checkout? (This is the anti-corruption layer's job.)

## Consequences

- **Good:** the most common bad outcome (paying and losing) becomes nearly invisible to buyers wherever authorise and capture are supported.
- **Bad:** two code paths (void and refund) to build and test. The mock gateway must simulate both.
