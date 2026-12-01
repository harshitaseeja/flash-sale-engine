# 0003. One reservation can hold several units, subject to merchant-set limits

- **Status:** Accepted (2026-11-29)
- **Date:** 2026-11-28
- **Deciders:** Harshit, Claude

## Context

Concert tickets are bought in groups ("4 tickets for me and my friends"). A reservation that holds
only one unit would force four separate checkouts, each racing the others. Group purchases are also
how scalpers scale up, so limits matter.

## Decision drivers

- A natural group-purchase experience
- Atomicity: a buyer gets all N units or none, never a half-filled group
- Limits that can't be dodged by placing several orders

## Options considered

### Option A: One unit per reservation
- **Pros:** the simplest decrement
- **Cons:** a bad experience for groups, and N separate races for one intent

### Option B: N units per reservation, all or nothing
- **Pros:** one atomic decrement of N; easy to reason about
- **Cons:** a request for 4 fails when only 3 are left

### Option C: N units, accepting partial fills
- **Pros:** sells the last few units
- **Cons:** "you asked for 4 and got 3" is surprising, and the buyer has to decide mid-checkout what to do with a partial group

## Decision

**Option B: all or nothing.**

1. A reservation holds `quantity = N`, taken in one atomic step that only succeeds if at least N are available (`stock >= N`).
2. **The merchant sets `max_units_per_order`** for each drop.
3. **The merchant also sets `max_units_per_buyer`** for each drop, defaulting to the per-order
   max. Without it, a buyer can keep placing orders of the maximum size.
4. **A buyer can have at most one active reservation per drop.** This closes the loophole of
   holding two reservations at once and is cheap to enforce.
5. If fewer than N are left, the request fails with the **remaining count** (e.g.
   "only 3 left"), and the client may retry with a smaller N. The buyer decides; we never do a partial fill silently.
6. A reservation is released or confirmed as a whole. There is no partial confirmation.

## Why not the others

- **A:** it creates N races where one is enough, and it's poor for the main use case (group tickets).
- **C:** the decision to accept fewer units belongs to the buyer. Rule 5 gives them that choice explicitly.

## Consequences

- **Good:** one atomic operation per intent, and limits are enforced in two places (per order and per buyer).
- **Bad / accepted risk:**
  - Near sell-out, larger requests lose to smaller ones.
  - Per-buyer limits are only as strong as buyer identity. That's a weak point until M5.
- **Revisit when:** we add seat-level inventory, where "4 seats together" becomes a placement problem rather than a count.
