# 0006. Hexagonal architecture per context, with DDD depth chosen by how each context behaves

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-11-29 (revised 2026-12-06)
- **Deciders:** Harshit, Claude
- **Related:** [ADR-0005](0005-modular-monolith-with-separate-process-roles.md) (facades, schemas), [ADR-0010](0010-inventory-owns-leased-hold-checkout-owns-reservation.md) (Hold/Reservation split)

## Context

We want clean, testable code, and to learn DDD for real. DDD is also known for ceremony:
repositories, factories and value objects for things that are really just forms. We need a rule for
where to spend that effort.

**Scale per context.** How hot a context's code path is decides which patterns survive in it:

| Context | Load shape |
|---|---|
| Admission | About 50k req/s of polls. Hot state is Redis counters |
| Inventory | Thousands of hold attempts per second on **one drop's stock** |
| Checkout | A few thousand buyers at a time, each touching only their own reservation |
| Drop, Merchant Integration | A handful of merchants editing config |

**The aggregate pattern assumes load, modify, save.** On hot data that's the lost update:
two requests read `available = 1`, both pass the check in Python, and both save. Making it correct
means a row lock, which makes every buyer of that drop wait in line, or optimistic versioning,
where most requests fail on conflict and retry. Both collapse at Inventory's contention. And in M2
the stock may live in Redis, where there's no row to load at all.

## Options considered

### Option A: Transaction script
Each use case is a plain function that loads data, applies rules and saves.
- **Pros:** minimal code; perfect for create/read/update/delete
- **Cons:** rules scatter across functions as complexity grows, and invariants are easy to bypass

### Option B: Layered (n-tier)
Controller, then service, then repository, then the ORM model.
- **Pros:** familiar
- **Cons:** the domain usually ends up as anaemic ORM models (data with no behaviour), with logic tangled into services and coupled to the framework

### Option C: Hexagonal everywhere, with full tactical DDD in the core
The domain sits in the middle with no framework imports. **Ports** (interfaces) connect it to
**adapters** (HTTP, Postgres, Redis, the gateway). Every core context gets aggregates and repositories.
This was the first draft of this ADR.
- **Pros:** uniform; textbook DDD
- **Cons:** load, modify, save aggregates are the wrong tool for Inventory's and Admission's hot data (see Context)

### Option D: Vertical slices
Code is organised per feature or endpoint, and each slice chooses its own internals.
- **Pros:** low coupling between features, and the right amount of structure per slice
- **Cons:** shared domain rules (like the StockPool invariants) have no obvious home

### Option E: Hexagonal skeleton, with the depth of the domain model chosen per context
- **Pros:** each pattern is used where its assumptions hold
- **Cons:** four styles in one codebase, so each context's style has to be documented

## Decision

**Option E.** Every context has the hexagonal skeleton (a facade, ports, and adapters). The depth
of the domain model inside it is one of four:

| Depth | Shape | Contexts |
|---|---|---|
| **1. Rich aggregate** | Load, modify, save, with an optimistic `version` column. All of the ADR-0002 and ADR-0010 transition rules live in the aggregate | Checkout: `Reservation` |
| **2. Policy plus atomic port** | `domain/` holds the **rules as pure functions** plus an **in-memory reference model**. The port is command-shaped (`try_hold`, `release`, `commit`, `revert`, `expire_leases`). The adapter enforces the rules atomically in the store (guarded `UPDATE`, `SKIP LOCKED`, Redis Lua) | Inventory: `StockPool`, `Hold`. Admission: release rate, stock-aware cap, pre-queue shuffle, token rules |
| **3. Transaction script** | Use cases plus validation (for example a validated `DropConfig` value object). No `domain/` package until a real rule appears | Drop, Merchant Integration (the care goes into secret handling and webhook adapters) |
| **4. ACL only** | Translate the gateway's model into ours | Payments: `PaymentOutcome = Succeeded \| Declined \| Unknown` (the three outcomes of a remote call, encoded as types) |

### Model-based testing makes depth 2 safe

