"""The Reservation aggregate: example tests for each rule, then random journeys checked against
the invariants that must hold whatever happens (ADR-0002, ADR-0009, ADR-0010, ADR-0015)."""

import contextlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from flashsale.checkout.domain.reservation import (
    AttemptStatus,
    IllegalTransition,
    Obligation,
    ReleaseReason,
    Reservation,
    State,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
X, Y = timedelta(minutes=5), timedelta(minutes=5)


def new(now: datetime = T0) -> Reservation:
    return Reservation.create(
        reservation_id=uuid4(),
        drop_id=uuid4(),
        buyer_id=uuid4(),
        hold_id=uuid4(),
        qty=2,
        unit_price_minor=999_00,
        currency="INR",
        now=now,
        details_window=X,
        payment_window=Y,
    )


def paid(status: AttemptStatus = AttemptStatus.AUTHORIZED) -> Reservation:
    r = new()
    a = r.start_payment(uuid4(), T0)
    r.record_authorization(a.attempt_id, status, "gw_1")
    return r


def test_happy_path_emits_order_placed_once() -> None:
    r = paid()
    assert r.state is State.CAPTURING
    r.record_commit(sold=True)
    r.record_capture(captured=True)
    assert r.state is State.CONFIRMED
    assert [e["type"] for e in r.events] == ["order.placed"]
    assert r.events[0]["amount_minor"] == 2 * 999_00


def test_auto_captured_payment_confirms_on_commit() -> None:
    r = paid(AttemptStatus.CAPTURED)  # e.g. a method without separate capture (ADR-0009 A)
    r.record_commit(sold=True)
    assert r.state is State.CONFIRMED


def test_payment_deadline_is_fixed_once() -> None:
    r = new()
    a = r.start_payment(uuid4(), T0 + timedelta(minutes=1))
    deadline = r.payment_deadline
    r.record_authorization(a.attempt_id, AttemptStatus.DECLINED, None)
    r.start_payment(uuid4(), T0 + timedelta(minutes=3))  # retry after a decline
    assert r.payment_deadline == deadline  # never extended (ADR-0002 rule 2)


def test_only_one_attempt_in_flight() -> None:
    r = new()
    r.start_payment(uuid4(), T0)
    with pytest.raises(IllegalTransition, match="in flight"):
        r.start_payment(uuid4(), T0)


def test_commit_refused_means_void_not_order() -> None:
    r = paid()
    r.record_commit(sold=False)
    assert (r.state, r.release_reason) == (State.RELEASED, ReleaseReason.LOST_HOLD)
    assert r.obligations == {Obligation.VOID_PAYMENT, Obligation.RELEASE_HOLD}
    assert r.events == []


def test_commit_refused_after_auto_capture_means_refund() -> None:
    r = paid(AttemptStatus.CAPTURED)
    r.record_commit(sold=False)
    assert r.obligations == {Obligation.REFUND_PAYMENT, Obligation.RELEASE_HOLD}


def test_capture_failure_reverts_the_sale() -> None:
    r = paid()
    r.record_commit(sold=True)
    r.record_capture(captured=False)
    assert (r.state, r.obligations) == (State.FAILED, {Obligation.REVERT_SALE})


def test_capture_before_commit_is_illegal() -> None:
    with pytest.raises(IllegalTransition, match="commit, then capture"):
        paid().record_capture(captured=True)


def test_unknown_outcome_blocks_release_until_resolved() -> None:
    r = new()
    a = r.start_payment(uuid4(), T0)
    r.record_authorization(a.attempt_id, AttemptStatus.UNKNOWN, None)
    assert not r.expire(T0 + Y + timedelta(seconds=1))  # must ask the gateway first
    assert r.needs_status_check(T0)
    r.give_up_on_unknown()  # the gateway still can't say: release anyway
    assert r.obligations == {Obligation.RELEASE_HOLD}
    r.record_authorization(a.attempt_id, AttemptStatus.AUTHORIZED, "gw_late")  # late success
    assert r.obligations == {Obligation.RELEASE_HOLD, Obligation.VOID_PAYMENT}


def test_deadlines_release_with_reasons() -> None:
    r = new()
    assert not r.expire(T0 + X - timedelta(seconds=1))
    assert r.expire(T0 + X)
    assert (r.state, r.release_reason) == (State.RELEASED, ReleaseReason.EXPIRED)
    r2 = new()
    a = r2.start_payment(uuid4(), T0)
    r2.record_authorization(a.attempt_id, AttemptStatus.DECLINED, None)
    assert r2.expire(T0 + Y)
    assert r2.release_reason is ReleaseReason.PAYMENT_TIMEOUT


def test_details_editable_until_deadline_without_resetting_it() -> None:
    r = new()
    r.submit_details({"city": "Pune"}, T0)
    with pytest.raises(IllegalTransition, match="deadline"):
        r.submit_details({"city": "Goa"}, T0 + X)


class Journeys(RuleBasedStateMachine):
    """Random event sequences, including duplicates and late answers."""

    def __init__(self) -> None:
        super().__init__()
        self.now = T0
        self.r = new()
        self.attempt_ids: list[UUID] = []

    @rule(seconds=st.integers(0, 400))
    def time_passes(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    @rule()
    def pay(self) -> None:
        with contextlib.suppress(IllegalTransition):
            self.attempt_ids.append(self.r.start_payment(uuid4(), self.now).attempt_id)

    @precondition(lambda self: self.attempt_ids)
    @rule(status=st.sampled_from(list(AttemptStatus)), data=st.data())
    def gateway_answers(self, status: AttemptStatus, data: st.DataObject) -> None:
        attempt = data.draw(st.sampled_from(self.attempt_ids))
        self.r.record_authorization(attempt, status, "gw")

    @rule(sold=st.booleans())
    def inventory_answers(self, sold: bool) -> None:
        with contextlib.suppress(IllegalTransition):
            self.r.record_commit(sold)

    @rule(captured=st.booleans())
    def capture_answers(self, captured: bool) -> None:
        with contextlib.suppress(IllegalTransition):
            self.r.record_capture(captured)

    @rule()
    def sweep(self) -> None:
        self.r.expire(self.now)

    @rule()
    def cancel(self) -> None:
        with contextlib.suppress(IllegalTransition):
            self.r.cancel()

    @invariant()
    def confirmed_means_sold_and_paid(self) -> None:
        if self.r.state is State.CONFIRMED:
            assert self.r.committed and self.r.paid_attempt is not None

    @invariant()
    def at_most_one_order_event(self) -> None:
        assert len(self.r.events) <= 1

    @invariant()
    def money_taken_without_a_unit_is_given_back(self) -> None:
        if self.r.state in (State.RELEASED,) and self.r.paid_attempt is not None:
            assert self.r.obligations & {Obligation.VOID_PAYMENT, Obligation.REFUND_PAYMENT}

    @invariant()
    def released_always_returns_stock_or_never_took_it(self) -> None:
        if self.r.state is State.RELEASED:
            assert Obligation.RELEASE_HOLD in self.r.obligations

    @invariant()
    def failed_reverts_the_sale(self) -> None:
        if self.r.state is State.FAILED:
            assert Obligation.REVERT_SALE in self.r.obligations

    @invariant()
    def at_most_one_attempt_in_flight(self) -> None:
        in_flight = [
            a for a in self.r.attempts if a.status in (AttemptStatus.PENDING, AttemptStatus.UNKNOWN)
        ]
        assert len(in_flight) <= 1 or self.r.state is not State.PAYMENT_PENDING


TestJourneys = Journeys.TestCase
