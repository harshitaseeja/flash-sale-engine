# Experiment M5: bots against the waiting room

- **Date:** 2026-12-06
- **Design:** [ADR-0016](../adr/0016-layered-rate-limiting-gcra.md) (rate limits), [ADR-0017](../adr/0017-invisible-proof-of-work-at-queue-entry.md) (proof-of-work)

## The threat we model

The pre-queue shuffle (D4) makes timing worthless, and the merchant-vouched identity (ADR-0013)
ties each queue position to an account. So a bot's only lever is **how many identities it gets
into the pre-queue before T0**, because each identity is an equal lottery ticket. We model the
weak spot: a merchant whose accounts are free to create, so the bot has as many valid buyer tokens
as it can use.

- **Humans:** 300, each with their own IP. Each solves the puzzle once and joins once.
- **Bot:** one CPU core, the same Python SHA-256 as our solver. It joins as many identities as it
  can in a **20-second window** (a scaled-down pre-queue), cycling through a pool of **5 IPs**.
  This is a deliberately *weak* bot: real ones use native code, GPUs and thousands of
  residential IPs.
- **What we measure:** the bot's share of the queue, which equals its expected share of the
  units, since post-shuffle positions are uniform. Also the humans' solve time.

| Scenario | Proof-of-work | Rate limits |
|---|---|---|
| S0 | off | off |
| S1 | off | on (ADR-0016 defaults) |
| S2 | 16 bits (the default) | on |
| S3 | 20 bits | on |

## Predictions (written before the run)

1. **S0:** the bot joins thousands of identities in 20 s and captures **> 90%** of the queue.
2. **S1:** the IP floor (300/min, burst 100) caps the bot at about 5 IPs × (100 + 300/3) ≈ **1,000** identities in 20 s. That's still most of the queue, because IP limits alone don't save humans (ADR-0016 says so).
3. **S2:** 16 bits is about 65k hashes per identity, roughly 0.1 s per solve in Python, so a single core gets about 200 identities in 20 s. The bot's share falls to roughly **40%**. Humans pay about 0.1 s.
4. **S3:** 20 bits (16× the work) caps the bot at about 10–20 identities (**< 10%**), but humans pay 1–2 s on this laptop. Several times more on a slow phone.
5. **The lesson we expect:** proof-of-work turns "identities" into "CPU-seconds". It shrinks a cheap bot's share sharply, but its price for humans rises at the same rate. A bot with 100 cores or a GPU undoes it. Identity (ADR-0013) remains the real defence.

## Results

**Reproduce:** `uv run python loadtest/m5_bots.py [S0 S1 S2 S2b S3]`, with Redis up.
**Raw data:** `loadtest/results/m5-bots.jsonl`.

| Scenario | Bot identities joined in 20 s | Bot's share of the queue (= expected share of units) | Bot requests refused | Humans' solve time, mean / p95 |
|---|---|---|---|---|
| S0: nothing | 22,043 | **98.7%** | 0 | — |
| S1: rate limits only | 995 (of 46,110 tries) | **76.8%** | 45,115 × 429 | — |
| S2: limits + 16 bits | 832 | **73.5%** | 0 | 21 / 65 ms |
| S2b: limits + 18 bits | 222 | **42.5%** | 0 | 78 / 239 ms |
| S3: limits + 20 bits | 62 | **17.1%** | 0 | 361 / 1,079 ms |

All 300 humans joined in every scenario, with 0 refused.

**Two harness bugs, fixed before these numbers were taken:**
- buyer tokens valid for 1 h, which ADR-0013 caps at 15 min, so everything got 401;
- the bot reused a stale seed, so S3's first run counted rotation rejections as proof-of-work's effect.

Both were caught because the numbers looked wrong and were checked rather than reported.

## Predictions vs results

1. **S0: the bot takes over 90%.** ✅ 98.7%.
2. **S1: IP limits cap the bot near 1,000 identities, but it still holds most of the queue.** ✅ 995 identities, 76.8%. The IP floor removed 95% of a free bot's identities at zero cost to humans, but it's useless against residential proxies.
3. **S2: 16 bits cuts the bot to about 40%.** ❌ It cut it to 73.5%. SHA-256 in Python runs about 3M hashes/s, so 2^16 is about 21 ms, not the 100 ms I estimated. 16 bits is too cheap to matter.
4. **S3: 20 bits cuts the bot below 10%, costing humans 1–2 s.** ⚠️ 17.1%, costing 0.36 s mean and 1.08 s p95 on this laptop. Phones would be several times slower.
5. **Proof-of-work trades the bot's cost against the humans', at the same exchange rate.** ✅ That's the shape of the curve.

## Decisions taken from this

- **The default difficulty changes from 16 to 18 bits** (ADR-0017 amendment 1): it halves a cheap bot's share for under 0.25 s at p95 on a laptop.
- **The honest limit:** the bot's identities scale with **cores × pre-queue window**. A real 10-minute pre-queue is 30× this experiment, so no humane difficulty protects a merchant whose accounts are free. Identity quality (ADR-0013) is the real defence. Monitoring joins per merchant and identities per IP goes into M6.
