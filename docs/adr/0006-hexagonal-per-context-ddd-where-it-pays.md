# 0006. Hexagonal architecture per context, with tactical DDD only where it pays

- **Status:** Proposed
- **Date:** 2026-11-29
- **Deciders:** Harshit, Claude

## Context

We want clean, testable code, and to learn DDD for real. DDD is also known for ceremony:
repositories, factories and value objects for things that are really just forms. We need a rule for
where to spend that effort.

## Options considered

### Option A: Transaction script
Each use case is a plain function that loads data, applies rules and saves.
- **Pros:** minimal code; perfect for create/read/update/delete
- **Cons:** rules scatter across functions as complexity grows, and invariants are easy to bypass

### Option B: Layered (n-tier)
Controller, then service, then repository, then the ORM model.
- **Pros:** familiar
- **Cons:** the domain usually ends up as anaemic ORM models (data with no behaviour), with logic tangled into services and coupled to the framework

### Option C: Hexagonal / ports and adapters (also called Clean or Onion)
The domain sits in the middle with no framework imports. The application layer orchestrates use
cases through **ports** (interfaces). **Adapters** implement the ports: HTTP, Postgres, Redis, the gateway.
- **Pros:**
  - The domain can be tested without a DB or framework
  - Swapping Postgres for Redis inventory (M2) is a matter of changing an adapter
- **Cons:** more files and indirection

### Option D: Vertical slices
Code is organised per feature or endpoint, and each slice chooses its own internals.
- **Pros:** low coupling between features, and the right amount of structure per slice
- **Cons:** shared domain rules (like the StockPool invariants) have no obvious home

## Decision

**C as the skeleton of every context**, with the depth chosen per subdomain:

- **Core (Admission, Inventory) and Checkout's `Reservation`:** full tactical DDD. That means
  aggregates enforcing invariants, value objects (`Quantity`, `Money`, `HoldId`), domain events,
  and pure domain logic with no I/O. The ADR-0002 state machine lives *in* the Reservation aggregate.
- **Drop:** a thin domain with validation, plus transaction-script use cases. We add no repository
  or factory unless a rule needs it.
- **Payments:** only an adapter and an ACL.

Layout per context:

```
src/flashsale/<context>/
    domain/        # entities, value objects, events, domain errors. Imports nothing outside stdlib + shared kernel
    application/   # use cases, ports (Protocols), the public facade other contexts may import
    adapters/      # http routes, postgres/redis repositories, gateway client
src/flashsale/shared/    # shared kernel: ids, Money, Clock port, event base types
src/flashsale/entrypoints/  # admission_api, checkout_api, sweeper, ticker (wiring only)
```

**The rules are enforced by tooling, not good intentions** (import-linter contracts):
1. `domain` never imports `application`, `adapters`, or any framework or DB library.
2. A context may import another context only through `<context>.application.facade`.
3. `entrypoints` is the only place that wires adapters to ports.

**Time is a port.** Deadlines (ADR-0002) read from a `Clock` interface, so tests control time
instead of sleeping.

## Why not the others

- **A everywhere:** the Reservation and StockPool rules are exactly what transaction scripts let slip.
- **B:** it couples the domain to the ORM, the opposite of what M2 needs.
- **D:** attractive for Drop, but core invariants need one owner. We borrow D's pragmatism for Drop only.

## Consequences

- **Good:** the core domain gets fast unit tests with no I/O, M2 becomes an adapter swap, and boundaries are checked in CI.
- **Bad:** more files, and mapping between domain objects and rows is code we write by hand.
- **Revisit when:** the mapping boilerplate dominates changes in a context. That would be a sign the context is simpler than we thought.
