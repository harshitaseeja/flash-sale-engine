"""Concurrency tests: many callers at once against every Postgres adapter.

The naive adapter (Control.NONE) is *expected* to fail, marked `xfail(strict=True)`: if it ever
starts passing, strict mode fails the run, because that would mean these tests stopped
detecting the bug they exist for. Every other adapter must pass.

These check end-state invariants only. The linearizability test checks each individual answer.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.inventory.application.ports import LedgerBusy
from flashsale.inventory.domain.stock_pool import CommitResult, Held, ReleaseResult
from tests.support.ledgers import FACTORIES, correct_adapters_and_naive

pytestmark = pytest.mark.integration

STOCK = 100
BUYERS = 300


@pytest.mark.parametrize("adapter", correct_adapters_and_naive())
async def test_concurrent_buyers_never_oversell(clean_engine: AsyncEngine, adapter: str) -> None:
    ledger = FACTORIES[adapter](clean_engine, None)
    drop_id = uuid4()
    await ledger.create_pool(drop_id, STOCK)
    lease_until = datetime.now(UTC) + timedelta(minutes=10)

    results = await asyncio.gather(
        *(ledger.hold(drop_id, uuid4(), 1, lease_until) for _ in range(BUYERS)),
        return_exceptions=True,
    )

    busy = sum(isinstance(r, LedgerBusy) for r in results)
    unexpected = [
        r for r in results if isinstance(r, BaseException) and not isinstance(r, LedgerBusy)
    ]
    winners = sum(isinstance(r, Held) for r in results)
    audit = await ledger.audit(drop_id)
    assert audit is not None
    print(f"\n[{adapter}] {winners} of {BUYERS} buyers held, {busy} busy: {audit.problems}")
    assert not unexpected, unexpected[:3]
    assert winners <= STOCK, f"oversold: {winners} holds for {STOCK} units"
    assert audit.problems == []
    if busy == 0:
        assert winners == STOCK, "nobody gave up, so every unit should have sold"


# Release and commit racing on the same hold: exactly one may win. The naive adapter can let
# both "win", returning the units to stock AND selling them. It doesn't always lose this race,
# so its mark is non-strict.
NAIVE_MAY_DOUBLE_END = pytest.mark.xfail(strict=False, reason="naive: a hold can end twice")


@pytest.mark.parametrize("adapter", correct_adapters_and_naive(NAIVE_MAY_DOUBLE_END))
async def test_each_hold_ends_exactly_once(clean_engine: AsyncEngine, adapter: str) -> None:
    ledger = FACTORIES[adapter](clean_engine, None)
    drop_id = uuid4()
    await ledger.create_pool(drop_id, 60)
    lease_until = datetime.now(UTC) + timedelta(minutes=10)
    hold_ids = [uuid4() for _ in range(60)]
    for h in hold_ids:
        assert isinstance(await ledger.hold(drop_id, h, 1, lease_until), Held)

    async def race(h: object) -> tuple[object, object]:
        r, c = await asyncio.gather(ledger.release(h), ledger.commit(h), return_exceptions=True)  # type: ignore[arg-type]
        return r, c

    outcomes = await asyncio.gather(*(race(h) for h in hold_ids))

    for released, committed in outcomes:
        if isinstance(released, LedgerBusy) or isinstance(committed, LedgerBusy):
            continue
        won = (released is ReleaseResult.RELEASED) + (committed is CommitResult.SOLD)
        assert won == 1, f"release={released}, commit={committed}"
    audit = await ledger.audit(drop_id)
    assert audit is not None
    assert audit.problems == []


@pytest.mark.parametrize("adapter", [a for a in FACTORIES if a != "none"])
async def test_multi_unit_holds_and_releases_race_without_errors(
    clean_engine: AsyncEngine, adapter: str
) -> None:
    """Multi-unit holds and releases at once, on a tiny pool. For the sharded ledger this forces
    holds that span shards and the lock-every-shard slow path, racing releases that touch the
    same shards in another order: the recipe for a deadlock. Nothing may escape except
    LedgerBusy, and the books must balance afterwards."""
    ledger = FACTORIES[adapter](clean_engine, None)
    lease_until = datetime.now(UTC) + timedelta(minutes=10)
    for _ in range(100):
        drop_id = uuid4()
        # 6 units in 3 shards of 2: no shard can satisfy qty 3, so every hold below spans shards.
        await ledger.create_pool(drop_id, 6)
        first = [uuid4() for _ in range(2)]
        for h in first:
            await ledger.hold(drop_id, h, 3, lease_until)
        results = await asyncio.gather(
            *(ledger.release(h) for h in first),
            *(ledger.hold(drop_id, uuid4(), 3, lease_until) for _ in range(4)),
            return_exceptions=True,
        )
        unexpected = [
            r for r in results if isinstance(r, BaseException) and not isinstance(r, LedgerBusy)
        ]
        assert not unexpected, unexpected[:2]
        audit = await ledger.audit(drop_id)
        assert audit is not None
        assert audit.problems == []


async def test_slow_hold_survives_being_the_deadlock_victim(clean_engine: AsyncEngine) -> None:
    """M8 Q7 found this in the soak (the likely cause of M2's unexplained failure): the slow path
    locks every shard in order, but a multi-shard release/commit/revert or lease expiry locks
    them in any order. Postgres breaks the cycle by aborting one side. The slow hold must retry
    when it is that side, as transitions already do, instead of escaping as an error.

    Forced deterministically: another transaction holds the LAST shard; the slow hold takes the
    rest in order and waits for it; then the other asks for the FIRST shard. The slow hold
    started waiting first, so its deadlock check fires first and it is the victim."""
    from sqlalchemy import text

    from flashsale.inventory.adapters.postgres_sharded import ShardedPostgresLedger

    ledger = ShardedPostgresLedger(clean_engine, shards=4)
    drop_id = uuid4()
    await ledger.create_pool(drop_id, 8)  # 4 shards x 2: a hold of 3 needs the slow path
    lock = text("SELECT 1 FROM inventory.stock_shards WHERE drop_id = :d AND shard = :s FOR UPDATE")
    lease_until = datetime.now(UTC) + timedelta(minutes=10)
    async with clean_engine.connect() as other:
        await other.begin()
        await other.execute(lock, {"d": drop_id, "s": 3})
        slow = asyncio.create_task(ledger.hold(drop_id, uuid4(), 3, lease_until))
        await asyncio.sleep(0.3)  # the slow hold now owns shards 0-2 and waits for shard 3
        await other.execute(lock, {"d": drop_id, "s": 0})  # the cycle: other waits for shard 0
        await other.commit()  # the slow hold was aborted (victim) and must have retried
    assert isinstance(await slow, Held)
    snapshot = await ledger.snapshot(drop_id)
    assert snapshot is not None and (snapshot.available, snapshot.held) == (5, 3)
