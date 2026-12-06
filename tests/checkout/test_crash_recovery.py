"""Crash injection at every step of the saga (ADR-0010 crash table, ADR-0015 section 2).

Each test kills the "process" at one exact point (InjectedCrash), clears the fault (the process
restarted), lets the sweeper run, and requires the right end state. The fixture's teardown then
requires reconciliation to be clean, and each test checks the money side against the gateway:
every captured payment has a confirmed order, every uncaptured one was voided."""

from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest

from flashsale.checkout.application.facade import State
from flashsale.checkout.domain.reservation import SETTLE
from flashsale.inventory.application.sweeper import sweep_once as sweep_leases
from tests.checkout.conftest import Shop, X, Y
from tests.support.faults import InjectedCrash

pytestmark = pytest.mark.integration


async def money_matches_orders(shop: Shop) -> None:
    payments = await shop.payments()
    captured = [p for p in payments if p["status"] == "captured"]
    assert len(captured) == await shop.orders()  # no money without an order, and vice versa
    assert not [p for p in payments if p["status"] == "authorized"]  # nothing left dangling


async def crash_then_recover(shop: Shop, call: Any) -> None:
    with pytest.raises(InjectedCrash):
        await call
    shop.faults.crash = shop.faults.unknown = set()
    shop.ledger_faults.crash = shop.ledger_faults.crash_after = set()
    # The process died; its request won't finish the job. The sweeper waits SETTLE (in case a
    # live request is finishing it), then takes over.
    shop.clock.advance(SETTLE + timedelta(seconds=1))
    await shop.checkout.sweep_once()


async def test_crash_after_hold_before_the_reservation_is_written(shop: Shop) -> None:
    # Checkout took a hold and died before inserting the reservation: an orphan hold.
    await shop.inventory.hold(shop.drop_id, uuid4(), 2, shop.clock.now() + timedelta(minutes=12))
    assert await shop.stock() == (1, 2, 0)
    shop.clock.advance(timedelta(minutes=13))
    await sweep_leases(shop.inventory)  # the lease is the backstop (ADR-0010)
    assert await shop.stock() == (3, 0, 0)


