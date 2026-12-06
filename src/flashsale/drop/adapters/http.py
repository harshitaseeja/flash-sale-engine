"""Drop's HTTP adapter: merchant endpoints, authenticated by `X-Merchant-Key`."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from flashsale.drop.application.facade import Drop, DropConfig, DropFacade, InvalidDrop, UnknownDrop


class CreateDrop(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    total_units: int
    starts_at: datetime
    unit_price_minor: int
    currency: str = "INR"
    max_units_per_order: int = 1
    max_units_per_buyer: int | None = None
    details_minutes: int = 5
    payment_minutes: int = 5
    release_rate_per_s: int = 100
    pow_bits: int = 18


class UpdateRelease(BaseModel):
    release_rate_per_s: int | None = None
    paused: bool | None = None


class DropView(BaseModel):
    drop_id: UUID
    state: str
    paused: bool
    name: str
    total_units: int
    starts_at: datetime
    unit_price_minor: int
    currency: str
    max_units_per_order: int
    max_units_per_buyer: int
    details_minutes: int
    payment_minutes: int
    release_rate_per_s: int
    pow_bits: int

    @classmethod
    def of(cls, d: Drop) -> DropView:
        c = d.config
        return cls(
            drop_id=d.drop_id,
            state=d.state,
            paused=d.paused,
            name=c.name,
            total_units=c.total_units,
            starts_at=c.starts_at,
            unit_price_minor=c.unit_price_minor,
            currency=c.currency,
            max_units_per_order=c.max_units_per_order,
            max_units_per_buyer=c.buyer_limit,
            details_minutes=c.details_minutes,
            payment_minutes=c.payment_minutes,
            release_rate_per_s=c.release_rate_per_s,
            pow_bits=c.pow_bits,
        )


def install(app: FastAPI, facade: DropFacade, merchant: Callable[..., Awaitable[UUID]]) -> None:
    router = APIRouter(prefix="/merchant/drops", tags=["drops"])
    Merchant = Annotated[UUID, Depends(merchant)]

    @router.post("", status_code=status.HTTP_201_CREATED)
    async def create(merchant_id: Merchant, body: CreateDrop) -> DropView:
        return DropView.of(await facade.create(merchant_id, DropConfig(**body.model_dump())))

    @router.get("/{drop_id}")
    async def get(merchant_id: Merchant, drop_id: UUID) -> DropView:
        return DropView.of(await facade.get(merchant_id, drop_id))

    @router.post("/{drop_id}/schedule")
    async def schedule(merchant_id: Merchant, drop_id: UUID) -> DropView:
        return DropView.of(await facade.schedule(merchant_id, drop_id))

    @router.patch("/{drop_id}/release")
    async def update_release(merchant_id: Merchant, drop_id: UUID, body: UpdateRelease) -> DropView:
        return DropView.of(
            await facade.update_release(merchant_id, drop_id, body.release_rate_per_s, body.paused)
        )

    async def unknown(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": "unknown_drop"}, 404)

    async def invalid(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": "invalid_drop", "detail": str(exc)}, 422)

    app.add_exception_handler(UnknownDrop, unknown)
    app.add_exception_handler(InvalidDrop, invalid)
    app.include_router(router)
