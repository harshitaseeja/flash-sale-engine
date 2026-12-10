<div align="center">

# ⚡ flash-sale-engine

**Sell 10,000 units to a million people in 30 seconds, without crashing the database or selling unit 10,001.**

![Python](https://img.shields.io/badge/Python-3.14-034F46?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-034F46?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-18-034F46?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-queue-034F46?logo=redis&logoColor=white)
![Tests](https://img.shields.io/badge/tests-182-034F46)

</div>

---

## The problem

A merchant announces a drop: a limited run of sneakers, a phone launch, concert tickets. At `T=0` it goes live, and a
crowd far bigger than the stock hits refresh in the same few seconds. More than 99% of them will leave empty-handed.

Most stores fall over here. The database melts under the spike, or it survives and quietly sells more units than exist.
This project is a drop engine built to do neither.

## What it has to guarantee

| | Guarantee | Why it is hard |
|---|---|---|
| 🎯 | **Never oversell** | Thousands of buyers race for the same counter at the same instant |
| 🛡️ | **Stay up** | The spike dwarfs normal traffic and arrives all at once |
| ⚖️ | **Be fair** | Bots and refresh-spammers should not win by default |
| ⏱️ | **Tell losers fast** | "Sold out" in 2 seconds beats a spinner for 10 minutes |
| ♻️ | **Never undersell** | Stock stuck in abandoned carts must flow back to the pool |
| 💳 | **Never double-charge** | Payments time out, retry and crash halfway through |

**Design target:** about 500k concurrent buyers and about 50k requests/s at peak, in one region.

## The key insight

The traffic is huge, but the *useful writes* are tiny. Only about 10,000 decrements matter. Everything else is
"is it live?", "am I in yet?" and doomed attempts after sell-out, and none of it needs to touch the inventory database.

So the whole architecture is about **keeping load away from the one hot piece of state**, and making the operations on
it atomic and fast.

## How it works

```mermaid
flowchart LR
    B([Buyers]) --> CDN[CDN<br/>cached queue status]
    CDN --> WR[Waiting room<br/>fair queue, signed tickets]
    WR -->|admitted at the rate<br/>stock can absorb| CO[Checkout<br/>reservation saga]
    CO -->|hold / commit / release| INV[(Sharded inventory<br/>guarded counters)]
    CO --> PAY[Payment gateway]
    CO -.->|outbox| WH[Merchant webhooks]
```

- **Waiting room.** Buyers join a randomised pre-queue, then a FIFO queue in Redis. A ticker admits them only as fast
  as checkout and the remaining stock can absorb, and hands out signed tickets that checkout verifies offline.
- **Cacheable polling.** "Am I in yet?" is served from a CDN-cacheable path, so half a million pollers never reach the
  inventory database.
- **One referee per unit.** Stock lives in sharded Postgres counters. A hold is a single guarded `UPDATE` that only
  succeeds if enough stock is left, so overselling is ruled out by construction, not made unlikely.
- **Holds that expire.** Every hold has a lease. A sweeper returns abandoned stock to the pool so it can be sold again.
- **A checkout saga.** Reserve, authorise, capture, confirm. Every remote call has three outcomes (yes, no, unknown),
  and the unknowns are resolved later rather than guessed. A transactional outbox delivers merchant webhooks.
- **Abuse controls.** Layered rate limits and an invisible proof-of-work at queue entry, with no CAPTCHA.

It is a **modular monolith**: one codebase with separate process roles (admission API, checkout API, ticker,
sweeper, outbox relay), and hexagonal domain code where the rules are subtle.

## How we built it

The rule was **build the naive version first, break it with a load test, then fix it**, so every piece of the design
has a measured reason to exist.

| Milestone | What it did |
|---|---|
| **M0** | A naive read-then-write inventory, broken on purpose. It oversold under load, and stays in the suite as a negative control |
| **M1** | Three correct Postgres adapters compared head-to-head. The guarded single-statement update won |
| **M2** | Chose the inventory store: sharded Postgres counters over a Redis gate |
| **M3** | The waiting room: fair queue, stock-aware release, signed tickets, cacheable polling |
| **M4** | Checkout saga, payments and merchant webhooks |
| **M5** | Rate limits and proof-of-work |
| **M6** | Observability, chaos and fault injection |
| **M7** | A design for the next scale tier (global, multi-region) |
| **M8** | Validation of production conditions on one laptop, at zero spend |

Along the way, model-based and linearizability tests caught three real concurrency bugs that end-state checks
would have missed.

## Run it

```bash
uv sync                                   # Python 3.14 + dependencies
uv run pytest                             # unit + integration tests (integration needs Docker)
uv run ruff check . && uv run mypy && uv run lint-imports
docker compose up -d                      # Postgres 18
FLASHSALE_DATABASE_URL=postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale \
  uv run alembic upgrade head
FLASHSALE_INVENTORY_ADAPTER=guarded uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4
loadtest/run_holds.sh my-run 500 5s 100    # k6 in Docker: TAG RATE DURATION STOCK
```

## Read more

| | |
|---|---|
| [Problem framing](docs/00-problem-framing.md) | Users, requirements, scale target, what's out of scope |
| [Architecture](docs/01-architecture.md) | Bounded contexts, context map, data flow |
| [Next scale tier](docs/03-tier-c-design.md) | What changes for a global, multi-region drop |
| [Retrospective](docs/05-retrospective.md) | What worked, what we'd change, what breaks at 10× and 100× |
| [Decision records](docs/adr/) | Every significant choice, with the options we rejected |
| [Case studies](docs/case-studies/) | How Shopify, Ticketmaster, Queue-it and others solve this |
| [Experiments](docs/experiments/) | Each milestone's load tests, with raw numbers |
| [Learnings](docs/learnings.md) | Concepts picked up along the way, in our own words |
