"""Checkout's use cases: the saga orchestrator (ADR-0010, ADR-0015).

Every step against another system goes through that context's facade and is idempotent, so the
same `drive()` serves the buyer's request (fast path) and the sweeper (finishing anything a crash
or an UNKNOWN left behind). The order of steps is ADR-0010's: hold → reserve; authorise →
CAPTURING (persisted) → commit → capture → CONFIRMED; compensations recorded as obligations and
retried until done.
"""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import UUID

from flashsale.admission.application.facade import AdmissionFacade, AdmissionPass
from flashsale.checkout.application.ports import (
    ActiveReservationExists,
    BuyerLimitExceeded,
    ConcurrentUpdate,
    DuplicateRequest,
    ReservationStore,
)
from flashsale.checkout.domain.reservation import (
    AttemptStatus,
    IllegalTransition,
    Obligation,
    Reservation,
    State,
)
from flashsale.drop.application.facade import DropConfig, DropFacade, DropState
from flashsale.inventory.application.facade import CommitResult, Held, HoldState, InventoryFacade
from flashsale.payments.application.facade import (
    AuthStatus,
    CaptureStatus,
    PaymentGateway,
    SettleStatus,
)
from flashsale.shared.clock import Clock

log = logging.getLogger("flashsale.checkout")

HOLD_GRACE = timedelta(minutes=2)  # ADR-0015 section 8: covers "ask the gateway" after Y
_NS = uuid.UUID("6f1b8a1e-7c33-4b2e-9a55-1d2e3f4a5b6c")  # namespace for derived ids

__all__ = [
    "ActiveReservationExists",
    "BuyerLimitExceeded",
    "CheckoutFacade",
    "IllegalTransition",
    "NotYours",
    "QtyNotAllowed",
    "Reservation",
    "SoldOut",
    "State",
    "UnknownReservation",
]


class SoldOut(Exception):
    pass


class QtyNotAllowed(ValueError):
    pass


class UnknownReservation(LookupError):
    pass


class NotYours(PermissionError):
    pass


_AUTH_TO_ATTEMPT = {
    AuthStatus.AUTHORIZED: AttemptStatus.AUTHORIZED,
    AuthStatus.CAPTURED: AttemptStatus.CAPTURED,
    AuthStatus.DECLINED: AttemptStatus.DECLINED,
    AuthStatus.UNKNOWN: AttemptStatus.UNKNOWN,
}


def _apply(r: Reservation, attempt_id: UUID, status: AuthStatus, ref: str | None, now: Any) -> None:
    """Record the gateway's answer. NOT_FOUND is decided by the aggregate from the attempt's
    age, never mapped straight to DECLINED (three outcomes, not two)."""
    if status is AuthStatus.NOT_FOUND:
        r.record_not_found(attempt_id, now)
    else:
        r.record_authorization(attempt_id, _AUTH_TO_ATTEMPT[status], ref)


