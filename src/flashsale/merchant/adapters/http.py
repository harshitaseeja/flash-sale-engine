"""Merchant HTTP adapter: dev-time registration, and the API-key dependency other routers use."""

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field

from flashsale.merchant.application.facade import MerchantFacade
from flashsale.merchant.application.webhooks import UnknownEvent, WebhookFacade


class Register(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]


class Registered(BaseModel):
    merchant_id: UUID
    api_key: str
    buyer_token_secret: str
    note: str = "Store these now: the API key is not stored and cannot be shown again."


def merchant_auth(facade: MerchantFacade) -> Callable[[str], Awaitable[UUID]]:
    """A FastAPI dependency: `X-Merchant-Key` header → merchant_id, or 401."""

    async def dependency(x_merchant_key: Annotated[str, Header()]) -> UUID:
        merchant_id = await facade.authenticate(x_merchant_key)
        if merchant_id is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown merchant key")
        return merchant_id

    return dependency


def install(app: FastAPI, facade: MerchantFacade) -> None:
    router = APIRouter(tags=["merchant"])

    @router.post("/merchants", status_code=status.HTTP_201_CREATED)
    async def register(body: Register) -> Registered:
        # Dev bootstrap. In production, onboarding is an authenticated flow (ADR-0008).
        m = await facade.register(body.name)
        return Registered(
            merchant_id=m.merchant_id, api_key=m.api_key, buyer_token_secret=m.buyer_token_secret
        )

    app.include_router(router)


class AddEndpoint(BaseModel):
    url: Annotated[str, Field(min_length=8, max_length=2000)]


def install_webhooks(
    app: FastAPI, webhooks: WebhookFacade, merchant: Callable[..., Awaitable[UUID]]
) -> None:
    router = APIRouter(prefix="/merchant", tags=["webhooks"])
    Merchant = Annotated[UUID, Depends(merchant)]

    @router.post("/webhooks", status_code=status.HTTP_201_CREATED)
    async def add(merchant_id: Merchant, body: AddEndpoint) -> dict[str, object]:
        try:
            endpoint_id, secret = await webhooks.add_endpoint(merchant_id, body.url)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        return {
            "endpoint_id": endpoint_id,
            "secret": secret,
            "note": "Verify Flashsale-Signature with this secret; it is shown once.",
        }

    @router.get("/webhooks")
    async def list_endpoints(merchant_id: Merchant) -> list[dict[str, object]]:
        return [
            {
                "endpoint_id": e.endpoint_id,
                "url": e.url,
                "disabled": e.disabled,
                "consecutive_failures": e.consecutive_failures,
            }
            for e in await webhooks.endpoints(merchant_id)
        ]

    @router.post("/webhook-events/{event_id}/replay")
    async def replay(merchant_id: Merchant, event_id: UUID) -> dict[str, int]:
        try:
            return {"deliveries": await webhooks.replay(merchant_id, event_id)}
        except UnknownEvent as e:
            raise HTTPException(404, "unknown event") from e

    app.include_router(router)
