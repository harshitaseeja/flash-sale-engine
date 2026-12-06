# 0005. Start as a modular monolith with separately deployable process roles

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-11-29 (amended 2026-12-06)
- **Deciders:** Harshit, Claude
- **Related:** [ADR-0010](0010-inventory-owns-leased-hold-checkout-owns-reservation.md) (cross-context protocol), [ADR-0006](0006-hexagonal-per-context-ddd-where-it-pays.md) (code layout and import rules)

## Context

We have five bounded contexts ([01-architecture.md](../01-architecture.md)). We need to decide
whether they ship as one deployable unit or as separate services. The team is two people, the
target is Tier B (about 500k waiting users and 50k req/s at peak), and the goal is learning.

**Where the load is.** Almost all of it is Admission: queue polling. Checkout only sees buyers we
have already admitted, a few thousand at a time.

The case studies give two constraints:
- The waiting room must be isolated from the site it protects (SeatGeek).
- One tenant's spike must not take down the others (Shopify pods). That's about isolating data and infrastructure, not about splitting services.

**Code shape and deployment shape are separate choices:**

| | One process type | Several process types |
|---|---|---|
| **One codebase** | Plain monolith | Modular monolith with process roles |
| **Codebase per context** | — | Microservices |

## Decision drivers

- Admission must scale and fail independently of checkout
- Cheap refactoring while the boundaries are still being discovered
- No network hops or distributed plumbing we haven't measured a need for
- Learning value: each step of distribution should come with a measured reason

## Options considered

### Option A: Microservices from day one (one service per context)
- **Pros:**
  - Independent deploys, scaling and failure domains
  - Forces strict boundaries
  - Teaches service-to-service operations: discovery, retries over HTTP, tracing, versioned contracts
- **Cons:**
  - Network calls on the hot path
  - A lot of operational overhead for two people
  - Boundaries are expensive to move once they're wrong

### Option B: A plain monolith
- **Pros:** the simplest to build and run
- **Cons:**
  - Boundaries erode quickly
  - Admission can't be scaled or isolated on its own

### Option C: A modular monolith with separate process roles
- **Pros:**
  - One repository and one codebase, with boundaries enforced by tooling (import contracts)
  - Several entrypoints are deployed and scaled independently, so Admission gets its own processes and its own Redis
  - Contexts call each other in process until there's a reason not to
- **Cons:**
  - Requires discipline; the tooling catches most violations
  - Shared deploy cadence
  - Still one language and runtime

## Decision

**Option C, with four rules that keep extracting a context a deployment change rather than a redesign.**

```
one repo ──┬─▶ admission-api ×N   (Admission only, own Redis)      ← most of the load
           ├─▶ checkout-api ×M    (Checkout + Inventory + Payments + Drop + Merchant Integration)
           ├─▶ admission-ticker   (one per drop, leader)
           ├─▶ sweeper            (reservation deadlines + hold leases)
           └─▶ outbox-relay       (merchant webhooks, cross-store events)
```

Each entrypoint wires only the contexts it needs.

### The four rules (added 2026-12-06)

1. **One Postgres instance, one schema per context.**
   - No joins or foreign keys across schemas.
   - A context's tables are read and written only by that context's own adapters.
   - Most failed microservice extractions die on a shared database, not on shared code, so this is the rule that matters most.
2. **Facades act as if they were remote.**
   - Each context exposes a public application API (its facade). Other contexts may import only that facade.
   - Facades take and return plain data objects: no ORM rows, no open sessions, no callbacks.
   - Every state-changing call is idempotent.
   - Tests wire a **fault-injecting fake** of the facade that can time out, fail, or succeed after a delay. That exercises the three outcomes of a remote call (success, failure, unknown) without a network.
3. **`admission-api` imports no other context.** It reads Inventory's remaining-plus-held snapshot from Redis. This is enforced by an import-linter contract (to be defined with ADR-0006), so the busiest process stays small and can't be dragged down by Checkout code.
4. **Every row and key is scoped by tenant from day one.** *(Amended 2026-12-06, decision log D-014: hot Inventory and Admission data is scoped by `drop_id`, which maps to exactly one merchant; merchant-level tables carry `merchant_id`.)* Every Postgres row and Redis key carries `merchant_id` and `drop_id` in its key or index. Shopify-style pods aren't needed at Tier B, but this keeps splitting tenants later a matter of routing rather than migrating data.

## Why not the others

- **A:** we'd spend the project on distributed-systems plumbing before we had measured any need for it. ADR-0010 already made the Checkout to Inventory protocol network-safe (leases, idempotent `hold_id`, single referee), so splitting later is cheap. We lose nothing by waiting for a measured reason.
- **B:** it can't isolate Admission, which is a hard lesson from the case studies.

## How our positions moved (recorded per CLAUDE.md)

The strongest argument for A was **learning value**: we might never operate real services. We
accepted C on the understanding that we learn extraction **with a reason**. If M1 or M2 numbers
show a context needs its own scaling profile or datastore, we extract it as a real service and
measure what the network hop costs. Inventory is the most likely candidate.

## Consequences

- **Good:**
  - Fast iteration, with one codebase to refactor while boundaries are still moving
  - The admission path is isolated from day one
  - Cross-context calls already follow the ADR-0010 protocol, so extracting a context means swapping the in-process facade for a network client
- **Bad / accepted risk:**
  - In-process calls hide the latency we'd pay as network calls later. The fault-injecting fake covers correctness, not latency
  - Schema-per-context rules out convenient cross-context SQL for reports. Reporting reads go through facades or a read model
  - One shared deploy cadence for all contexts
- **Revisit when:**
  - A context needs a different scaling profile *and* a separate datastore. Inventory in M2 is the most likely case
  - A load test shows in-process coupling causing a cascade, for example slow Payments calls exhausting `checkout-api` workers that Inventory also needs
  - One merchant's drop measurably degrades another's. Then consider pods
