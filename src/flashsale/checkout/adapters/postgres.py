"""Postgres ReservationStore (schema `checkout`). The aggregate is one row; saves are optimistic
(`WHERE version = :expected`) and publish the aggregate's events through the outbox atomically."""

import json
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.types import Text, Uuid

from flashsale.checkout.application.ports import (
    ActiveReservationExists,
    BuyerLimitExceeded,
    ConcurrentUpdate,
    DuplicateRequest,
)
from flashsale.checkout.domain.reservation import (
    Attempt,
    AttemptStatus,
    Obligation,
    ReleaseReason,
    Reservation,
    State,
)
from flashsale.platform.outbox import enqueue

_COLS = """reservation_id, drop_id, buyer_id, hold_id, qty, unit_price_minor, currency, state,
           release_reason, details, attempts, committed, obligations, details_deadline,
           payment_window_s, payment_deadline, due_at, version"""

_U = (
    bindparam("reservation_id", type_=Uuid),
    bindparam("drop_id", type_=Uuid),
    bindparam("buyer_id", type_=Uuid),
    bindparam("hold_id", type_=Uuid),
    bindparam("details", type_=JSONB),
    bindparam("attempts", type_=JSONB),
    bindparam("obligations", type_=ARRAY(Text())),
)

_INSERT = text(f"""
    INSERT INTO checkout.reservations ({_COLS}, idempotency_key)
    VALUES (:reservation_id, :drop_id, :buyer_id, :hold_id, :qty, :unit_price_minor, :currency,
            :state, :release_reason, :details, :attempts, :committed, :obligations,
            :details_deadline, :payment_window_s, :payment_deadline, :due_at, :version,
            :idempotency_key)
""").bindparams(*_U)

_UPDATE = text("""
    UPDATE checkout.reservations
       SET state = :state, release_reason = :release_reason, details = :details,
           attempts = :attempts, committed = :committed, obligations = :obligations,
           payment_deadline = :payment_deadline, due_at = :due_at, version = :version + 1
     WHERE reservation_id = :reservation_id AND version = :version
""").bindparams(
    bindparam("reservation_id", type_=Uuid),
    bindparam("details", type_=JSONB),
    bindparam("attempts", type_=JSONB),
    bindparam("obligations", type_=ARRAY(Text())),
)

_BOUGHT = text("""
    SELECT COALESCE(SUM(qty), 0) FROM checkout.reservations
     WHERE drop_id = :drop_id AND buyer_id = :buyer_id
       AND state IN ('held', 'payment_pending', 'capturing', 'confirmed')
""").bindparams(bindparam("drop_id", type_=Uuid), bindparam("buyer_id", type_=Uuid))

_GET = text(f"SELECT {_COLS} FROM checkout.reservations WHERE reservation_id = :id").bindparams(
    bindparam("id", type_=Uuid)
)
_BY_REQUEST = text(
    f"SELECT {_COLS} FROM checkout.reservations WHERE buyer_id = :b AND idempotency_key = :k"
).bindparams(bindparam("b", type_=Uuid))
_FOR_DROP = text(f"SELECT {_COLS} FROM checkout.reservations WHERE drop_id = :d").bindparams(
    bindparam("d", type_=Uuid)
)
_DUE = text("""
    SELECT reservation_id FROM checkout.reservations
     WHERE due_at <= :now ORDER BY due_at LIMIT :limit
""")


def _row(r: Reservation, now: datetime) -> dict[str, Any]:
    return {
        "reservation_id": r.reservation_id,
        "drop_id": r.drop_id,
        "buyer_id": r.buyer_id,
        "hold_id": r.hold_id,
        "qty": r.qty,
        "unit_price_minor": r.unit_price_minor,
        "currency": r.currency,
        "state": r.state.value,
        "release_reason": r.release_reason.value if r.release_reason else None,
        "details": r.details,
        "attempts": [
            {
                "id": str(a.attempt_id),
                "status": a.status.value,
                "ref": a.gateway_ref,
                "at": a.started_at.isoformat() if a.started_at else None,
            }
            for a in r.attempts
        ],
        "committed": r.committed,
        "obligations": sorted(o.value for o in r.obligations),
        "details_deadline": r.details_deadline,
        "payment_window_s": int(r.payment_window.total_seconds()),
        "payment_deadline": r.payment_deadline,
        "due_at": r.next_due(now),
        "version": r.version,
    }