The in-memory reference model is the **specification**. A Hypothesis property test (a test that
generates random inputs) produces random sequences of `hold`, `release`, `commit`, `revert`, lease
expiry and clock advances. It runs each sequence against **both** the reference model and every
real adapter, and asserts that:
- the two agree on every result, and
- `available + held + sold = total` with `available ≥ 0` after every step.

Concurrency is covered by parallel stress tests against each adapter, whose recorded histories are
checked for **linearizability** against the same reference model, not just end-state invariants
(ADR-0007 §10). This is how M2 can swap the store and show that nothing changed.

### An accepted exception to CLAUDE.md

CLAUDE.md says domain logic stays out of infrastructure. Under depth 2, the stock rule is **defined**
in `domain/` (the reference model) and **copied, for performance,** into SQL or Lua in the adapter.
That copy is allowed only while the model-based tests prove it matches the reference model.

### Smaller rules

1. **Expected business outcomes are return values, not exceptions.** `SoldOut`, `Refused` and `Declined` are normal results; for most hold attempts, sold out *is* the answer. Exceptions are for broken invariants and bugs.
2. **Domain events go through the outbox.** Aggregates record events, and the application layer writes them to the outbox in the same transaction as the state change.
3. **The shared kernel stays tiny:** ids, `Money`, the `Clock` port, and event base types. Anything else needs a reason, because shared kernels tend to become dumping grounds.
4. **Time is a port.** Deadlines and leases read from `Clock`, so tests control time instead of sleeping. (Inventory's adapter uses the store's clock for the atomic lease check, per ADR-0010, so the reference model takes `now` as an argument.)

### Layout per context

```
src/flashsale/<context>/
    domain/        # depth 1–2 only: rules, reference model, value objects, events, errors. stdlib + shared kernel only
    application/   # use cases, ports (Protocols), facade.py (the only public module)
    adapters/      # http routes, postgres/redis implementations, gateway client
src/flashsale/shared/       # shared kernel
src/flashsale/entrypoints/  # admission_api, checkout_api, sweeper, ticker, outbox_relay (wiring only)
```

### Import rules, enforced by import-linter in CI

1. `domain` never imports `application`, `adapters`, or any framework or DB library.
2. A context may import another context only through `<context>.application.facade`.
3. `entrypoints` is the only place that wires adapters to ports.
4. `entrypoints.admission_api` may import only `admission` and `shared` (from ADR-0005).

## Why not the others

- **A everywhere:** the Reservation rules are exactly what transaction scripts let slip.
- **B:** it couples the domain to the ORM, the opposite of what M2 needs.
- **C:** it applies load, modify, save to the two hottest pieces of data we have. We'd be building the lost update into our core subdomain.
- **D:** attractive for Drop, but core rules need one owner. Depth 3 borrows D's pragmatism.

## How our positions moved (recorded per CLAUDE.md)

Claude's first draft (Option C) put full aggregates in Inventory and Admission. Working through the
scale showed that the aggregate's load, modify, save assumption fails on hot data. We considered
building a naive `StockPool` aggregate in M0 just to watch it break. We chose the four depths
instead, because the "naive, then break, then fix" workflow still works at depth 2: **M0's naive
Inventory adapter does read-then-write behind the same port.** The load test breaks that adapter,
and the fix is a new adapter checked against the same reference model.

## Consequences

- **Good:**
  - Every pattern is used where its assumptions hold
  - The core rules have fast, no-I/O unit tests, and every adapter is checked against one specification
  - M2 is an adapter swap, with evidence that nothing changed
  - We still build one textbook aggregate (`Reservation`), and we learn where the pattern stops working
- **Bad:**
  - Four styles to learn and document
  - Stock rules exist twice (reference model and adapter), so they must change together; the property tests catch drift
  - Mapping between domain objects and rows is hand-written (SQLAlchemy Core, ADR-0007)
- **Revisit when:**
  - The mapping boilerplate dominates changes in a context. That means it's simpler than we thought, so move it down a depth
  - A depth-3 context grows rules that span use cases. Move it up a depth