async def test_crash_before_authorize_reaches_the_gateway(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.faults.crash = {"authorize"}
    await crash_then_recover(
        shop, shop.checkout.pay(r.reservation_id, buyer, "tok_card", "k1-abcdef")
    )
    # The gateway has no record. Only once the attempt is old enough that no request for it can
    # still be in flight may we conclude it never arrived (M6 fix; decision log D-032).
    r = await shop.checkout.get(r.reservation_id)
    # Asked once (after SETTLE): "not found" at 11 s old means "unknown", not yet "never".
    assert r.current_attempt.status == "unknown"  # type: ignore[union-attr]
    shop.clock.advance(timedelta(seconds=61))
    await shop.checkout.sweep_once()
    r = await shop.checkout.get(r.reservation_id)
    assert (r.state, r.current_attempt.status) == (State.PAYMENT_PENDING, "declined")  # type: ignore[union-attr]
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_card", "k2-abcdef")  # buyer retries
    assert r.state is State.CONFIRMED
    await money_matches_orders(shop)


async def test_authorize_reached_the_gateway_but_the_answer_was_lost(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.faults.unknown = {"authorize", "status"}  # sent, then the process lost everything
    await shop.checkout.pay(r.reservation_id, buyer, "tok_card", "k1-abcdef")
    shop.faults.unknown = set()
    await shop.checkout.sweep_once()
    assert (await shop.checkout.get(r.reservation_id)).state is State.CONFIRMED
    await money_matches_orders(shop)


async def test_crash_before_commit(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.ledger_faults.crash = {"commit"}
    await crash_then_recover(
        shop, shop.checkout.pay(r.reservation_id, buyer, "tok_card", "k1-abcdef")
    )
    assert (await shop.checkout.get(r.reservation_id)).state is State.CONFIRMED
    await money_matches_orders(shop)


async def test_crash_after_commit_before_we_recorded_it(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.ledger_faults.crash_after = {"commit"}  # Inventory sold it; we never heard
    await crash_then_recover(
        shop, shop.checkout.pay(r.reservation_id, buyer, "tok_card", "k1-abcdef")
    )
    assert (
        await shop.checkout.get(r.reservation_id)
    ).state is State.CONFIRMED  # commit is idempotent
    assert await shop.stock() == (2, 0, 1)
    await money_matches_orders(shop)


async def test_crash_before_capture(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.faults.crash = {"capture"}
    await crash_then_recover(
        shop, shop.checkout.pay(r.reservation_id, buyer, "tok_card", "k1-abcdef")
    )
    assert (await shop.checkout.get(r.reservation_id)).state is State.CONFIRMED
    await money_matches_orders(shop)


async def test_capture_answer_lost_then_retried_idempotently(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.faults.unknown = {"capture"}  # the capture happened; we didn't hear
    r = await shop.checkout.pay(r.reservation_id, buyer, "tok_card", "k1-abcdef")
    assert r.state is State.CAPTURING
    shop.faults.unknown = set()
    shop.clock.advance(SETTLE + timedelta(seconds=1))
    await shop.checkout.sweep_once()
    assert (await shop.checkout.get(r.reservation_id)).state is State.CONFIRMED
    assert [p["status"] for p in await shop.payments()] == ["captured"]  # captured once
    await money_matches_orders(shop)


async def test_crash_while_releasing_after_cancel(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer, qty=2)
    shop.ledger_faults.crash = {"release"}
    await crash_then_recover(shop, shop.checkout.cancel(r.reservation_id, buyer))
    r = await shop.checkout.get(r.reservation_id)
    assert (r.state, r.obligations) == (State.RELEASED, set())
    assert await shop.stock() == (3, 0, 0)


async def test_crash_while_reverting_a_failed_capture(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.ledger_faults.crash = {"revert"}
    await crash_then_recover(
        shop, shop.checkout.pay(r.reservation_id, buyer, "tok_capture_fail", "k1-abcdef")
    )
    r = await shop.checkout.get(r.reservation_id)
    assert (r.state, r.obligations) == (State.FAILED, set())
    assert await shop.stock() == (3, 0, 0)


async def test_void_answer_lost_is_retried(shop: Shop) -> None:
    buyer = uuid4()
    r = await shop.start(buyer)
    shop.faults.unknown = {"status"}
    await shop.checkout.pay(r.reservation_id, buyer, "tok_slow", "k1-abcdef")
    shop.clock.advance(timedelta(minutes=X + Y + 3))  # lease gone
    shop.faults.unknown = {"void"}
    await shop.checkout.sweep_once()  # authorised → commit refused → void (answer lost)
    r = await shop.checkout.get(r.reservation_id)
    assert r.state is State.RELEASED and r.obligations  # still owes the void
    shop.faults.unknown = set()
    await shop.checkout.sweep_once()
    assert (await shop.checkout.get(r.reservation_id)).obligations == set()
    await money_matches_orders(shop)


async def test_sweeper_racing_an_in_flight_authorize_never_orphans_the_payment(shop: Shop) -> None:
    """Regression (M6 fault injection): while the buyer's request was still authorising, the
    sweeper asked the gateway, got 'not found' (not recorded yet), and our ACL called that
    DECLINED. The authorisation then succeeded; nobody voided it; an authorised payment was
    left with no order. 'Not found' now stays UNKNOWN while the attempt is young, a fresh
    PENDING attempt is left to its request, and a version conflict re-applies the answer."""
    import asyncio

    buyer = uuid4()
    r = await shop.start(buyer)
    real_authorize = shop.faults.inner.authorize
    release = asyncio.Event()

    async def slow_authorize(*args: Any) -> Any:
        await release.wait()  # the gateway hasn't recorded the payment yet
        return await real_authorize(*args)

    shop.faults.inner.authorize = slow_authorize  # type: ignore[method-assign]
    paying = asyncio.create_task(
        shop.checkout.pay(r.reservation_id, buyer, "tok_card", "k1-abcdef")
    )
    await asyncio.sleep(0.05)
    shop.clock.advance(timedelta(seconds=11))  # past SETTLE: the sweeper now looks at it
    await shop.checkout.sweep_once()  # status: not found (young) → stays unknown, not declined
    mid = await shop.checkout.get(r.reservation_id)
    assert mid.current_attempt.status in ("pending", "unknown")  # type: ignore[union-attr]
    release.set()
    done = await paying
    assert done.state is State.CONFIRMED
    await money_matches_orders(shop)


async def test_pay_reports_progress_when_the_sweeper_wins_a_race(shop: Shop) -> None:
    """Regression (M6 NFR run): the sweeper drove a CAPTURING reservation while the buyer's
    request was finishing it; the request's save lost the version race and returned 500. Both
    are idempotent, so the request now reloads and reports the state instead."""
    from flashsale.checkout.application.ports import ConcurrentUpdate

    store = shop.checkout.store
    real_save = store.save
    calls = {"n": 0}

    async def save_losing_once(r: Any, now: Any) -> None:
        calls["n"] += 1
        if r.state is State.CAPTURING and r.committed and calls.setdefault("raced", 0) == 0:
            calls["raced"] = 1
            await shop.checkout.drive(await shop.checkout.get(r.reservation_id))  # "the sweeper"
            raise ConcurrentUpdate(r.reservation_id)
        await real_save(r, now)

    store.save = save_losing_once  # type: ignore[method-assign]
    buyer = uuid4()
    res = await shop.start(buyer)
    r = await shop.checkout.pay(res.reservation_id, buyer, "tok_card", "k1-abcdef")
    store.save = real_save  # type: ignore[method-assign]
    assert calls["raced"] == 1
    assert r.state is State.CONFIRMED  # no 500: the request reports what the sweeper finished
    await money_matches_orders(shop)
