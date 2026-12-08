"""Admission's HTTP adapter: the buyer-facing waiting room API (ADR-0014)."""

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from flashsale.admission.application.facade import (
    AdmissionFacade,
    InvalidToken,
    NotYourTurn,
    Paused,
    PowRequired,
    SoldOut,
    TurnExpired,
    UnknownDrop,
)
from flashsale.edge.guard import Guard, fingerprint


class JoinBody(BaseModel):
    buyer_token: Annotated[str, Field(min_length=1, max_length=2048)]
    pow_nonce: Annotated[str | None, Field(max_length=64)] = None


class AdmitBody(BaseModel):
    ticket: Annotated[str, Field(min_length=1, max_length=2048)]


def install(app: FastAPI, facade: AdmissionFacade, guard: Guard | None = None) -> None:
    router = APIRouter(prefix="/a/drops/{drop_id}", tags=["admission"])
    guard = guard or Guard(limiter=None)

    @router.get("/challenge")
    async def challenge(drop_id: UUID, response: Response) -> dict[str, object]:
        c = await facade.challenge(drop_id)
        response.headers["Cache-Control"] = f"public, max-age={min(30, c.expires_in_s)}"
        return {"seed": c.seed, "bits": c.bits, "expires_in_s": c.expires_in_s}

    @router.post("/join")
    async def join(drop_id: UUID, body: JoinBody, request: Request) -> JSONResponse:
        await guard.limit("join_ip", guard.client_ip(request))
        await guard.limit("join_buyer", fingerprint(body.buyer_token))
        r = await facade.join(drop_id, body.buyer_token, body.pow_nonce)
        if r.position is None:
            return JSONResponse(
                {"status": "prequeue", "poll_after_ms": r.poll_after_ms}, status_code=202
            )
        return JSONResponse(
            {
                "status": "queued",
                "position": r.position,
                "ticket": r.ticket,
                "poll_after_ms": r.poll_after_ms,
            }
        )

    @router.get("/serving")
    async def serving(drop_id: UUID, response: Response) -> dict[str, object]:
        c = await facade.counter(drop_id)
        # Shared by every waiter of this drop: cacheable for 1 s by a CDN (ADR-0014 section 6).
        # stale-while-revalidate: at expiry the CDN keeps serving the old copy while ONE request
        # refreshes it; without it, every concurrent miss at expiry reaches us (M8 Q5, D-046).
        response.headers["Cache-Control"] = "public, max-age=1, stale-while-revalidate=2"
        return {
            "serving": c.serving,
            "state": c.state,
            "rate_per_s": c.rate_per_s,
            "prequeue_assigned": c.prequeue_assigned,
            "updated_ms": c.updated_ms,
        }

    @router.post("/admit")
    async def admit(drop_id: UUID, body: AdmitBody) -> dict[str, object]:
        await guard.limit("admit_buyer", fingerprint(body.ticket))
        g = await facade.admit(drop_id, body.ticket)
        return {"admission_token": g.token, "expires_at": g.expires_at_s}

    async def not_your_turn(_: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, NotYourTurn)
        return JSONResponse(
            {"error": "not_your_turn", "position": exc.position, "serving": exc.serving}, 409
        )

    def simple(
        code: int, error: str, headers: dict[str, str] | None = None
    ) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
        async def handler(_: Request, __: Exception) -> JSONResponse:
            return JSONResponse({"error": error}, code, headers)

        return handler

    app.add_exception_handler(NotYourTurn, not_your_turn)
    app.add_exception_handler(SoldOut, simple(410, "sold_out"))
    app.add_exception_handler(TurnExpired, simple(409, "turn_expired"))
    app.add_exception_handler(Paused, simple(503, "paused", {"Retry-After": "5"}))
    app.add_exception_handler(InvalidToken, simple(401, "invalid_token"))
    app.add_exception_handler(PowRequired, simple(403, "proof_of_work_required"))
    app.add_exception_handler(UnknownDrop, simple(404, "unknown_drop"))
    app.include_router(router)
