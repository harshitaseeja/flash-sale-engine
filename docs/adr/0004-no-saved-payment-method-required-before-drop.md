# 0004. Buyers don't need a saved payment method before the drop

- **Status:** Accepted
- **Date:** 2026-11-28
- **Deciders:** Harshit, Claude

## Context

Requiring buyers to save a payment method (and address) before `T=0` would move slow typing out
of the hold window and add friction for bots. It would also cost conversion: real fans who don't
pre-register would miss out, and merchants would carry an extra onboarding step.

## Options considered

### Option A: Require a saved payment method to join the drop
- **Pros:** shorter holds, and a natural barrier to bots
- **Cons:** friction; it turns the product toward pre-registration, which is a different product shape

### Option B: Collect payment details during checkout
- **Pros:** zero pre-drop friction, and it matches normal e-commerce
- **Cons:** holds must be long enough to type details, so abandoned or hoarded units stay locked longer

## Decision

**Option B.** Payment details are collected inside the hold window (the details phase, deadline X, from [ADR-0002](0002-reservation-state-machine-with-two-deadlines.md)).

## Why not the others

- **A:** too much friction for the general case. It may come back as an optional per-drop setting, such as "verified buyers only".

## Consequences

- **Good:** a simple buyer journey and easier merchant adoption.
- **Bad / accepted risk:** a longer details phase gives hoarding bots more time per hold. We
  mitigate this with per-buyer limits and one active reservation per buyer ([ADR-0003](0003-multi-unit-reservations-and-purchase-limits.md)), and revisit it in M5 (abuse controls).
- **Revisit when:** load tests or abuse simulations show hoarding is a material share of holds.
