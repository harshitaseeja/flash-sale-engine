"""Inventory's HTTP adapter. M0 exposes Inventory directly so we can load-test it; from M4 these
calls come from Checkout, and buyers never reach Inventory over HTTP.
"""

from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from flashsale.inventory.application.facade import (
    InvalidRequest,
    InventoryFacade,
    PoolAudit,
    PoolSnapshot,
    UnknownPool,
)
from flashsale.inventory.application.ports import LedgerBusy, PoolAlreadyExists
from flashsale.inventory.domain.stock_pool import Held
from flashsale.shared.clock import Clock


class CreatePool(BaseModel):
    total: Annotated[int, Field(ge=0)]


class PlaceHold(BaseModel):
    hold_id: UUID
    qty: Annotated[int, Field(gt=0)] = 1
    lease_seconds: Annotated[int, Field(gt=0, le=3600)] = 600


class HoldPlaced(BaseModel):
    result: Literal["held"] = "held"
    hold_id: UUID


class SoldOutBody(BaseModel):
    result: Literal["sold_out"] = "sold_out"
    remaining: int


class AuditBody(BaseModel):
    counters: PoolSnapshot
    held_by_records: int
    sold_by_records: int
    oversold_by: int
    problems: list[str]

    @classmethod
    def of(cls, a: PoolAudit) -> AuditBody:
        return cls(
            counters=a.counters,
            held_by_records=a.held_by_records,
            sold_by_records=a.sold_by_records,
            oversold_by=a.oversold_by,
            problems=a.problems,
        )


def install(app: FastAPI, facade: InventoryFacade, clock: Clock) -> None:
    router = APIRouter(tags=["inventory"])

    @router.post("/drops/{drop_id}/stock", status_code=status.HTTP_201_CREATED)
    async def create_pool(drop_id: UUID, body: CreatePool) -> PoolSnapshot:
        await facade.create_pool(drop_id, body.total)
        return await facade.snapshot(drop_id)

    @router.get("/drops/{drop_id}/stock")
    async def get_pool(drop_id: UUID) -> PoolSnapshot:
        return await facade.snapshot(drop_id)

    @router.get("/drops/{drop_id}/stock/audit")
    async def audit_pool(drop_id: UUID) -> AuditBody:
        return AuditBody.of(await facade.audit(drop_id))

    @router.post(
        "/drops/{drop_id}/holds",
        status_code=status.HTTP_201_CREATED,
        response_model=HoldPlaced,
        responses={409: {"model": SoldOutBody}},
    )
    async def place_hold(drop_id: UUID, body: PlaceHold) -> HoldPlaced | JSONResponse:
        lease_until = clock.now() + timedelta(seconds=body.lease_seconds)
        result = await facade.hold(drop_id, body.hold_id, body.qty, lease_until)
        if isinstance(result, Held):
            return HoldPlaced(hold_id=result.hold_id)
        return JSONResponse(
            SoldOutBody(remaining=result.remaining).model_dump(), status.HTTP_409_CONFLICT
        )

    @router.post("/holds/{hold_id}/release")
    async def release(hold_id: UUID) -> dict[str, str]:
        return {"result": await facade.release(hold_id)}

    @router.post("/holds/{hold_id}/commit")
    async def commit(hold_id: UUID) -> dict[str, str]:
        return {"result": await facade.commit(hold_id)}

    @router.post("/holds/{hold_id}/revert")
    async def revert(hold_id: UUID) -> dict[str, str]:
        return {"result": await facade.revert(hold_id)}

    @router.post("/drops/{drop_id}/expire")
    async def expire(drop_id: UUID) -> dict[str, int]:
        return {"expired": await facade.expire_leases(drop_id)}

    async def unknown_pool(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": "unknown_pool", "drop_id": str(exc)}, 404)

    async def pool_exists(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": "pool_exists", "drop_id": str(exc)}, 409)

    async def invalid(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": "invalid_request", "detail": str(exc)}, 422)

    async def busy(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": "busy", "detail": str(exc)}, 503, {"Retry-After": "1"})

    app.add_exception_handler(LedgerBusy, busy)
    app.add_exception_handler(UnknownPool, unknown_pool)
    app.add_exception_handler(PoolAlreadyExists, pool_exists)
    app.add_exception_handler(InvalidRequest, invalid)
    app.include_router(router)
