# Case studies: index and synthesis

| Note | Covers |
|---|---|
| [virtual-waiting-rooms.md](virtual-waiting-rooms.md) | Queue-it, Cloudflare Waiting Room, AWS Virtual Waiting Room |
| [ticketing.md](ticketing.md) | Ticketmaster (2022 Eras Tour presale failure, Smart Queue), SeatGeek's waiting room |
| [ecommerce-flash-sales.md](ecommerce-flash-sales.md) | Shopify (queue v1→v3, Redis→MySQL reservations, pods), Alibaba 11.11, Flipkart BBD |
| [hot-inventory-techniques.md](hot-inventory-techniques.md) | Guarded UPDATE, FOR UPDATE, SKIP LOCKED, Redis Lua, sharded counters, outbox |
| [merchant-integration-models.md](merchant-integration-models.md) | Shopify drop apps, Queue-it and CrowdHandler connectors, Tito, Ticket Tailor, Eventbrite, Razorpay Magic Checkout, Stripe Checkout |
| [merchant-gateway-credentials.md](merchant-gateway-credentials.md) | Stripe Connect, Razorpay partner OAuth, restricted keys, credential storage, PCI DSS scope |
| [reports/Stack decisions vs production systems.md](<reports/Stack decisions vs production systems.md>) | ADR-0007 stack decisions checked against production systems: a verdict and amendment for each (2026-12-06). Raw notes are in `research_notes/` |

**Verification of the merchant notes (2026-11-29).** The following were re-checked against their
primary pages and confirmed:
- Stripe's OAuth `access_token` is deprecated in favour of the `Stripe-Account` header.
- Checkout Session `expires_at` must be 30 minutes to 24 hours, and manual `expire` fires `checkout.session.expired`.
- Razorpay OAuth scopes are as listed. Tokens last about 90 days, refresh tokens 180 days, and a refresh token is single use.
- Tito webhooks: signed, about 6 retries over about 10.5 hours, auto-disable after 10 failures.
- Tito connects the organiser's Stripe account(s).
- WooCommerce moved Stripe merchants to OAuth, citing card-testing and fraud risk.

**Verification (2026-11-27).** Three load-bearing claims were re-checked against their primary
sources by an independent fetch: Shopify's Redis→MySQL move (row-per-unit, `SKIP LOCKED`,
READ COMMITTED, 1,000-row pool cap, connections as the bottleneck); Ticketmaster's 3.5B requests,
4x peak, about 15% issues, 3.5M registered and 1.5M sent codes; and Ticketmaster's 10-minute hold.
All three are confirmed. One correction to our own discussion: Ticketmaster holds your **turn to
start shopping** for 10 minutes. It is not a hold on specific tickets, so it is **not** a data
point for our reservation hold TTL.

## 1. Where everyone converges

1. **A layered funnel.** Static content comes from the CDN, then an admission gate, then an atomic
   inventory decision, then a durable write (often asynchronous). Each layer exists to keep load
   away from the next. This is Alibaba's reference design almost verbatim, and SeatGeek and Shopify v3 are variations of it.
2. **Admission is a signed, short-lived token, verified without a backend call.** Queue-it uses
   HMAC, AWS uses RS256 JWTs, Cloudflare uses an encrypted cookie, and SeatGeek verifies at the CDN edge.
3. **Check eligibility once, when the token is issued.** Ticketmaster's access-code servers were
   attacked mid-sale, and errors there cost fans tickets that were already in their carts. A check
   that can fail *after* a hold exists is a liability.
4. **The release rate is the main control knob.** It is set per event, adjustable live, and has a
   pause switch and a "sold out" broadcast (SeatGeek, Queue-it, Cloudflare). Ticketmaster's only
   lever was slowing or pausing everything at once.
5. **Fairness means a randomised pre-queue, then FIFO** (Queue-it, Cloudflare). This confirms D4.
6. **The waiting room is approximate.** Cloudflare can overshoot its limits. Zero oversell must
   come from the Inventory context, never from admission control.
7. **Pre-provision, rehearse, and keep a kill switch.** Autoscaling is too slow for one-second spikes
   (SeatGeek). Everyone load-tests at or above expected peak, injects faults, and has an abort lever
   (Shopify Genghis and Toxiproxy, Alibaba full-chain production tests, Flipkart 5x NFR tests).
8. **Isolate the blast radius.** The waiting room runs on a separate stack from the site it protects
   (SeatGeek). One merchant's sale once took down a shared Shopify shard, which is why Shopify built
   pods. This applies directly to us as a B2B platform.

## 2. Where they disagree: the real decisions are here

| Question | Side A | Side B | Where we decide |
|---|---|---|---|
| Where does hot inventory live? | **Shopify:** in the database of record (MySQL row-per-unit pool, `SKIP LOCKED`), because Redis plus SQL couldn't be made atomic | **Alibaba:** a Redis Lua gate, with the DB written asynchronously and reconciled | ADR after M1 benchmarks |
| Queue order | Randomised pre-queue (Queue-it, Cloudflare) | Plain FIFO (SeatGeek, AWS) | Settled by D4 (randomised) |
| How the client learns it's their turn | Push (SeatGeek) | Poll at a server-chosen interval with jitter (Cloudflare, Shopify v3) | M3 ADR. Note that 500k users polling every 20 s is about 25k req/s |

## 3. Gaps nobody fills: our differentiation

- **Stock-aware admission.** Queue-it, Cloudflare and AWS know nothing about inventory. Shopify
  learned this the hard way: v1 and v2 kept people waiting about 30 minutes for items that had sold
  out 20 minutes earlier. Our Admission context will read Inventory's remaining-plus-held count. It
  stops admitting and broadcasts "sold out" once admitted demand covers stock, and admission resumes
  if holds are released.
- **Bot defence is under-documented.** We found only vendor claims and Ticketmaster's consumer
  guidance. M5 needs its own research pass.

## 4. What changes in our plan

- **M2 is reframed.** It was "move inventory to Redis". It becomes "choose the inventory store from
  M1 measurements". The candidates are a guarded `UPDATE`, a row-per-unit `SKIP LOCKED` pool, and a
  Redis Lua gate with Postgres as the source of truth via an outbox. Shopify's article is the
  strongest argument *against* going to Redis by default.
- **Holds become an explicit state machine with a sweeper.** We will not rely on key-expiry or
  keyspace events, which are fire-and-forget, can fire late, and only report from their own node in
  a cluster.
- **M3 gains:**
  - signed admission tokens with eligibility baked in
  - per-drop rate control that can be changed live, plus pause and sold-out
  - a server-directed poll interval
  - stock-aware admission
- **M6 gains:** an abort switch, fault injection, and a pre-provisioning plan.
- **Still open:** the hold TTL default. No primary source we read gives a number for an
  inventory hold, so this remains our own decision.