def _reservation(m: RowMapping) -> Reservation:
    attempts = m["attempts"] if isinstance(m["attempts"], list) else json.loads(m["attempts"])
    return Reservation(
        reservation_id=m["reservation_id"],
        drop_id=m["drop_id"],
        buyer_id=m["buyer_id"],
        hold_id=m["hold_id"],
        qty=m["qty"],
        unit_price_minor=m["unit_price_minor"],
        currency=m["currency"],
        details_deadline=m["details_deadline"],
        payment_window=timedelta(seconds=m["payment_window_s"]),
        state=State(m["state"]),
        payment_deadline=m["payment_deadline"],
        release_reason=ReleaseReason(m["release_reason"]) if m["release_reason"] else None,
        details=m["details"],
        attempts=[
            Attempt(
                UUID(a["id"]),
                AttemptStatus(a["status"]),
                a["ref"],
                datetime.fromisoformat(a["at"]) if a.get("at") else None,
            )
            for a in attempts
        ],
        committed=m["committed"],
        obligations={Obligation(o) for o in m["obligations"]},
        version=m["version"],
    )


class PostgresReservationStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def insert_new(
        self, r: Reservation, idempotency_key: str, buyer_limit: int, now: datetime
    ) -> None:
        try:
            async with self._engine.begin() as conn:
                bought = int(
                    await conn.scalar(_BOUGHT, {"drop_id": r.drop_id, "buyer_id": r.buyer_id})
                )
                if bought + r.qty > buyer_limit:
                    raise BuyerLimitExceeded(buyer_limit, bought)
                await conn.execute(_INSERT, _row(r, now) | {"idempotency_key": idempotency_key})
        except IntegrityError as e:
            detail = str(e.orig)
            # reservation_id and hold_id are both derived from (buyer, idempotency key), so any
            # of these three keys colliding means: the same request, inserted by an earlier try.
            if any(
                k in detail for k in ("reservations_pkey", "uq_reservations_request", "hold_id")
            ):
                raise DuplicateRequest from e
            if "uq_reservations_one_active" in detail:
                raise ActiveReservationExists from e
            raise

    async def get(self, reservation_id: UUID) -> Reservation | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_GET, {"id": reservation_id})).mappings().one_or_none()
        return None if row is None else _reservation(row)

    async def by_request(self, buyer_id: UUID, idempotency_key: str) -> Reservation | None:
        async with self._engine.connect() as conn:
            row = (
                (await conn.execute(_BY_REQUEST, {"b": buyer_id, "k": idempotency_key}))
                .mappings()
                .one_or_none()
            )
        return None if row is None else _reservation(row)

    async def save(self, r: Reservation, now: datetime) -> None:
        async with self._engine.begin() as conn:
            result = await conn.execute(_UPDATE, _row(r, now))
            if result.rowcount != 1:
                raise ConcurrentUpdate(r.reservation_id)
            for event in r.events:
                await enqueue(conn, event["type"], event)
        r.events.clear()
        r.version += 1

    async def due(self, now: datetime, limit: int) -> list[UUID]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(_DUE, {"now": now, "limit": limit})
            return [rid for (rid,) in rows]

    async def for_drop(self, drop_id: UUID) -> list[Reservation]:
        async with self._engine.connect() as conn:
            rows = (await conn.execute(_FOR_DROP, {"d": drop_id})).mappings().all()
        return [_reservation(m) for m in rows]
