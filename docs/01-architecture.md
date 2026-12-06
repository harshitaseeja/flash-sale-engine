# 01 · Architecture

> Status: **accepted** (2026-12-06). All four debate points are decided. The related ADRs are 0005 (deployment
> shape, accepted), 0006 (code organisation, accepted) and 0007 (tech stack, accepted).

## 1. Strategic design: which parts deserve the most care?

DDD splits a business into **subdomains** and asks where the differentiation is. That's where we
spend design effort. Everything else should be as boring as possible.

| Subdomain | Type | Why | Design effort |
|---|---|---|---|
| **Admission** (waiting room) | **Core** | Stock-aware, fair admission is the gap no vendor fills (case-study synthesis §3) | Depth 2: pure rules plus an atomic port, heavily tested ([ADR-0006](adr/0006-hexagonal-per-context-ddd-where-it-pays.md)) |
| **Inventory** (stock, holds) | **Core** | Zero oversell at hot-row contention is the hardest correctness problem | Depth 2: reference model in the domain layer, enforced atomically by the store adapter, model-based tests |
| **Checkout** (reservation journey) | Supporting | The ADR-0002 state machine. Important, but standard | Depth 1: a rich `Reservation` aggregate with optimistic versioning |
| **Drop** (merchant config) | Supporting | Mostly create/read/update/delete plus validation | Depth 3: transaction scripts (plain procedural functions), no ceremony |
| **Payments** | Generic | Bought, not built. We wrap a (mock) gateway | Depth 4: an anti-corruption layer only |
| **Merchant Integration** | Supporting | Merchant onboarding, gateway connections (Stripe `acct_` ID, encrypted Razorpay OAuth tokens), and webhook endpoints with signed, retried delivery. See [ADR-0008](adr/0008-hosted-drop-engine-with-merchant-own-gateway.md) | Depth 3; the care goes into secret handling and webhook reliability |
| **Identity / Tenancy** | Generic | Stubbed: merchant API keys, buyer ID from a header. How buyers are identified is still open (ADR-0008) | Minimal |

An **anti-corruption layer** (ACL) is a translation layer, so the outside system's model never
leaks into ours. The gateway's "status codes" become our `PaymentOutcome`.

## 2. Bounded contexts and how they relate (context map)

```
                       DropScheduled / DropUpdated (events)
          ┌──────────────┬───────────────────────────────┐
          │              ▼                               ▼
   ┌────────────┐  ┌─────────────┐  remaining+held  ┌─────────────┐
   │   Drop     │  │  Admission  │◀──── snapshot ───│  Inventory  │
   │ (merchant) │  │ (waiting    │   (read, cheap)  │ (StockPool, │
   └────────────┘  │   room)     │                  │   Holds)    │
                   └──────┬──────┘                  └──────▲──────┘
                          │ signed AdmissionToken          │ hold/release/commit/revert
                          ▼ (verified offline)             │ (sync, idempotent, leased)
                   ┌─────────────────────────────────────────┐
                   │                Checkout                 │
                   │   Reservation aggregate (ADR-0002)      │
                   └──────────────────┬──────────────────────┘
                                      │ charge / status / refund
                                      ▼
                              ┌───────────────┐       ┌──────────────┐
                              │ Payments (ACL)│──────▶│ Mock gateway │
                              └───────────────┘       └──────────────┘
```

Relationships:
- **Drop → Admission and Inventory: events.** When a drop is scheduled, Inventory creates the stock pool and Admission opens the pre-queue.
- **Inventory → Admission: published snapshot.** Admission reads a cheap remaining-plus-held number. It never calls Inventory in its hot path.
- **Admission → Checkout: a signed token.** Checkout verifies the signature locally. Eligibility was checked once, when the token was issued (the Ticketmaster lesson).
- **Checkout → Inventory: a synchronous call.** Checkout is the customer, Inventory the supplier. Every call is idempotent by `hold_id`, and every hold carries a lease, so no call needs a shared transaction (ADR-0010).
- **Checkout → Payments: through the ACL.**

