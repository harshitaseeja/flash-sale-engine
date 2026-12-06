"""A mock payment gateway (process role `mock-gateway`), emulating ADR-0009's verified behaviours.

The buyer's "payment method token" picks the behaviour, so tests and load runs can exercise every
branch without real money or card data (we never see card numbers anyway, ADR-0008):

  tok_card          card hold (Stripe-like): authorize = hold; void = hold released
  tok_upi           debit then auto-refund (Razorpay-like): authorize = money already debited;
                    void = "don't capture", auto-refunded later (fee-free)
  tok_bank          no separate capture: authorize returns CAPTURED; only refund undoes it
  tok_decline       declined
  tok_slow          answers authorize after FLASHSALE_MOCK_SLOW_MS (default 3 s): the client
                    times out (UNKNOWN), but the payment did succeed; status reveals it
  tok_capture_fail  authorized, but every capture fails definitely

State is in memory: one process, local development only. Idempotent by attempt id / payment ref.
"""

import asyncio
import os
import random
import uuid
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel


@dataclass
class Payment:
    ref: str
    attempt_id: str
    token: str
    amount_minor: int
    status: str  # authorized | captured | declined | voided | refunded | auto_refund_scheduled


class AuthorizeBody(BaseModel):
    attempt_id: str
    amount_minor: int
    currency: str
    method_token: str


def create_app() -> FastAPI:
    app = FastAPI(title="mock payment gateway")
    by_attempt: dict[str, Payment] = {}
    by_ref: dict[str, Payment] = {}
    latency_ms = int(os.environ.get("FLASHSALE_MOCK_LATENCY_MS", "0"))
    jitter_ms = int(os.environ.get("FLASHSALE_MOCK_JITTER_MS", "0"))
    slow_ms = int(os.environ.get("FLASHSALE_MOCK_SLOW_MS", "3000"))

    async def network() -> None:
        if latency_ms or jitter_ms:
            await asyncio.sleep((latency_ms + random.uniform(0, jitter_ms)) / 1000)

    def view(p: Payment) -> dict[str, str]:
        return {"ref": p.ref, "status": p.status}

    @app.post("/v1/authorize")
    async def authorize(body: AuthorizeBody) -> dict[str, str]:
        await network()
        if (p := by_attempt.get(body.attempt_id)) is not None:
            return view(p)  # idempotent: the same attempt never charges twice
        status = {"tok_decline": "declined", "tok_bank": "captured"}.get(
            body.method_token, "authorized"
        )
        p = Payment(
            f"pay_{uuid.uuid4().hex[:16]}",
            body.attempt_id,
            body.method_token,
            body.amount_minor,
            status,
        )
        by_attempt[p.attempt_id] = by_ref[p.ref] = p  # recorded BEFORE any slow answer
        if body.method_token == "tok_slow":
            await asyncio.sleep(slow_ms / 1000)
        return view(p)

    @app.get("/v1/attempts/{attempt_id}")
    async def status(attempt_id: str) -> dict[str, str]:
        await network()
        if (p := by_attempt.get(attempt_id)) is None:
            raise HTTPException(404, "no such attempt")  # definite: it never reached us
        return view(p)

    def payment(ref: str) -> Payment:
        if (p := by_ref.get(ref)) is None:
            raise HTTPException(404, "no such payment")
        return p

    @app.post("/v1/payments/{ref}/capture")
    async def capture(ref: str) -> dict[str, str]:
        await network()
        p = payment(ref)
        if p.status == "authorized":
            p.status = "failed_capture" if p.token == "tok_capture_fail" else "captured"
        return view(p)

    @app.post("/v1/payments/{ref}/void")
    async def void(ref: str) -> dict[str, str]:
        await network()
        p = payment(ref)
        if p.status == "authorized":
            p.status = "auto_refund_scheduled" if p.token == "tok_upi" else "voided"
        return view(p)

    @app.post("/v1/payments/{ref}/refund")
    async def refund(ref: str) -> dict[str, str]:
        await network()
        p = payment(ref)
        if p.status in ("captured", "authorized"):
            p.status = "refunded"
        return view(p)

    @app.get("/v1/payments")
    async def all_payments() -> list[dict[str, object]]:
        """For experiments and reconciliation: every payment and where it ended up."""
        return [
            {
                "ref": p.ref,
                "attempt_id": p.attempt_id,
                "token": p.token,
                "amount_minor": p.amount_minor,
                "status": p.status,
            }
            for p in by_ref.values()
        ]

    return app
