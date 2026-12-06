# 0009. Authorise at payment, capture only after stock is confirmed

- **Status:** Accepted (2026-12-06), on verified facts. Our original goal (late successes become invisible voids) is only partly achievable in India; see Consequences.
- **Date:** 2026-11-29 (decided 2026-12-06)
- **Deciders:** Harshit, Claude (delegated, objective analysis)
- **Amends:** [ADR-0002](0002-reservation-state-machine-with-two-deadlines.md) rule 5 ("late success → refund")

## Context

ADR-0002 handles a payment that succeeds *after* its hold was released by refunding it. Refunds
are slow for the buyer (days), cost the merchant fees, and look terrible ("I paid and lost").
Card networks support two steps:
- **Authorise:** the bank reserves the funds on the buyer's card.
- **Capture:** the money actually moves.

Shopify's flash-sale guide recommends manual capture. The order (commit, then capture) and the
handling of all three capture outcomes are fixed in
[ADR-0010](0010-inventory-owns-leased-hold-checkout-owns-reservation.md) §3.

## Verified facts (research, 2026-12-06; primary docs unless marked)

| Question | Stripe | Razorpay (India) |
|---|---|---|
| Separate authorise / capture? | Yes for cards (`capture_method=manual`), plus Klarna, PayPal and others. **Not UPI** (manual capture unsupported) | Yes, via the Orders API, for card, netbanking, wallet, EMI and UPI (inferred from the Capture API's `method` field). Bank transfers are always auto-captured |
| Is "authorised" a hold on the buyer's money? | **Yes:** funds are reserved, not moved | **No:** "the money is deducted from the customer's account" at authorisation |
| How long until it lapses? | About 7 days (5 for merchant-initiated Visa); up to 30 days with extended authorisation | Configurable 12 minutes to 3 days (default 3 days), then **auto-refunded** |
| Can we void? | `cancel` releases the hold **at no cost** | **No void endpoint.** "Not capturing" means auto-refund at the timeout, which is **fee-free**, but it takes 5–7 working days |
| Cost of refunding a *captured* payment | The original processing fee isn't returned | The capture fee and GST aren't reversed |
| Available to an Indian merchant? | Invite-only in India | Yes |
| A true UPI hold? | — | Only **UPI Reserve Pay** (NPCI's Single Block Multiple Debit): at most ₹10,000, specific business categories, opt-in through support. Not general checkout |

Sources: docs.stripe.com (place-a-hold-on-a-payment-method, extended-authorization, refunds,
payments/upi), support.stripe.com/questions/india-faq, razorpay.com/docs (capture-settings,
payments, api/payments/capture, refunds/auto-refunds, refunds/normal,
recurring-payments/upi-reserve-pay). The NPCI circular details for Reserve Pay are secondhand.

## Options considered

### Option A: Charge immediately (auto-capture), refund on a late success
- **Pros:** one call
- **Cons:** every lost-hold case is a refund *with fees lost* on both gateways, and the buyer waits days

### Option B: Authorise in `PAYMENT_PENDING`, capture only after `Inventory.commit` says SOLD
- **Pros:** every lost-hold case is a *void* in our model. The adapter turns that into the cheapest real action each gateway offers.
- **Cons:** one more call and state, and a capture deadline to respect

### Option C: UPI Reserve Pay for UPI buyers
- **Pros:** a true block, so the buyer's money doesn't move until capture
- **Cons:** capped at ₹10,000, restricted to certain business categories, opt-in, and limited to some apps and banks. It can't be the general path.

## Decision

**Option B everywhere, behind a Payments port whose `void` means "make sure this authorisation
never becomes a sale, as cheaply as the gateway allows":**

| Gateway | `authorize` | `capture` | `void` (lost hold, late success, timeout) |
|---|---|---|---|
| Stripe (cards) | PaymentIntent, manual capture | `capture` | `cancel`: the hold is released, the buyer is never charged, no fee |
| Razorpay (all methods) | An Order with manual capture, with the **capture timeout set to Y + 5 min (≥ 12 min)** | `capture` | **Don't capture.** Razorpay auto-refunds at the timeout, fee-free. The adapter records the expected refund |
| Methods with no separate capture (bank transfer) | Returns `CAPTURED` at once | — | `refund` (the Reservation records a REFUND obligation, ADR-0010) |

The mock gateway emulates all three behaviours (`card_hold`, `debit_then_autorefund`,
`auto_capture`), so every branch is tested.

## Why not the others

- **A:** it loses fees on every lost-hold case, on both gateways. B is never worse than A, and is strictly better on cost.
- **C:** not available for general checkout. Revisit if NPCI widens Reserve Pay.

## Consequences

- **Good:**
  - Merchants never pay fees on payments we couldn't fulfil
  - Stripe card buyers never see a charge for a unit they didn't get
  - The capture timeout is a second safety net: if Checkout dies forever, the money still goes back
- **Bad: an honest limit.** **On Razorpay (most Indian buyers, and all UPI), a lost hold still
  means the buyer sees money leave and come back days later.** It's free for the merchant but not
  invisible to the buyer. Our real mitigation is upstream: the lease (ADR-0010) and stock-aware
  admission (ADR-0014) make lost holds rare.
- **Capture must happen within Razorpay's timeout.** We capture seconds after commit, and the timeout (Y + 5 min) outlasts the hold's lease. M4's crash tests check that a capture stuck in `CAPTURING` is retried long before then.
- **Revisit when:** NPCI widens Reserve Pay, or Stripe opens in India.
