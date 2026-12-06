# 0013. Buyer identity: the merchant vouches for its buyers with a signed token

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude (delegated, objective analysis)
- **Resolves:** the open question in [ADR-0008](0008-hosted-drop-engine-with-merchant-own-gateway.md) ("buyer identity, revisit before M3")

## Context

Per-buyer limits (ADR-0003), one active reservation per buyer, fair queue positions and every
abuse control (M5) are only as strong as our notion of "a buyer". We're a hosted drop engine
(ADR-0008): buyers arrive from the merchant's store through a "Join drop" link. Real auth is out
of scope (framing §8), but *some* identity decision is needed before Admission exists.

## Decision drivers

- Make identities expensive to farm (bots create accounts cheaply)
- Collect no PII we don't need (phone numbers and emails bring regulatory weight)
- A small integration effort for merchants
- Verification on the hot path must be cheap: no network call

## Options considered

| Option | Cost to farm an identity | PII we hold | Merchant effort | Hot-path cost |
|---|---|---|---|---|
| **A. Merchant-vouched token:** the merchant's backend signs `{merchant, buyer_ref, exp}`; we verify the signature | Whatever the merchant's account system costs to farm, which the merchant controls (age, purchase history, KYC) | None: `buyer_ref` is opaque | Sign a token when rendering the "Join drop" link (about 10 lines) | One HMAC check |
| B. Our own phone OTP | One phone number (SIM farms exist, but cost something) | Phone numbers | None | An SMS provider at join, so a network call and per-message cost |
| C. Anonymous device cookie | Near zero (clear cookies, new identity) | None | None | None |
| D. Email magic link | One email address (near zero with catch-alls) | Emails | None | Email sending at join |

## Decision

**A, with HMAC-SHA256 and a per-merchant signing secret.**
- The token is `base64url(payload).base64url(hmac)`, with payload `{"m": merchant_id, "b": buyer_ref, "exp": unix_s}` and a maximum lifetime of 15 minutes.
- **Our buyer id is `uuid5(merchant_id, buyer_ref)`.** It's stable per merchant account, and opaque to us.
- **Verification is local:** the admission process holds each merchant's verification secret, distributed by the `MerchantRegistered` event through the outbox.

## Why not the others

- **B:** it makes us an identity provider, with an SMS bill, PII and a network call at the busiest moment (500k joins). It's also out of scope (framing §8).
- **C:** it makes per-buyer limits meaningless (ADR-0003). One person is one identity per cookie jar.
- **D:** it's farmable at near zero cost, and email delivery is too slow for a queue join.
- **A puts identity where the trust already is.** The merchant knows its customers. A merchant who wants stronger anti-bot identity (verified accounts, purchase history) gets it by vouching only for such accounts, and we don't have to know how.

## Alternatives inside A (the signature scheme)

- **Asymmetric signatures (Ed25519):** objectively better, because we'd store only *public* keys and leaking our store couldn't forge tokens. But it needs the `cryptography` package, which isn't in the accepted stack (ADR-0007).
- **HMAC uses only the standard library** and is the industry norm (Stripe and Tito webhooks). The risk is secrets at rest, which ADR-0008 already handles with envelope encryption in production.
- **Revisit: move to Ed25519 when we add a crypto dependency for any other reason.**

## Consequences

- **Good:**
  - No PII at all
  - Identity strength is tunable by the merchant
  - A pure-CPU check on the hot path
- **Bad:**
  - A careless merchant who vouches for any visitor makes our per-buyer limits as weak as option C. Mitigated by per-merchant monitoring, and by IP-level rate limits in M5.
  - Merchant secrets live in Redis for the admission process. That's dev-grade locally; KMS in production.
  - Token theft lets someone else join *as* that buyer for up to 15 minutes. The token can't be refreshed by the thief, and positions are per buyer, so the thief only takes the victim's place.
