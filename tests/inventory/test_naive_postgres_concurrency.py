"""Concurrency test: many buyers at once against the naive adapter.

M0 *expects* this to fail: the naive adapter's read-then-write loses updates and oversells.
It is marked `xfail(strict=True)`, so:
  - today, the expected failure keeps the suite green, and
  - the moment M1 makes the adapter correct, the test starts passing, strict mode turns that
    into a failure, and we must remove the marker. From then on it guards against regressions.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.inventory.adapters.postgres_naive import NaivePostgresLedger
from flashsale.inventory.domain.stock_pool import Held

pytestmark = pytest.mark.integration

STOCK = 100
BUYERS = 300


@pytest.mark.xfail(strict=True, reason="M0: the naive read-then-write adapter oversells")
async def test_concurrent_buyers_never_oversell(clean_engine: AsyncEngine) -> None:
    ledger = NaivePostgresLedger(clean_engine)
    drop_id = uuid4()
    await ledger.create_pool(drop_id, STOCK)
    lease_until = datetime.now(UTC) + timedelta(minutes=10)

    results = await asyncio.gather(
        *(ledger.hold(drop_id, uuid4(), 1, lease_until) for _ in range(BUYERS))
    )

    winners = sum(isinstance(r, Held) for r in results)
    audit = await ledger.audit(drop_id)
    assert audit is not None
    print(f"\n{BUYERS} buyers, {STOCK} units: {winners} holds granted; audit: {audit.problems}")
    assert winners <= STOCK, f"oversold: {winners} holds for {STOCK} units"
    assert audit.problems == []
