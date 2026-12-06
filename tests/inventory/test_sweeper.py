"""The lease backstop, against the in-memory ledger and every correct Postgres layout."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.inventory.adapters.memory import InMemoryLedger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.inventory.application.sweeper import sweep_once
from flashsale.shared.clock import FakeClock
from tests.support.ledgers import FACTORIES


async def _scenario(inventory: InventoryFacade, clock: FakeClock) -> None:
    a, b = uuid4(), uuid4()
    for d in (a, b):
        await inventory.create_pool(d, 10)
    now = clock.now()
    await inventory.hold(a, uuid4(), 3, now + timedelta(seconds=30))
    await inventory.hold(b, uuid4(), 2, now + timedelta(seconds=90))
    kept = uuid4()
    await inventory.hold(b, kept, 1, now + timedelta(seconds=90))
    await inventory.commit(kept)  # sold: must never be swept

    assert await sweep_once(inventory) == (await sweep_once(inventory))  # nothing due yet
    clock.advance(timedelta(seconds=31))
    report = await sweep_once(inventory)
    assert (report.drops, report.holds_expired) == (1, 1)
    clock.advance(timedelta(seconds=60))
    report = await sweep_once(inventory)
    assert (report.drops, report.holds_expired) == (1, 1)
    assert (await sweep_once(inventory)).holds_expired == 0
    assert (await inventory.snapshot(a)).available == 10
    snap_b = await inventory.snapshot(b)
    assert (snap_b.available, snap_b.sold) == (9, 1)


async def test_sweeper_in_memory() -> None:
    clock = FakeClock()
    await _scenario(InventoryFacade(InMemoryLedger(clock)), clock)


@pytest.mark.integration
@pytest.mark.parametrize("adapter", [a for a in FACTORIES if a != "none"])
async def test_sweeper_on_postgres(clean_engine: AsyncEngine, adapter: str) -> None:
    clock = FakeClock()
    await _scenario(InventoryFacade(FACTORIES[adapter](clean_engine, clock)), clock)