@dataclass(frozen=True)
class CheckoutFacade:
    store: ReservationStore
    inventory: InventoryFacade
    admission: AdmissionFacade
    drops: DropFacade
    payments: PaymentGateway
    clock: Clock
    # A scheduled drop's settings are frozen (Drop context), so each process keeps them after
    # the first read: one transaction fewer per reserve (TC-4, decision log D-045).
    _configs: dict[UUID, DropConfig] = field(default_factory=dict, compare=False, repr=False)

    async def _config(self, drop_id: UUID) -> DropConfig:
        if (c := self._configs.get(drop_id)) is not None:
            return c
        drop = await self.drops.get(None, drop_id)
        if drop.state is not DropState.DRAFT:  # frozen from here on
            if len(self._configs) > 10_000:
                self._configs.clear()
            self._configs[drop_id] = drop.config
        return drop.config

    # --- starting checkout (ADR-0010 section 3a) --------------------------------------------

    async def start(self, admission_token: str, qty: int, idempotency_key: str) -> Reservation:
        passed: AdmissionPass = self.admission.verify_admission(admission_token)  # offline
        if not 1 <= qty <= passed.max_units:
            raise QtyNotAllowed(f"qty must be within 1..{passed.max_units}")
        # Insert first (TC-4): no idempotency lookup up front. A retry is recognised further down,
        # when its deterministic hold is already there and its insert conflicts.
        c = await self._config(passed.drop_id)
        now = self.clock.now()
        hold_id = uuid.uuid5(_NS, f"hold:{passed.buyer_id}:{idempotency_key}")
        x, y = timedelta(minutes=c.details_minutes), timedelta(minutes=c.payment_minutes)
        held = await self.inventory.hold(passed.drop_id, hold_id, qty, now + x + y + HOLD_GRACE)
        if not isinstance(held, Held):
            raise SoldOut
        r = Reservation.create(
            reservation_id=uuid.uuid5(_NS, f"res:{hold_id}"),
            drop_id=passed.drop_id,
            buyer_id=passed.buyer_id,
            hold_id=hold_id,
            qty=qty,
            unit_price_minor=c.unit_price_minor,
            currency=c.currency,
            now=now,
            details_window=x,
            payment_window=y,
        )
        try:
            await self.store.insert_new(r, idempotency_key, c.buyer_limit, now)
        except (DuplicateRequest, ActiveReservationExists, BuyerLimitExceeded) as failed:
            # Is this request a retry? Its own earlier reservation trips every one of these checks
            # (same key, "already active", counted against the limit), and the hold it got back
            # is that reservation's hold, which must never be released here.
            existing = await self.store.by_request(passed.buyer_id, idempotency_key)
            if existing is not None:
                return existing
            if isinstance(failed, DuplicateRequest):
                raise  # can't happen: a duplicate key means the row exists
            await self.inventory.release(hold_id)  # the other tab won: give the units back
            raise
        try:  # the admission became a hold: stop counting it as outstanding (ADR-0015 section 7)
            await self.admission.consume(passed.drop_id, passed.buyer_id)
        except Exception:  # best effort: an unconsumed admission just expires
            log.warning("could not consume admission for %s", passed.buyer_id, exc_info=True)
        return r

    async def get(self, reservation_id: UUID, buyer_id: UUID | None = None) -> Reservation:
        r = await self.store.get(reservation_id)
        if r is None:
            raise UnknownReservation(reservation_id)
        if buyer_id is not None and r.buyer_id != buyer_id:
            raise NotYours(reservation_id)
        return r

    async def submit_details(
        self, reservation_id: UUID, buyer_id: UUID, details: dict[str, Any]
    ) -> Reservation:
        r = await self.get(reservation_id, buyer_id)
        r.submit_details(details, self.clock.now())
        await self.store.save(r, self.clock.now())
        return r

    async def cancel(self, reservation_id: UUID, buyer_id: UUID) -> Reservation:
        r = await self.get(reservation_id, buyer_id)
        if r.state is State.RELEASED:
            return r  # idempotent
        r.cancel()
        await self.store.save(r, self.clock.now())  # decided: released (ADR-0010 section 3e)
        return await self._settle(r)  # then give the stock back

    # --- paying (ADR-0010 sections 3c and 3d) -----------------------------------------------

    async def pay(
        self, reservation_id: UUID, buyer_id: UUID, method_token: str, idempotency_key: str
    ) -> Reservation:
        r = await self.get(reservation_id, buyer_id)
        attempt_id = uuid.uuid5(_NS, f"pay:{reservation_id}:{idempotency_key}")
        if all(a.attempt_id != attempt_id for a in r.attempts):
            r.start_payment(attempt_id, self.clock.now())
            await self.store.save(r, self.clock.now())  # PENDING is durable before we call out
        attempt = next(a for a in r.attempts if a.attempt_id == attempt_id)
        if attempt.status in (AttemptStatus.PENDING, AttemptStatus.UNKNOWN):
            result = await self.payments.authorize(
                attempt_id, r.amount_minor, r.currency, method_token
            )
            for _ in range(3):  # the sweeper may have saved meanwhile: reload and re-apply
                _apply(r, attempt_id, result.status, result.ref, self.clock.now())
                try:
                    await self.store.save(r, self.clock.now())
                    break
                except ConcurrentUpdate:
                    r = await self.get(reservation_id, buyer_id)
        try:
            return await self.drive(r)
        except ConcurrentUpdate:
            # The sweeper is driving it at this moment (every step is idempotent): report where
            # it stands rather than failing the buyer's request.
            return await self.get(reservation_id, buyer_id)

    async def drive(self, r: Reservation) -> Reservation:
        """Move a reservation as far as it can go right now. Idempotent and safe to repeat:
        the buyer's request calls it, and so does the sweeper after a crash or an UNKNOWN."""
        now = self.clock.now()
        if (a := r.unresolved_attempt(now)) is not None:
            result = await self.payments.status(a.attempt_id)
            _apply(r, a.attempt_id, result.status, result.ref, now)
            if (
                r.state is State.PAYMENT_PENDING
                and r.needs_status_check(now)
                and r.payment_deadline is not None
                and now >= r.payment_deadline + HOLD_GRACE
            ):
                r.give_up_on_unknown()  # still unknown well past Y: the stock must move on
            await self.store.save(r, now)
        if r.expire(now):
            await self.store.save(r, now)
        if r.state is State.CAPTURING and not r.committed:
            outcome = await self.inventory.commit(r.hold_id)
            r.record_commit(sold=outcome is CommitResult.SOLD)
            await self.store.save(r, now)
        if r.state is State.CAPTURING and r.committed:
            paid = r.paid_attempt
            assert paid is not None and paid.gateway_ref is not None
            captured = await self.payments.capture(paid.gateway_ref)
            if captured is not CaptureStatus.UNKNOWN:  # unknown: stay CAPTURING, retry later
                r.record_capture(captured is CaptureStatus.CAPTURED)
                await self.store.save(r, now)
        return await self._settle(r)

    async def _settle(self, r: Reservation) -> Reservation:
        """Carry out recorded obligations. Each is idempotent; an UNKNOWN leaves it for the
        sweeper (ADR-0010: decide first, then act, so a crash in between loses nothing)."""
        for obligation in sorted(r.obligations):
            done = False
            ref = r.paid_attempt.gateway_ref if r.paid_attempt else None
            if obligation is Obligation.RELEASE_HOLD:
                await self.inventory.release(r.hold_id)
                done = True
            elif obligation is Obligation.REVERT_SALE:
                await self.inventory.revert(r.hold_id)
                done = True
            elif obligation is Obligation.VOID_PAYMENT and ref is not None:
                done = await self.payments.void(ref) is SettleStatus.DONE
            elif obligation is Obligation.REFUND_PAYMENT and ref is not None:
                done = await self.payments.refund(ref) is SettleStatus.DONE
            if done:
                r.fulfil(obligation)
                await self.store.save(r, self.clock.now())
        return r

    # --- the backstop (ADR-0015 section 2) ----------------------------------------------------

    async def sweep_once(self, batch: int = 100) -> int:
        """Drive every reservation whose deadline has passed or that has unfinished work."""
        driven = 0
        for reservation_id in await self.store.due(self.clock.now(), batch):
            try:
                r = await self.get(reservation_id)
                await self.drive(r)
                driven += 1
            except ConcurrentUpdate:
                continue  # the buyer's request is driving it right now; next pass will see
            except Exception:
                log.exception("drive failed for reservation %s", reservation_id)
        return driven

    # --- reconciliation (ADR-0010 section 4) ------------------------------------------------

    async def reconcile(self, drop_id: UUID) -> list[str]:
        """Cross-context invariants, checked rather than trusted. Empty list = consistent.

        Only settled reservations (no obligations left) are judged: one mid-saga is allowed to
        disagree briefly with Inventory, within the bounds ADR-0010 lists."""
        holds = await self.inventory.hold_states(drop_id)
        problems: list[str] = []
        sold_by_checkout = 0
        for r in await self.store.for_drop(drop_id):
            hold = holds.get(r.hold_id)
            rid = str(r.reservation_id)[:8]
            if r.state is State.CONFIRMED:
                sold_by_checkout += r.qty
                if hold is not HoldState.COMMITTED:
                    problems.append(f"{rid}: CONFIRMED but hold is {hold}")
            if r.obligations:
                continue
            if r.state is State.FAILED and hold is not HoldState.REVERTED:
                problems.append(f"{rid}: FAILED but hold is {hold} (not reverted)")
            if r.state is State.RELEASED and hold in (HoldState.ACTIVE, HoldState.COMMITTED):
                problems.append(f"{rid}: RELEASED but hold is {hold}")
            if r.state is State.CAPTURING and r.committed and hold is not HoldState.COMMITTED:
                problems.append(f"{rid}: committed but hold is {hold}")
        owned = {r.hold_id for r in await self.store.for_drop(drop_id)}
        for hold_id, state in holds.items():
            if state is HoldState.COMMITTED and hold_id not in owned:
                problems.append(f"hold {str(hold_id)[:8]} COMMITTED with no reservation")
        snap = await self.inventory.snapshot(drop_id)
        if snap.sold < sold_by_checkout:
            problems.append(f"inventory sold {snap.sold} < confirmed {sold_by_checkout}")
        return problems
