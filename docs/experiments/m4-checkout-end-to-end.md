# Experiment M4: the whole journey, end to end

- **Date:** 2026-12-06
- **Design:** [ADR-0009](../adr/0009-authorize-then-capture.md), [ADR-0010](../adr/0010-inventory-owns-leased-hold-checkout-owns-reservation.md), [ADR-0015](../adr/0015-checkout-saga-execution.md)
- **Re-runs:** M3's E1, which stalled at 80–83 of 100 units because nothing consumed admissions. Checkout now consumes them.

## Setup

- **The whole stack as real processes:**
  - `checkout-api`, `admission-api`
  - `outbox-relay`, `admission-ticker`, `sweeper`
  - `mock-gateway`, with 100 ms latency plus up to 100 ms jitter
- **The drop:** 100 units, a release rate of 50/s, X = 2 min, Y = 3 min.
- **The buyers:** 2,000, all joining the pre-queue before T0.
- **What each buyer does once admitted** (assigned by a seeded random draw):

| Share | Behaviour |
|---|---|
| 70% | Pays by card (`tok_card`): hold, then capture |
| 10% | Pays by UPI (`tok_upi`): Razorpay-like, money debited at authorisation |
| 5% | Card declined, then retries with a good card |
| 5% | Capture fails: the sale must be reverted, and the unit offered to someone else |
| 10% | Abandons after starting checkout: the hold must return after X, and the unit be re-offered |

## Predictions (written before the run)

1. **Exactly 100 units sold** (confirmed orders' units = 100), **0 oversold**, and Inventory's audit clean.
2. **Every unit freed mid-sale gets re-sold:** abandoned holds after X, reverted failed captures, and declines that never retry. Admission resumes for them (stock-awareness, ADR-0014), so the drop reaches SOLD_OUT.
3. **Money matches orders:** captured payments = confirmed orders, and **no payment left `authorized`** at the end.
4. **Reconciliation is clean** for the drop (ADR-0010 section 4).
5. **Every waiting buyer who didn't get a unit ends on `sold_out`**, not a timeout or an error. Dropped connections are retried, as in M3.

## Results

**Reproduce:** `loadtest/m4_run.sh` (`BUYERS`, `DEBUG=1` optional).
**Raw data:** `loadtest/results/m4-*`.

### Run 1: 0 orders. A wiring bug, not a design bug
Every admitted buyer got **404 on `POST /checkout`**: the composed `checkout-api` never mounted the
Checkout (or webhook) routers. Two scripted edits had silently matched nothing, and the formatter
then removed the "unused" imports, so lint, types and **all 148 tests stayed green**: they build
facades directly and never touch the composed app.

**Fixes:**
- mount the routers;
- a test that asserts each app's published OpenAPI routes;
- an end-to-end test of the whole journey **over HTTP through the real apps**, which also proves a signed webhook reaches the merchant.

### Run 2: 2,000 buyers, 100 units

| Outcome | Count |
|---|---|
| Orders confirmed | **100** (= 100 units; each buyer took 1) |
| Abandoned after starting checkout → released after X, unit re-offered | 15 |
| Capture failed → sale reverted, unit re-offered | 4 |
| Declined, then retried successfully | 3 |
| Waiting buyers told `sold_out` | **1,879** |
| Gave up / timed out | **0** |
| Unexplained errors | 2 (see below) |
| Dropped connections absorbed by client retries | 3,418 |
| `serving` at the end | 119 (100 units + 19 re-offered turns) |
| Request p99, all endpoints | 22.7 ms |
| Whole sale (k6 wall clock, including the 10 s pre-queue) | 326 s |

The state after the run (`m4_check.py`):

| Check | Result |
|---|---|
| Inventory audit | `available 0, held 0, sold 100`, **oversold 0**, no problems |
| Reconciliation (ADR-0010 section 4) | **clean** |
| Reservations | 100 confirmed, 15 released (`expired`), 4 failed; **0 open obligations** |
| Gateway payments | **100 captured** (= orders), 4 `failed_capture` (no money), 3 declined, **0 left `authorized`** |
| Process logs | 0 tracebacks in all six processes |

## Predictions vs results

1. **Exactly 100 sold, 0 oversold, audit clean.** ✅
2. **Freed units re-sold, admission resumes, SOLD_OUT reached.** ✅ All 19 freed units (15 abandoned, 4 failed captures) were re-offered and sold. M3's stall is gone, because Checkout now consumes admissions.
3. **Money matches orders, nothing left authorised.** ✅
4. **Reconciliation clean.** ✅
5. **Every buyer who didn't get a unit ends on `sold_out`.** ✅ for 1,879 of 1,881. Two buyers hit an error, investigated below.

## The two errors

**Run 3**, the same experiment with error logging:
- 100 confirmed, 9 abandoned and re-sold, 4 failed captures reverted and re-sold, 6 declined then retried
- 1,887 told `sold_out`
- **0 errors**, oversold 0, reconciliation clean, 100 captures, 0 open obligations

Run 2's two errors didn't reproduce, and run 2 had no error logging. **They didn't touch correctness:** run 2's audit,
reconciliation and money checks were all perfect. But "it didn't happen again" isn't an
explanation, so the load test now **always** logs each error's reason to
`loadtest/results/m4-flow-errors.txt` (decision log D-013). The cause stays open until it recurs
with evidence.

## What we learned

- **The design held under real behaviour.** Abandonments, failed captures, declines with retries,
  and 2,000 simultaneous buyers all converged to exactly 100 sold, money matching orders, and
  nobody stuck. Freed units flowed back through admission without any special code.
- **Composition needs its own tests.** See run 1, and learnings: "Test the composition, not just
  the parts".
