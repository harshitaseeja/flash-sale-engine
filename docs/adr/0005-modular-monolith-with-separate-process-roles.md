# 0005. Start as a modular monolith with separately deployable process roles

- **Status:** Proposed
- **Date:** 2026-11-29
- **Deciders:** Harshit, Claude

## Context

We have five bounded contexts ([01-architecture.md](../01-architecture.md)). We need to decide
whether they ship as one deployable unit or as separate services. The team is two people, the
target is Tier B (about 50k req/s at peak), and the goal is learning. The case studies give two
constraints:
- The waiting room must be isolated from the site it protects (SeatGeek).
- One tenant's spike must not take down others (Shopify pods). That is a data-isolation concern rather than a service-split concern.

## Decision drivers

- Admission must scale and fail independently of checkout
- Cheap refactoring while the boundaries are still being discovered
- No distributed transactions we don't need
- Learning value: each step of distribution should come with a measured reason

## Options considered

### Option A: Microservices from day one (one service per context)
- **Pros:**
  - Independent deploys, scaling and failure domains
  - Forces strict boundaries
- **Cons:**
  - Network calls on the hot path
  - Distributed transactions everywhere (Checkout to Inventory becomes a saga immediately)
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
  - Several entrypoints (`admission-api`, `checkout-api`, `sweeper`, …) are deployed and scaled independently, so Admission gets its own processes and its own Redis
  - Contexts call each other in process until there's a reason not to
- **Cons:**
  - Requires discipline; the tooling catches most violations
  - Shared deploy cadence
  - Still one language and runtime

## Decision

**Option C.** We get independent scaling and failure isolation where the case studies say they
matter (Admission), without paying the microservices cost everywhere else. Each context exposes a
public application API (a facade). Other contexts may import only that facade, which keeps
extracting a context into a real service a mechanical change.

## Why not the others

- **A:** we'd spend the project on distributed-systems plumbing before we had measured any need for it. Distribution should be a decision we can justify with numbers.
- **B:** it can't isolate Admission, which is a hard lesson from the case studies.

## Consequences

- **Good:**
  - Fast iteration
  - Real transactions where contexts share Postgres
  - The admission path is isolated from day one
- **Bad / accepted risk:** cross-context calls that are in process today hide latency we'd pay as network calls later.
- **Revisit when:** a context needs a different scaling profile *and* a separate datastore, or a load test shows in-process coupling causing a cascade. Inventory in M2 is the most likely candidate.
