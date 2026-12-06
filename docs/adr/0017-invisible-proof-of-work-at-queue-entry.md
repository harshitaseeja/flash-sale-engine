# 0017. Invisible proof-of-work at queue entry; no CAPTCHA

- **Status:** Accepted (2026-12-06)
- **Date:** 2026-12-06
- **Deciders:** Harshit, Claude (delegated, objective analysis)
- **Evidence:** M5 research (Queue-it's PoW challenge; Cloudflare Turnstile and Waiting Room; Searles et al., USENIX Security 2023; OWASP; Laurie & Clayton 2004)

## Context

Our identity layer (ADR-0013) ties each queue position to an account the merchant vouches for.
The remaining risk is **cheap identities**: a merchant whose accounts are free to create, or one
compromised in bulk, lets a bot hold many positions. The pre-queue shuffle (D4) already removes
any advantage from timing, so in our design a bot's advantage is simply **the number of
identities it can get into the queue before T0**.

## Options considered

| Option | Stops | Costs real buyers | Notes |
|---|---|---|---|
| Visible CAPTCHA | Little: bots now beat humans on speed and accuracy (Searles et al. 2023); solver farms charge about $1–3 per 1,000 | 3–5 s and frustration; hostile to accessibility (OWASP) | A last-resort step-up at best |
| **Invisible proof-of-work** | Raises the *per-identity* cost for bots; caps cheap bot fleets per CPU-second | A fraction of a second of computation, no interaction | Queue-it sells it; Cloudflare Turnstile uses it internally. It does **not** prove a human (OWASP), and well-funded attackers can pay (Laurie & Clayton) |
| Device attestation (Private Access Tokens) | Strong, where available | None | Only recent Apple devices; a third-party dependency |
| Cloudflare / Queue-it bot products | Strong | None | A vendor dependency; we're the product (ADR-0008) |

## Decision

**Invisible proof-of-work at `join`, per identity, with difficulty set per drop.**
- `GET /a/drops/{d}/challenge` returns `{seed, bits}`. The seed is HMAC(platform secret, drop + minute), so it rotates every minute and can't be stockpiled before a drop. The current and previous minute are both accepted.
- The client finds a nonce with SHA-256(`seed:subject:nonce`) having `bits` leading zero bits. The subject is a hash of the buyer's token, so **the work is per identity**. Checking a solution costs one hash.
- **Difficulty:** `pow_bits` on the Drop, from 0 (off) to 22, **default 18** (amended from 16 after M5; see below). A merchant whose accounts are cheap to create should raise it.
- **No CAPTCHA.** The research shows it costs humans more than bots.

## Why not the others

- **CAPTCHA:** bots outperform humans, it's farmed cheaply, and it's hostile to accessibility.
- **Attestation:** too narrow a device base to be the main control. It's a candidate step-up later.
- **Vendor bot products:** we would be outsourcing the core of our differentiator.

## Amendment 1 (2026-12-06, M5 data): default 16 → 18 bits

One CPU core of Python, a 20 s pre-queue window, 300 humans, and free identities for the bot:

| Bits | Bot's share of the queue | Humans' solve time (mean / p95, this laptop) |
|---|---|---|
| 0 (rate limits only) | 76.8% | — |
| 16 | 73.5% | 21 / 65 ms |
| **18** | **42.5%** | **78 / 239 ms** |
| 20 | 17.1% | 361 / 1,079 ms |

- **16 bits bought almost nothing over rate limits alone**, so it was the wrong default.
- **20 bits** costs humans over a second at p95 on a laptop. Phones are several times slower, which is at odds with "invisible" (OWASP: benchmark against the slowest supported client).
- **18** halves a cheap bot's share for under a quarter-second.
- **The bigger lesson, an honest limit:** the bot's identity count scales with *cores × window length*. A real 10-minute pre-queue is 30× our window, so even 20 bits can't protect a merchant whose accounts are free. Proof-of-work raises the price; **the merchant's identity quality is the real defence** (ADR-0013). Per-merchant monitoring (joins per merchant, identities per IP) belongs in M6.

## Consequences

- **Good:** buyers do nothing visible; cheap bot fleets pay per identity; it's stateless, with no store of challenges.
- **Bad, honestly:**
  - PoW doesn't prove a human. A bot with many cores or GPUs pays the cost easily, and our main defence remains the merchant's identity layer.
  - Slow phones pay more than fast bots: mobile battery and heat (secondhand), and GPU advantage (our inference). Difficulty must be chosen with the slowest supported client in mind (OWASP).
- **Revisit when:** attestation tokens cover most buyers' devices, or M6 data shows PoW failure rates among real users.
