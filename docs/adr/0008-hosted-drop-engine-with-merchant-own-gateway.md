# 0008. Hosted drop engine on the merchant's own gateway, accessed through delegated access

- **Status:** Accepted (2026-11-29)
- **Date:** 2026-11-29
- **Deciders:** Harshit, Claude
- **Refines:** D3 in [00-problem-framing.md](../00-problem-framing.md) ("B2B-lite")

## Context

D3 said "B2B-lite" but didn't say who owns the buyer-facing flow or the money. We considered three models:

1. **Marketplace:** buyers shop on our site.
2. **Hosted drop engine:** the merchant's store redirects buyers to our waiting room and checkout; we send an `OrderPlaced` webhook and redirect the buyer back.
3. **Components only:** we provide the queue and holds, and the merchant's own checkout calls `hold`, `commit` and `release`.

We also had to decide who collects the money. Prior art: [merchant-integration-models.md](../case-studies/merchant-integration-models.md)
and [merchant-gateway-credentials.md](../case-studies/merchant-gateway-credentials.md).

## Decision drivers

- We can only guarantee zero oversell and fairness if we own the critical path (queue, hold, payment, confirm)
- A small integration effort for merchants
- We never hold buyers' money (in India that would make us a regulated payment aggregator)
- Least-privilege access to merchants' gateway accounts

## Options considered

**Product shape.** Model 1 means building catalog, search, accounts and storefronts, which is out of scope and takes the brand away from merchants. Model 3 is what most Shopify drop apps do, but it works only because
Shopify's checkout enforces the token. Even then, one vendor (CrowdHandler) validates orders after
the fact and cancels unauthorised ones, which shows the gate leaks. With a generic merchant
checkout, our correctness would depend on their code: the dual write, now between two companies.

**Gateway access**, from best to worst:

| Option | What we store | Used by |
|---|---|---|
| Stripe Connect, direct charges: our key plus the `Stripe-Account` header | The merchant's account ID only | Stripe's documented model. Its OAuth `access_token` is marked deprecated in favour of this |
| Razorpay Technology Partner OAuth | Access tokens (about 90 days) and refresh tokens (180 days, single use), so they must be encrypted | Razorpay's platform model |
| The merchant pastes a restricted key (Stripe `rk_`) | A scoped secret | Spreedly recommends this over full keys |
| The merchant pastes a full secret key | A full-power secret | Being phased out. WooCommerce forced merchants onto OAuth, citing card-testing and fraud risk from API keys |

## Decision

**Model 2: a hosted drop engine. Payments go to the merchant's own gateway account, using the gateway's delegated access.**

- **Integration:**
  1. The merchant creates a drop through the API or dashboard and adds a "Join drop" link.
  2. The buyer is redirected to our hosted waiting room and checkout.
  3. Payment happens on the **gateway-hosted page or the gateway's own fields**. We never see card numbers or CVVs.
  4. The buyer is redirected back to the merchant.
  5. The merchant receives an `OrderPlaced` webhook.
- **Catalog:** a product snapshot per drop (name, image, price, SKU reference). No catalog of our own.
- **Gateway access:**
  - **Stripe:** Connect with direct charges. We store only `acct_…`. The merchant is the merchant of record, and refunds and disputes stay on their account.
  - **Razorpay:** Technology Partner OAuth with the `read_write` scope. Tokens are envelope-encrypted under a KMS key. That means each token gets its own data key, the data key is itself encrypted by the master key, and the merchant ID is bound into each encryption. Refresh tokens are rotated on use, and the revocation webhook disables the connection.
  - **Fallback**, only if partner approval stalls: a merchant-supplied Stripe restricted key, flagged as a higher-risk connection type. Never a full secret key.
- **Webhooks to merchants:**
  - A signing secret per endpoint, with immediate invalidation when rotated
  - At-least-once delivery through the outbox, with exponential backoff retries and auto-disable after repeated failures
  - Manual replay
  - Events are idempotent by `event_id`

  Tito's documented behaviour is our template.
- **Stripe Checkout sessions can't expire in under 30 minutes.** That is longer than our payment deadline Y (ADR-0002), so we call `expire` ourselves and treat `checkout.session.expired` as a release signal.

## Why not the others

- **Model 1:** builds the wrong product (catalog and storefront), and merchants lose their brand.
- **Model 3:** our guarantees would depend on code we don't run.
- **Collecting the money ourselves:** that makes us a regulated payment aggregator.
- **Raw full keys:** the most power, the most blast radius, and the ecosystem is moving away from them.

## Consequences

- **Good:**
  - We own the whole correctness path
  - Merchants integrate with a link plus a webhook handler
  - We store almost no secrets for Stripe
- **Bad / accepted risk:**
  - Two gateway integrations behind one Payments port
  - The Razorpay partner programme requires approval
  - In real life we'd likely be a PCI "service provider" affecting merchants' payment pages, which needs an assessor (QSA). This project uses a **mock gateway** that emulates both behaviours.
- **Open questions:**
  - **Razorpay webhooks for OAuth partners:** how partners receive `payment.*` and `refund.*` events for connected merchants isn't confirmed. Until it is, reconcile by polling the Payments API, which Razorpay suggests for late webhooks.
  - **Buyer identity:** no product we found has the merchant vouch for its buyers with a signed token. Undecided; revisit before M3.
- **New context:** *Merchant Integration*, covering merchant onboarding, gateway connections and webhook endpoints. See [01-architecture.md](../01-architecture.md).
