"""Checkout's HTTP adapter: the buyer's checkout journey (ADR-0015).

`POST /checkout` (with the admission token) returns the reservation plus a signed checkout-session
token; every later call presents it in `X-Checkout-Session`, which proves which buyer and which
reservation (shared.signed: HMAC, expiring). No sessions stored server-side.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, FastAPI, Header, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from flashsale.checkout.application.facade import (
    ActiveReservationExists,
    BuyerLimitExceeded,
    CheckoutFacade,
    IllegalTransition,
    NotYours,
    QtyNotAllowed,
    Reservation,
    SoldOut,
    UnknownReservation,
)
from flashsale.edge.guard import Guard, fingerprint
from flashsale.shared.signed import InvalidToken, sign, verify


class StartBody(BaseModel):
    admission_token: Annotated[str, Field(min_length=1, max_length=2048)]
    qty: int = 1
    idempotency_key: Annotated[str, Field(min_length=8, max_length=100)]


class PayBody(BaseModel):
    method_token: Annotated[str, Field(min_length=1, max_length=100)]
    idempotency_key: Annotated[str, Field(min_length=8, max_length=100)]


class ReservationView(BaseModel):
    reservation_id: UUID
    drop_id: UUID
    state: str
    release_reason: str | None
    qty: int
    amount_minor: int
    currency: str
    details_deadline: datetime
    payment_deadline: datetime | None
    payment: str | None

    @classmethod
    def of(cls, r: Reservation) -> ReservationView:
        a = r.current_attempt
        return cls(
            reservation_id=r.reservation_id,
            drop_id=r.drop_id,
            state=r.state,
            release_reason=r.release_reason,
            qty=r.qty,
            amount_minor=r.amount_minor,
            currency=r.currency,
            details_deadline=r.details_deadline,
            payment_deadline=r.payment_deadline,
            payment=a.status if a else None,
        )


def install(
    app: FastAPI, facade: CheckoutFacade, secret: bytes, guard: Guard | None = None
) -> None:
    router = APIRouter(tags=["checkout"])
    guard = guard or Guard(limiter=None)

    def session_for(r: Reservation) -> str:
        exp = int(r.details_deadline.timestamp()) + int(r.payment_window.total_seconds()) + 3600
        return sign({"r": str(r.reservation_id), "b": str(r.buyer_id), "exp": exp}, secret)

    def buyer(reservation_id: UUID, token: str) -> UUID:
        claims = verify(token, secret, facade.clock.now().timestamp())
        if claims.get("r") != str(reservation_id):
            raise InvalidToken
        return UUID(claims["b"])

    Session = Annotated[str, Header(alias="X-Checkout-Session")]

    @router.post("/checkout", status_code=status.HTTP_201_CREATED)
    async def start(body: StartBody, request: Request) -> dict[str, Any]:
        await guard.limit("checkout_ip", guard.client_ip(request))
        await guard.limit("checkout_buyer", fingerprint(body.admission_token))
        r = await facade.start(body.admission_token, body.qty, body.idempotency_key)
        return {"reservation": ReservationView.of(r), "session_token": session_for(r)}

    @router.get("/reservations/{reservation_id}")
    async def get(reservation_id: UUID, session: Session) -> ReservationView:
        return ReservationView.of(await facade.get(reservation_id, buyer(reservation_id, session)))

    @router.put("/reservations/{reservation_id}/details")
    async def details(
        reservation_id: UUID, session: Session, body: dict[str, Any]
    ) -> ReservationView:
        b = buyer(reservation_id, session)
        return ReservationView.of(await facade.submit_details(reservation_id, b, body))

    @router.post("/reservations/{reservation_id}/pay")
    async def pay(reservation_id: UUID, session: Session, body: PayBody) -> ReservationView:
        b = buyer(reservation_id, session)
        r = await facade.pay(reservation_id, b, body.method_token, body.idempotency_key)
        return ReservationView.of(r)

    @router.post("/reservations/{reservation_id}/cancel")
    async def cancel(reservation_id: UUID, session: Session) -> ReservationView:
        b = buyer(reservation_id, session)
        return ReservationView.of(await facade.cancel(reservation_id, b))

    def error(code: int, name: str) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
        async def handler(_: Request, exc: Exception) -> JSONResponse:
            return JSONResponse({"error": name, "detail": str(exc)}, code)

        return handler

    for exc, code, name in [
        (SoldOut, 409, "sold_out"),
        (ActiveReservationExists, 409, "active_reservation_exists"),
        (BuyerLimitExceeded, 409, "buyer_limit_exceeded"),
        (IllegalTransition, 409, "illegal_transition"),
        (QtyNotAllowed, 422, "qty_not_allowed"),
        (UnknownReservation, 404, "unknown_reservation"),
        (NotYours, 404, "unknown_reservation"),  # don't reveal other buyers' reservations
        (InvalidToken, 401, "invalid_token"),
    ]:
        app.add_exception_handler(exc, error(code, name))
    app.include_router(router)