## 3. ✅ Who owns "the reservation"? Decided: split, with a leased hold

Decided in [ADR-0010](adr/0010-inventory-owns-leased-hold-checkout-owns-reservation.md).

- **Inventory owns `Hold`:** `hold`, `release`, `commit` and `revert`, each idempotent by `hold_id`. It knows nothing about payments or deadlines, only a `lease_until` timestamp.
- **Checkout owns `Reservation`:** the ADR-0002 state machine plus `CAPTURING` and `FAILED`.
- **No shared transaction.** Each side commits only its own state. Correctness comes from three things:
  1. **Inventory is the single referee.** `commit` succeeds only if the hold is still active and within its lease, and that check is atomic.
  2. **Every hold has a lease** (`t0 + X + Y + grace`). When Checkout crashes, the stock comes back on its own.
  3. **Steps are ordered so the failure that's left is the cheap one.** Hold before writing the reservation. Mark it released before releasing the stock. Commit before capturing the money.

```
checkout:   hold ──SOLD_OUT──▶ stop (nothing written)
              └─HELD──▶ Reservation HELD ──▶ PAYMENT_PENDING ──authorised──▶ CAPTURING
                                                                               │
              commit ──REFUSED──▶ void auth ──▶ RELEASED(lost_hold) ◀──────────┤
                └─SOLD──▶ capture ──ok──▶ CONFIRMED ──▶ OrderPlaced (outbox)   │
                            ├─unknown──▶ status check, retry same key          │
                            └─failed──▶ revert ──▶ FAILED                      │
abandon:    Reservation RELEASED ──▶ release(hold_id), retried; lease is the backstop
```

