"""Unit tests for the StockPool reference model. No I/O; these run in milliseconds."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule

from flashsale.inventory.domain.stock_pool import (
    CommitResult,
    Held,
    InvalidRequest,
    ReleaseResult,
    RevertResult,
    SoldOut,
    StockPool,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
LEASE = T0 + timedelta(minutes=12)


def pool(total: int = 10) -> StockPool:
    return StockPool(uuid4(), total)


def test_hold_takes_units_all_or_nothing() -> None:
    p = pool(3)
    assert isinstance(p.hold(uuid4(), 2, LEASE, T0), Held)
    assert p.hold(uuid4(), 2, LEASE, T0) == SoldOut(remaining=1)
    assert p.snapshot().available == 1
    p.check_invariants()


def test_hold_is_idempotent_by_hold_id() -> None:
    p, h = pool(5), uuid4()
    assert p.hold(h, 2, LEASE, T0) == p.hold(h, 2, LEASE, T0) == Held(h)
    assert p.snapshot().held == 2


@pytest.mark.parametrize(
    ("qty", "lease_until"), [(0, LEASE), (-1, LEASE), (1, T0), (1, T0 - timedelta(seconds=1))]
)
def test_hold_rejects_impossible_requests(qty: int, lease_until: datetime) -> None:
    with pytest.raises(InvalidRequest):
        pool().hold(uuid4(), qty, lease_until, T0)


def test_release_returns_units_once() -> None:
    p, h = pool(5), uuid4()
    p.hold(h, 2, LEASE, T0)
    assert p.release(h) is ReleaseResult.RELEASED
    assert p.release(h) is ReleaseResult.RELEASED
    assert p.snapshot().available == 5


def test_commit_inside_lease_sells() -> None:
    p, h = pool(5), uuid4()
    p.hold(h, 2, LEASE, T0)
    assert p.commit(h, T0) is CommitResult.SOLD
    assert p.commit(h, T0) is CommitResult.SOLD
    assert p.snapshot() == p.snapshot().__class__(total=5, available=3, held=0, sold=2)


def test_commit_after_lease_is_refused_even_before_the_sweeper_runs() -> None:
    p, h = pool(5), uuid4()
    p.hold(h, 2, LEASE, T0)
    assert p.commit(h, LEASE) is CommitResult.REFUSED
    assert p.snapshot().held == 2  # the sweeper, not commit, returns the units


def test_commit_after_release_is_refused() -> None:
    p, h = pool(5), uuid4()
    p.hold(h, 1, LEASE, T0)
    p.release(h)
    assert p.commit(h, T0) is CommitResult.REFUSED


def test_release_after_commit_does_nothing() -> None:
    p, h = pool(5), uuid4()
    p.hold(h, 1, LEASE, T0)
    p.commit(h, T0)
    assert p.release(h) is ReleaseResult.NOT_ACTIVE
    assert p.snapshot().sold == 1


def test_revert_puts_sold_units_back_on_sale() -> None:
    p, h = pool(5), uuid4()
    p.hold(h, 2, LEASE, T0)
    assert p.revert(h) is RevertResult.NOT_COMMITTED
    p.commit(h, T0)
    assert p.revert(h) is RevertResult.REVERTED
    assert p.revert(h) is RevertResult.REVERTED
    assert p.commit(h, T0) is CommitResult.REFUSED
    assert p.snapshot().available == 5


def test_expire_returns_only_holds_past_their_lease() -> None:
    p, a, b = pool(5), uuid4(), uuid4()
    p.hold(a, 1, LEASE, T0)
    p.hold(b, 1, LEASE + timedelta(minutes=5), T0)
    assert p.expire(LEASE) == 1
    assert p.release(a) is ReleaseResult.NOT_ACTIVE
    assert p.snapshot().held == 1


def test_unknown_holds_are_reported_not_raised() -> None:
    p, h = pool(), uuid4()
    assert p.release(h) is ReleaseResult.UNKNOWN_HOLD
    assert p.commit(h, T0) is CommitResult.UNKNOWN_HOLD
    assert p.revert(h) is RevertResult.UNKNOWN_HOLD


class StockPoolMachine(RuleBasedStateMachine):
    """Random operation sequences against the model alone: the books must always balance."""

    holds = Bundle("holds")

    def __init__(self) -> None:
        super().__init__()
        self.now = T0
        self.pool = StockPool(uuid4(), 20)

    @rule(target=holds, qty=st.integers(1, 6), lease_s=st.integers(1, 600))
    def hold(self, qty: int, lease_s: int) -> UUID:
        h = uuid4()
        self.pool.hold(h, qty, self.now + timedelta(seconds=lease_s), self.now)
        return h

    @rule(h=holds)
    def release(self, h: UUID) -> None:
        self.pool.release(h)

    @rule(h=holds)
    def commit(self, h: UUID) -> None:
        self.pool.commit(h, self.now)

    @rule(h=holds)
    def revert(self, h: UUID) -> None:
        self.pool.revert(h)

    @rule(seconds=st.integers(1, 300))
    def advance_time(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    @rule()
    def expire(self) -> None:
        self.pool.expire(self.now)

    @invariant()
    def books_balance(self) -> None:
        self.pool.check_invariants()


TestStockPoolInvariants = StockPoolMachine.TestCase
