"""Model-based test: the StockPool reference model vs every Postgres adapter (ADR-0006).

Hypothesis generates random sequences of hold / release / commit / revert / time passing /
lease expiry, runs each step against BOTH, and requires identical answers and identical books.

M0 lesson: **this passes even for the naive adapter.** Run one operation at a time, it is
correct. Its bug only exists under concurrency (see test_postgres_concurrency.py). Sequential
correctness is necessary, not sufficient.
"""

import asyncio
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from flashsale.inventory.domain.stock_pool import StockPool
from flashsale.shared.clock import FakeClock
from tests.conftest import truncate_inventory
from tests.support.ledgers import FACTORIES

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("adapter", list(FACTORIES))
def test_adapter_matches_model_one_step_at_a_time(pg_url: str, adapter: str) -> None:
    with asyncio.Runner() as runner:
        engine = create_async_engine(pg_url, pool_size=2, max_overflow=0)

        def run[T](coro: Coroutine[Any, Any, T]) -> T:
            return runner.run(coro)

        class ModelVsPostgresAdapter(RuleBasedStateMachine):
            holds = Bundle("holds")

            def __init__(self) -> None:
                super().__init__()
                self.clock = FakeClock()
                self.drop_id = uuid4()
                self.model = StockPool(self.drop_id, 0)
                self.real = FACTORIES[adapter](engine, self.clock)

            @initialize(total=st.integers(0, 25))
            def create_pool(self, total: int) -> None:
                run(truncate_inventory(engine))
                self.model = StockPool(self.drop_id, total)
                run(self.real.create_pool(self.drop_id, total))

            @rule(target=holds, qty=st.integers(1, 6), lease_s=st.integers(1, 600))
            def hold(self, qty: int, lease_s: int) -> UUID:
                h, now = uuid4(), self.clock.now()
                lease_until = now + timedelta(seconds=lease_s)
                expected = self.model.hold(h, qty, lease_until, now)
                assert run(self.real.hold(self.drop_id, h, qty, lease_until)) == expected
                return h

            @rule(h=holds)
            def hold_again(self, h: UUID) -> None:
                """Idempotency: repeating a hold_id must not take stock twice."""
                now = self.clock.now()
                lease_until = now + timedelta(seconds=60)
                expected = self.model.hold(h, 1, lease_until, now)
                assert run(self.real.hold(self.drop_id, h, 1, lease_until)) == expected

            @rule(h=holds)
            def release(self, h: UUID) -> None:
                assert run(self.real.release(h)) == self.model.release(h)

            @rule(h=holds)
            def commit(self, h: UUID) -> None:
                assert run(self.real.commit(h)) == self.model.commit(h, self.clock.now())

            @rule(h=holds)
            def revert(self, h: UUID) -> None:
                assert run(self.real.revert(h)) == self.model.revert(h)

            @rule(seconds=st.integers(1, 300))
            def advance_time(self, seconds: int) -> None:
                self.clock.advance(timedelta(seconds=seconds))

            @rule()
            def expire(self) -> None:
                expected = self.model.expire(self.clock.now())
                assert run(self.real.expire_leases(self.drop_id)) == expected

            @invariant()
            def same_books(self) -> None:
                real = run(self.real.audit(self.drop_id))
                if real is None:  # before create_pool has run
                    return
                assert real == self.model.audit()
                assert real.problems == []

        try:
            run_state_machine_as_test(
                ModelVsPostgresAdapter,
                settings=settings(
                    max_examples=40,
                    stateful_step_count=25,
                    deadline=None,
                    suppress_health_check=[HealthCheck.too_slow],
                ),
            )
        finally:
            run(_dispose(engine))


async def _dispose(engine: AsyncEngine) -> None:
    await engine.dispose()