Rejected: one `Reservation` inside Inventory, which drags payments into the hot path; and a shared
Postgres transaction (Claude's first proposal), which breaks as soon as Inventory leaves Postgres in M2.

## 4. Aggregates and invariants

An **aggregate** is a cluster of objects that is changed only through its root, in one
transaction, so that its rules (**invariants**) always hold.

Only `Reservation` (and `Drop`'s validation) is a load, modify, save aggregate. `StockPool`, `Hold`
and `QueueEntry` are hot: their invariants are defined by an in-memory reference model in the domain
layer and enforced atomically by the store adapter (ADR-0006, depth 2).

| Aggregate | Context | Invariants it guarantees |
|---|---|---|
| `Drop` | Drop | Limits are within platform bounds. `max_units_per_buyer ≥ max_units_per_order`. Quantity is frozen once the drop is live |
| `StockPool` (one per drop) | Inventory | `available + held + sold = total`. `available ≥ 0`. A hold is all-or-nothing (ADR-0003). `revert` moves sold back to available |
| `Hold` | Inventory | `ACTIVE → RELEASED \| EXPIRED \| COMMITTED`, and `COMMITTED → REVERTED`. Ends exactly once. `commit` succeeds only if `ACTIVE` and `now < lease_until`. Idempotent by `hold_id` |
| `QueueEntry` | Admission | At most one entry per buyer per drop. Position is assigned once (by the shuffle or FIFO) |
| `Reservation` | Checkout | Only the legal transitions from ADR-0002 and ADR-0010 (`CAPTURING`, `FAILED`). Deadlines are never extended. At most one active reservation per buyer per drop. At most one payment attempt in flight |

## 5. The happy path, end to end

1. **Before the drop:** the merchant creates a drop (`DRAFT → SCHEDULED`). The `DropScheduled` event makes Inventory create the `StockPool` and makes Admission open the pre-queue.
2. **Buyers arrive early** and join. They get a queue entry with no position yet.
3. **At T0** the pre-queue is shuffled and positions are assigned. Later arrivals join first-come-first-served.
4. **Admission ticker:** the serving counter advances at the drop's release rate, capped by the stock snapshot. Once admitted demand covers the stock, everyone else gets "sold out".
5. **The buyer polls status.** This is cheap: their position compared with the serving counter, with the server telling them when to poll next. Once admitted, they receive a **signed admission token** (short-lived, carrying drop_id, buyer_id and the limits).
6. **`POST /checkout {qty}` with the token.** Checkout verifies the token and checks the per-buyer limits. It calls `Inventory.hold(n, hold_id, lease_until)` first; only if that succeeds does it write the Reservation as `HELD` (deadline X).
7. **Proceed to pay.** The Reservation moves to `PAYMENT_PENDING` (deadline Y) and a payment attempt is sent with an idempotency key.
8. **Authorised** (gateway webhook or status check): the Reservation moves to `CAPTURING`, then `Inventory.commit(hold_id)` returns `SOLD`, the money is captured, the Reservation becomes `CONFIRMED`, and `OrderPlaced` is emitted through the outbox. A refused commit voids the authorisation. A capture that definitely fails reverts the unit (ADR-0010 §3).
9. **Two sweepers.** Checkout's sweeper releases reservations past X or Y, asking the gateway first when Y passes. Inventory's sweeper returns holds whose lease has expired, which is the backstop for anything Checkout lost.

## 6. Process roles: one codebase, several entrypoints

Decided in [ADR-0005](adr/0005-modular-monolith-with-separate-process-roles.md): a modular monolith. Each entrypoint wires only the contexts it needs. There's one Postgres instance with a schema per context and no cross-schema joins. Facades act as if they were remote. Every row and key is scoped by `merchant_id` and `drop_id`.

| Process | Scales with | Notes |
|---|---|---|
| `admission-api` | Waiting users (the biggest read load) | Join and status endpoints. Touches only Redis and imports no other context (enforced by import-linter). Deployed separately from the rest (the SeatGeek lesson) |
| `checkout-api` | Admitted buyers | Checkout, payment and merchant endpoints |
| `admission-ticker` | One per drop (leader) | Advances the serving counter |
| `sweeper` | Number of active holds | Expires reservations (Checkout) and leases (Inventory) |
| `outbox-relay` | Event volume | Introduced when the first cross-store event appears |
| `mock-gateway` | — | A fake payment provider with configurable latency and failure rate |

## 7. Debate points (all decided)

1. ~~Split `Hold` (Inventory) from `Reservation` (Checkout)?~~ **Decided:** yes, with leases and no shared transaction ([ADR-0010](adr/0010-inventory-owns-leased-hold-checkout-owns-reservation.md))
2. ~~A modular monolith first, or services?~~ **Decided:** a modular monolith with process roles, plus four rules that keep extraction cheap ([ADR-0005](adr/0005-modular-monolith-with-separate-process-roles.md))
3. ~~How much DDD?~~ **Decided:** four depths chosen by how each context behaves; hot data is enforced atomically by the store and checked against a reference model ([ADR-0006](adr/0006-hexagonal-per-context-ddd-where-it-pays.md))
4. ~~Stack choices?~~ **Decided**, after checking them against production systems: async Python 3.14, SQLAlchemy Core, PgBouncer, no task queue, k6 for load, laptop then cloud ([ADR-0007](adr/0007-tech-stack.md))


## 8. As built (2026-12-06)

The design above held. What changed while building is recorded in ADRs and the decision log. In
short:
- **Inventory** is sharded guarded counters in Postgres (ADR-0012), not Redis.
- **Admission** counts invitations, not just admissions (ADR-0014 amendment 1), and randomises at join instead of shuffling at T0 (amendment 2).
- **Checkout** runs the saga itself, finished by a sweeper (ADR-0015).
- **Payments** is an ACL whose `void` means "never a sale, as cheaply as the gateway allows" (ADR-0009), and "not found" isn't "declined" (D-032).
- **Abuse controls** are GCRA limits plus proof-of-work at the edge (ADR-0016, 0017).
- **Observability:** metrics and logs (ADR-0018).
- **The platform outbox** connects the contexts (D-015).

The process roles are `checkout-api`, `admission-api`, `admission-ticker` (×2 for failover), `outbox-relay`, `sweeper` and `mock-gateway`, plus the admin CLI. Contexts: Inventory, Admission, Checkout, Drop, Merchant (with webhooks) and Payments, all kept apart by 10 import contracts.
