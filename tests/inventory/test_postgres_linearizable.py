"""Linearizability under concurrency (ADR-0007 §10): every individual answer must be explainable
by SOME one-at-a-time order of reference-model operations that respects real time.

End-state checks ("sold <= total") catch gross overselling. This catches wrong individual
answers: a release and a commit both "winning", a buyer told "sold out" when stock was there.

Each round: a tiny pool (so clients collide), several clients each firing a few random
operations at once, every call's invoke/return time recorded, then the checker searches for a
valid order.
"""

import asyncio
import os
import random
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.inventory.application.ports import LedgerBusy, StockLedger
from flashsale.inventory.domain.stock_pool import StockPool
from tests.support.ledgers import FACTORIES, correct_adapters_and_naive
from tests.support.linearizability import Op, check

pytestmark = pytest.mark.integration

ROUNDS = int(os.environ.get("LINEARIZABILITY_ROUNDS", "15"))  # soak: set to 200+
CLIENTS = 6
OPS_PER_CLIENT = 5
STOCK = 3

NAIVE_MAY_PASS = pytest.mark.xfail(
    strict=False, reason="naive: non-linearizable histories are likely but not guaranteed"
)


async def _client(
    ledger: StockLedger,
    client: int,
    drop_id: UUID,
    known: list[UUID],
    history: list[Op],
    rng: random.Random,
) -> None:
    lease_until = datetime.now(UTC) + timedelta(hours=1)
    for _ in range(OPS_PER_CLIENT):
        name = rng.choice(["hold", "hold", "release", "commit", "revert"]) if known else "hold"
        hold_id = uuid4() if name == "hold" else rng.choice(known)
        qty = rng.randint(1, 2) if name == "hold" else 0
        if name == "hold":
            known.append(hold_id)  # others may act on it before it exists: that's legal
        invoked = time.monotonic_ns()
        try:
            match name:
                case "hold":
                    result: object = await ledger.hold(drop_id, hold_id, qty, lease_until)
                case "release":
                    result = await ledger.release(hold_id)
                case "commit":
                    result = await ledger.commit(hold_id)
                case _:
                    result = await ledger.revert(hold_id)
        except LedgerBusy:
            continue  # gave up and rolled back: it had no effect, so it isn't in the history
        history.append(Op(client, name, hold_id, qty, invoked, time.monotonic_ns(), result))


@pytest.mark.parametrize("adapter", correct_adapters_and_naive(NAIVE_MAY_PASS))
async def test_concurrent_histories_are_linearizable(
    clean_engine: AsyncEngine, adapter: str
) -> None:
    ledger = FACTORIES[adapter](clean_engine, None)
    seed = os.environ.get("LINEARIZABILITY_SEED", f"m1-{adapter}")
    rng = random.Random(seed)
    for round_no in range(ROUNDS):
        drop_id = uuid4()
        await ledger.create_pool(drop_id, STOCK)
        history: list[Op] = []
        known: list[UUID] = []
        try:
            await asyncio.gather(
                *(_client(ledger, c, drop_id, known, history, rng) for c in range(CLIENTS))
            )
            ok, _ = check(history, lambda d=drop_id: StockPool(d, STOCK))
            error = None
        except Exception as e:  # keep the evidence, then fail
            ok, error = False, e
        if not ok:
            report = _dump(adapter, round_no, history, error, seed)
            pytest.fail(f"round {round_no}: not linearizable or errored; history in {report}")


def _dump(
    adapter: str, round_no: int, history: list[Op], error: Exception | None, seed: str
) -> Path:
    """Intermittent failures must leave evidence (one failure in M2 left none)."""
    out = Path(__file__).resolve().parents[2] / ".test-failures"
    out.mkdir(exist_ok=True)
    path = out / f"linearizability-{adapter}-round{round_no}-{time.time_ns()}.txt"
    lines = [f"adapter={adapter} round={round_no} seed={seed} error={error!r}"]
    lines += [
        f"c{o.client} {o.name}({o.hold_id}) qty={o.qty} "
        f"[{o.invoked_ns}..{o.returned_ns}] -> {o.result}"
        for o in sorted(history, key=lambda o: o.invoked_ns)
    ]
    path.write_text("\n".join(lines) + "\n")
    return path
