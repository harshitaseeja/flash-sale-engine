"""The checker must itself be right, or a green linearizability test means nothing."""

from uuid import uuid4

from flashsale.inventory.domain.stock_pool import (
    CommitResult,
    Held,
    ReleaseResult,
    SoldOut,
    StockPool,
)
from tests.support.linearizability import Op, check


def pool_of(total: int) -> StockPool:
    return StockPool(uuid4(), total)


def test_overlapping_ops_may_take_effect_in_either_order() -> None:
    a, b = uuid4(), uuid4()
    # Both invoked before either returned; b "won" the last unit even though a was invoked first.
    history = [
        Op(1, "hold", a, 1, invoked_ns=0, returned_ns=10, result=SoldOut(0)),
        Op(2, "hold", b, 1, invoked_ns=1, returned_ns=9, result=Held(b)),
    ]
    assert check(history, lambda: pool_of(1))[0]


def test_two_winners_for_one_unit_is_not_linearizable() -> None:
    a, b = uuid4(), uuid4()
    history = [
        Op(1, "hold", a, 1, invoked_ns=0, returned_ns=10, result=Held(a)),
        Op(2, "hold", b, 1, invoked_ns=1, returned_ns=9, result=Held(b)),
    ]
    assert not check(history, lambda: pool_of(1))[0]


def test_real_time_order_is_respected() -> None:
    a, b = uuid4(), uuid4()
    # a finished before b started, so a must come first: a sold out, then b held? Impossible
    # with 1 unit and no release in between.
    history = [
        Op(1, "hold", a, 1, invoked_ns=0, returned_ns=1, result=SoldOut(0)),
        Op(2, "hold", b, 1, invoked_ns=2, returned_ns=3, result=Held(b)),
    ]
    assert not check(history, lambda: pool_of(1))[0]


def test_release_and_commit_cannot_both_win() -> None:
    h = uuid4()
    history = [
        Op(1, "hold", h, 1, invoked_ns=0, returned_ns=1, result=Held(h)),
        Op(1, "release", h, 0, invoked_ns=2, returned_ns=10, result=ReleaseResult.RELEASED),
        Op(2, "commit", h, 0, invoked_ns=3, returned_ns=9, result=CommitResult.SOLD),
    ]
    assert not check(history, lambda: pool_of(1))[0]
    history[2] = Op(2, "commit", h, 0, invoked_ns=3, returned_ns=9, result=CommitResult.REFUSED)
    assert check(history, lambda: pool_of(1))[0]
