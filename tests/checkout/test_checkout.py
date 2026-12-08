"""Checkout's saga against real Postgres and Redis and the in-process mock gateway, one test per
branch of ADR-0010/0015: happy paths per payment behaviour (ADR-0009), declines, unknowns, lost
holds, capture failures, deadlines, cancellation, limits, idempotency."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from flashsale.checkout.application.facade import (
    ActiveReservationExists,
    BuyerLimitExceeded,
    SoldOut,
    State,
)
from flashsale.checkout.domain.reservation import ReleaseReason
from tests.checkout.conftest import Shop, X, Y

pytestmark = pytest.mark.integration


async def test_card_happy_path(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer, qty=2)
    assert (r.state, await shop.stock()) == (State.HELD, (1, 2, 0))
    await shop.checkout.submit_details(r.reservation_id, buyer, {"city": "Pune"})
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_card", "pay-1-abcdef")
    assert r.state is State.CONFIRMED
    assert await shop.stock() == (1, 0, 2)
    assert [p["status"] for p in await shop.payments()] == ["captured"]
    assert await shop.orders() == 1


async def test_decline_then_retry_succeeds(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_decline", "pay-1-abcdef")
    assert (r.state, r.current_attempt.status) == (State.PAYMENT_PENDING, "declined")  # type: ignore[union-attr]
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_card", "pay-2-abcdef")
    assert r.state is State.CONFIRMED


async def test_auto_captured_method_confirms(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_bank", "pay-1-abcdef")
    assert r.state is State.CONFIRMED
    assert [p["status"] for p in await shop.payments()] == ["captured"]


async def test_capture_failure_reverts_the_sale(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_capture_fail", "pay-1-abcdef")
    assert (r.state, r.obligations) == (State.FAILED, set())  # revert already carried out
    assert await shop.stock() == (3, 0, 0)  # the unit is back on sale
    assert await shop.orders() == 0


async def test_unknown_outcome_is_resolved_by_asking(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.faults.unknown = {"status"}  # the gateway can't even say, for now
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_slow", "pay-1-abcdef")
    assert (r.state, r.current_attempt.status) == (State.PAYMENT_PENDING, "unknown")  # type: ignore[union-attr]
    shop.faults.unknown = set()
    assert await shop.checkout.sweep_once() == 1  # asks the gateway: it did succeed
    r = await shop.checkout.get(r.reservation_id)
    assert r.state is State.CONFIRMED
    assert len(await shop.payments()) == 1  # never charged twice


async def test_timeout_resolved_in_the_same_request(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_slow", "pay-1-abcdef")
    assert r.state is State.CONFIRMED  # authorise timed out; an immediate status query resolved it


async def test_late_success_after_the_lease_is_voided_not_sold(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.faults.unknown = {"status"}
    await shop.checkout.pay(r.reservation_id, buyer, "tok_slow", "pay-1-abcdef")  # unknown
    shop.clock.advance(timedelta(minutes=X + Y + 3))  # past the hold's lease
    shop.faults.unknown = set()
    await shop.checkout.sweep_once()  # status: authorised → commit refused → void
    r = await shop.checkout.get(r.reservation_id)
    assert (r.state, r.release_reason) == (State.RELEASED, ReleaseReason.LOST_HOLD)
    assert r.obligations == set()
    assert [p["status"] for p in await shop.payments()] == ["voided"]  # the card hold released
    assert await shop.orders() == 0


async def test_lost_hold_on_upi_leaves_the_fee_free_auto_refund(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    r0 = await shop.checkout.get(r.reservation_id)
    r0.start_payment(uuid4(), shop.clock.now())  # simulate an attempt we lost track of
    shop.clock.advance(timedelta(minutes=X + Y + 3))
    # A UPI payment that succeeded after our lease: authorised means money already debited.
    resp = await shop.gateway.post(
        "/v1/authorize",
        json={
            "attempt_id": str(r0.attempts[-1].attempt_id),
            "amount_minor": r0.amount_minor,
            "currency": "INR",
            "method_token": "tok_upi",
        },
    )
    assert resp.json()["status"] == "authorized"
    await shop.checkout.store.save(r0, shop.clock.now())
    await shop.checkout.sweep_once()
    r = await shop.checkout.get(r.reservation_id)
    assert r.release_reason is ReleaseReason.LOST_HOLD
    assert [p["status"] for p in await shop.payments()] == ["auto_refund_scheduled"]


async def test_details_deadline_releases_the_stock(shop: Shop) -> None:
    r = await shop.start(uuid4(), qty=2)
    shop.clock.advance(timedelta(minutes=X))
    await shop.checkout.sweep_once()
    r = await shop.checkout.get(r.reservation_id)
    assert (r.state, r.release_reason) == (State.RELEASED, ReleaseReason.EXPIRED)
    assert await shop.stock() == (3, 0, 0)


async def test_cancel_returns_the_stock(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    r = await shop.checkout.cancel(r.reservation_id, buyer)
    assert (r.state, r.obligations) == (State.RELEASED, set())
    assert await shop.stock() == (3, 0, 0)


async def test_one_active_reservation_per_buyer(shop: Shop) -> None:
    buyer = uuid4()
    await shop.start(buyer)
    with pytest.raises(ActiveReservationExists):
        await shop.start(buyer)  # a second tab
    assert await shop.stock() == (2, 1, 0)  # the second tab's hold was released


async def test_buyer_limit_counts_confirmed_orders(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer, qty=2)
    await shop.checkout.pay(r.reservation_id, buyer, "tok_card", "pay-1-abcdef")
    with pytest.raises(BuyerLimitExceeded):
        await shop.start(buyer, qty=1)  # 2 already bought; the limit is 2
    assert await shop.stock() == (1, 0, 2)


async def test_retried_requests_are_idempotent(shop: Shop) -> None:
    buyer = uuid4()
    a = await shop.start(buyer, key="same-key-123")
    b = await shop.start(buyer, key="same-key-123")
    assert a.reservation_id == b.reservation_id and await shop.stock() == (2, 1, 0)
    await shop.checkout.pay(a.reservation_id, buyer, "tok_card", "pay-1-abcdef")
    await shop.checkout.pay(a.reservation_id, buyer, "tok_card", "pay-1-abcdef")
    assert len(await shop.payments()) == 1 and await shop.orders() == 1


async def test_concurrent_duplicate_requests_share_one_reservation(shop: Shop) -> None:
    """A double-click: two in-flight requests with the same key. Both must get the same
    reservation. Before TC-4 the loser hit the unique key and answered 500 (decision log D-045)."""
    buyer = uuid4()
    a, b = await asyncio.gather(
        shop.start(buyer, key="double-click-1"), shop.start(buyer, key="double-click-1")
    )
    assert a.reservation_id == b.reservation_id and await shop.stock() == (2, 1, 0)


async def test_a_retry_never_releases_its_own_reservations_stock(shop: Shop) -> None:
    """Insert-first means a retry re-runs the checks, and its *own* reservation now trips the
    per-buyer limit. That failure must return the reservation, not release the hold, or the
    buyer's units silently go back on sale while their reservation still counts them."""
    buyer = uuid4()
    first = await shop.start(buyer, qty=2, key="limit-retry-1")  # 2 = the per-buyer limit
    again = await shop.start(buyer, qty=2, key="limit-retry-1")
    assert again.reservation_id == first.reservation_id
    assert await shop.stock() == (1, 2, 0)  # still held, not released


async def test_sold_out_takes_nothing(shop: Shop) -> None:
    await shop.start(uuid4(), qty=2)
    await shop.start(uuid4(), qty=1)
    with pytest.raises(SoldOut):
        await shop.start(uuid4(), qty=1)
    assert await shop.stock() == (0, 3, 0)
