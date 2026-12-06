"""The Reservation aggregate (ADR-0002, ADR-0010, ADR-0015; depth 1, ADR-0006).

Pure: no I/O, time passed in. Every method either moves the state machine or refuses with
`IllegalTransition`. Work the outside world must still do is recorded as *obligations*
(release / void / revert / refund the hold or payment) that stay set until done, so a crash
between "decided" and "done" is finished by the sweeper (ADR-0015 section 2).

    HELD ──pay──▶ PAYMENT_PENDING ──authorised──▶ CAPTURING ──committed+captured──▶ CONFIRMED
     │               │   ▲ declined: retry            │ commit refused: void, RELEASED(lost_hold)
     │               │   └ unknown: sweeper asks      │ capture failed: revert, FAILED
     ▼               ▼
    RELEASED(expired | cancelled | payment_timeout)
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID


class IllegalTransition(Exception):
    """The request doesn't make sense in the reservation's current state."""


class State(StrEnum):
    HELD = "held"
    PAYMENT_PENDING = "payment_pending"
    CAPTURING = "capturing"
    CONFIRMED = "confirmed"
    RELEASED = "released"
    FAILED = "failed"


ACTIVE = {State.HELD, State.PAYMENT_PENDING, State.CAPTURING}


class ReleaseReason(StrEnum):
    EXPIRED = "expired"  # details deadline X passed
    CANCELLED = "cancelled"
    PAYMENT_TIMEOUT = "payment_timeout"  # payment deadline Y passed with no success
    LOST_HOLD = "lost_hold"  # authorised, but Inventory refused the commit (lease ended)


class AttemptStatus(StrEnum):
    PENDING = "pending"  # sent; no answer recorded yet (a crash here looks like UNKNOWN)
    AUTHORIZED = "authorized"
    CAPTURED = "captured"  # auto-captured at authorisation (no separate capture, ADR-0009 A)
    DECLINED = "declined"
    UNKNOWN = "unknown"  # timed out: ask the gateway, never guess


IN_FLIGHT = {AttemptStatus.PENDING, AttemptStatus.UNKNOWN}

# A PENDING attempt this young is still being sent by a buyer's request: leave it to that
# request (M6: the sweeper racing it is how an authorisation got orphaned).
SETTLE = timedelta(seconds=10)
# Only after this long can "the gateway has no record of it" mean "it never arrived": far beyond
# any request timeout (2 s), so no authorise call for it can still be on its way.
NEVER_ARRIVED_AFTER = timedelta(seconds=60)
TOOK_MONEY = {AttemptStatus.AUTHORIZED, AttemptStatus.CAPTURED}
DECIDED = TOOK_MONEY | {AttemptStatus.DECLINED}


class Obligation(StrEnum):
    RELEASE_HOLD = "release_hold"
    VOID_PAYMENT = "void_payment"
    REFUND_PAYMENT = "refund_payment"  # an auto-captured payment can't be voided
    REVERT_SALE = "revert_sale"


@dataclass(frozen=True)
class Attempt:
    attempt_id: UUID
    status: AttemptStatus = AttemptStatus.PENDING
    gateway_ref: str | None = None
    started_at: datetime | None = None


@dataclass
class Reservation:
    reservation_id: UUID
    drop_id: UUID
    buyer_id: UUID
    hold_id: UUID
    qty: int
    unit_price_minor: int
    currency: str
    details_deadline: datetime
    payment_window: timedelta  # Y, fixed when the reservation is made (ADR-0002 rule 2)
    state: State = State.HELD
    payment_deadline: datetime | None = None
    release_reason: ReleaseReason | None = None
    details: dict[str, Any] | None = None
    attempts: list[Attempt] = field(default_factory=list)
    committed: bool = False  # Inventory said SOLD for our hold
    obligations: set[Obligation] = field(default_factory=set)
    events: list[dict[str, Any]] = field(default_factory=list)  # to publish, then cleared
    version: int = 0

    # --- creation ---------------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        *,
        reservation_id: UUID,
        drop_id: UUID,
        buyer_id: UUID,
        hold_id: UUID,
        qty: int,
        unit_price_minor: int,
        currency: str,
        now: datetime,
        details_window: timedelta,
        payment_window: timedelta,
    ) -> Reservation:
        if qty <= 0:
            raise IllegalTransition("qty must be positive")
        return cls(
            reservation_id=reservation_id,
            drop_id=drop_id,
            buyer_id=buyer_id,
            hold_id=hold_id,
            qty=qty,
            unit_price_minor=unit_price_minor,
            currency=currency,
            details_deadline=now + details_window,
            payment_window=payment_window,
        )

    @property
    def amount_minor(self) -> int:
        return self.qty * self.unit_price_minor

    @property
    def current_attempt(self) -> Attempt | None:
        return self.attempts[-1] if self.attempts else None

    def _require(self, *states: State) -> None:
        if self.state not in states:
            raise IllegalTransition(f"not allowed while {self.state}")

    def _set_attempt(self, attempt: Attempt) -> None:
        self.attempts = [
            a if a.attempt_id != attempt.attempt_id else attempt for a in self.attempts
        ]

    # --- the buyer's journey ----------------------------------------------------------------

    def submit_details(self, details: dict[str, Any], now: datetime) -> None:
        self._require(State.HELD, State.PAYMENT_PENDING)  # going back to edit is allowed...
        if self.state is State.HELD and now >= self.details_deadline:
            raise IllegalTransition("the details deadline has passed")
        self.details = details  # ...but no timer resets (ADR-0002 rule 2)

    def start_payment(self, attempt_id: UUID, now: datetime) -> Attempt:
        """HELD → PAYMENT_PENDING on the first attempt (Y starts now, once); a retry after a
        decline stays in PAYMENT_PENDING. Only one attempt may be in flight (ADR-0002 rule 3)."""
        if self.state is State.HELD:
            if now >= self.details_deadline:
                raise IllegalTransition("the details deadline has passed")
            self.state = State.PAYMENT_PENDING
            self.payment_deadline = now + self.payment_window
        elif self.state is State.PAYMENT_PENDING:
            assert self.payment_deadline is not None
            if now >= self.payment_deadline:
                raise IllegalTransition("the payment deadline has passed")
            current = self.current_attempt
            if current is not None and current.status in IN_FLIGHT:
                raise IllegalTransition("a payment attempt is already in flight")
        else:
            raise IllegalTransition(f"not allowed while {self.state}")
        attempt = Attempt(attempt_id, started_at=now)
        self.attempts.append(attempt)
        return attempt

    def record_not_found(self, attempt_id: UUID, now: datetime) -> None:
        """The gateway has no record of this attempt. Old enough: it never arrived, so treat it
        as declined (no money moved). Young: it may still be on its way, so it stays unknown."""
        attempt = next((a for a in self.attempts if a.attempt_id == attempt_id), None)
        if attempt is None or attempt.status not in IN_FLIGHT:
            return
        old = attempt.started_at is None or now - attempt.started_at >= NEVER_ARRIVED_AFTER
        self.record_authorization(
            attempt_id, AttemptStatus.DECLINED if old else AttemptStatus.UNKNOWN, None
        )

    def record_authorization(
        self, attempt_id: UUID, status: AttemptStatus, ref: str | None
    ) -> None:
        """The gateway's answer to an authorisation (or a later status query)."""
        attempt = next((a for a in self.attempts if a.attempt_id == attempt_id), None)
        if attempt is None:
            raise IllegalTransition("unknown payment attempt")
        if attempt.status in (
            AttemptStatus.AUTHORIZED,
            AttemptStatus.CAPTURED,
            AttemptStatus.DECLINED,
        ):
            return  # already decided; answers are idempotent
        self._set_attempt(replace(attempt, status=status, gateway_ref=ref or attempt.gateway_ref))
        if status not in TOOK_MONEY:
            return
        if self.state is State.PAYMENT_PENDING:
            self.state = State.CAPTURING  # persisted before any further remote call
        elif self.state is State.RELEASED:
            # A late success after release: give the money back (ADR-0002 rule 5, ADR-0009).
            self.obligations.add(
                Obligation.REFUND_PAYMENT
                if status is AttemptStatus.CAPTURED
                else Obligation.VOID_PAYMENT
            )

    @property
    def paid_attempt(self) -> Attempt | None:
        return next(
            (
                a
                for a in self.attempts
                if a.status in (AttemptStatus.AUTHORIZED, AttemptStatus.CAPTURED)
            ),
            None,
        )

    def record_commit(self, sold: bool) -> None:
        """Inventory's referee decision on our hold (ADR-0010 section 3c)."""
        self._require(State.CAPTURING)
        if sold:
            self.committed = True
            if (a := self.paid_attempt) and a.status is AttemptStatus.CAPTURED:
                self._confirm()  # auto-captured: the money already moved
            return
        # The lease ran out before we could sell: no unit, so the money must go back. Also
        # release the hold ourselves (idempotent) rather than wait for Inventory's lease sweeper:
        # stock returns at once, and every RELEASED reservation is settled the same way. Found
        # by reconciliation (M4): "RELEASED but hold is active" until the next lease sweep.
        self._release(ReleaseReason.LOST_HOLD)
        captured = (a := self.paid_attempt) is not None and a.status is AttemptStatus.CAPTURED
        self.obligations.add(Obligation.REFUND_PAYMENT if captured else Obligation.VOID_PAYMENT)

    def record_capture(self, captured: bool) -> None:
        """Only for definite outcomes; an unknown capture just stays CAPTURING (sweeper retries)."""
        self._require(State.CAPTURING)
        if not self.committed:
            raise IllegalTransition("capture before commit (ADR-0010: commit, then capture)")
        if captured:
            self._confirm()
            return
        # Definite failure: the unit was sold but no money came. Compensate (ADR-0010 3d).
        self.state = State.FAILED
        self.obligations.add(Obligation.REVERT_SALE)

    def _confirm(self) -> None:
        self.state = State.CONFIRMED
        self.events.append(
            {
                "type": "order.placed",
                "order_id": str(self.reservation_id),
                "drop_id": str(self.drop_id),
                "buyer_id": str(self.buyer_id),
                "qty": self.qty,
                "amount_minor": self.amount_minor,
                "currency": self.currency,
                "details": self.details or {},
            }
        )

    # --- time and the buyer giving up ---------------------------------------------------------

    def cancel(self) -> None:
        if (
            self.state is State.PAYMENT_PENDING
            and (a := self.current_attempt)
            and a.status in IN_FLIGHT
        ):
            raise IllegalTransition("can't cancel while a payment is in flight")
        self._require(State.HELD, State.PAYMENT_PENDING)
        self._release(ReleaseReason.CANCELLED)

    def unresolved_attempt(self, now: datetime) -> Attempt | None:
        """An attempt whose outcome we must still learn from the gateway: UNKNOWN (its request
        gave up), or PENDING for longer than SETTLE (its request must have died). Checked in
        any state, including after release: a late success must still be found and voided."""
        for a in self.attempts:
            if a.status is AttemptStatus.UNKNOWN:
                return a
            if a.status is AttemptStatus.PENDING and (
                a.started_at is None or now - a.started_at >= SETTLE
            ):
                return a
        return None

    def needs_status_check(self, now: datetime) -> bool:
        """Ask the gateway before releasing (ADR-0002 rule 4), and keep asking after release
        until every attempt's outcome is definite."""
        return self.unresolved_attempt(now) is not None

    def _payment_in_flight(self) -> bool:
        a = self.current_attempt
        return a is not None and a.status in IN_FLIGHT

    def expire(self, now: datetime) -> bool:
        """Apply whichever deadline has passed. Returns True if the state changed. Refuses to
        release a payment whose outcome is unknown: the sweeper must ask the gateway first."""
        if self.state is State.HELD and now >= self.details_deadline:
            self._release(ReleaseReason.EXPIRED)
            return True
        if self.state is State.PAYMENT_PENDING:
            assert self.payment_deadline is not None
            if now >= self.payment_deadline and not self._payment_in_flight():
                self._release(ReleaseReason.PAYMENT_TIMEOUT)
                return True
        return False

    def give_up_on_unknown(self) -> None:
        """Y passed and the gateway still can't say: release anyway, the stock must keep moving
        (ADR-0002 rule 4). If the payment later turns out to have succeeded, record_authorization
        on a RELEASED reservation creates a void/refund obligation."""
        self._require(State.PAYMENT_PENDING)
        self._release(ReleaseReason.PAYMENT_TIMEOUT)

    def _release(self, reason: ReleaseReason) -> None:
        self.state = State.RELEASED
        self.release_reason = reason
        self.obligations.add(Obligation.RELEASE_HOLD)

    def fulfil(self, obligation: Obligation) -> None:
        self.obligations.discard(obligation)

    def next_due(self, now: datetime) -> datetime | None:
        """When the sweeper should next look at this reservation (indexed column)."""
        if self.obligations or self.needs_status_check(now):
            return now
        if self.state is State.CAPTURING:
            # The buyer's request is probably finishing this (commit, capture) right now: give it
            # SETTLE before the sweeper steps in (M6: they raced, and the loser got a 500).
            paid = self.paid_attempt
            started = paid.started_at if paid and paid.started_at else None
            return now if started is None else max(now, started + SETTLE)
        pending = [
            a.started_at
            for a in self.attempts
            if a.status is AttemptStatus.PENDING and a.started_at is not None
        ]
        if pending:  # a request is talking to the gateway: look again once it should be done
            return min(pending) + SETTLE
        if self.state is State.HELD:
            return self.details_deadline
        if self.state is State.PAYMENT_PENDING:
            return self.payment_deadline
        return None
