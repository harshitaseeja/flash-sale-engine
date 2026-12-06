"""Drop's public API: transaction scripts (depth 3, ADR-0006).

DRAFT → SCHEDULED (emits `drop.scheduled`: Inventory creates the stock pool, Admission opens the
pre-queue). While scheduled the merchant can change the release rate or pause (emits
`drop.updated`). Quantity and limits freeze once scheduled.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

from flashsale.drop.application.config import LIMITS, DropConfig, InvalidDrop
from flashsale.shared.clock import Clock

TOPIC_DROP_SCHEDULED = "drop.scheduled"
TOPIC_DROP_UPDATED = "drop.updated"

__all__ = ["Drop", "DropConfig", "DropFacade", "DropState", "InvalidDrop", "UnknownDrop"]


class DropState(StrEnum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    ENDED = "ended"


class UnknownDrop(LookupError):
    """Doesn't exist, or belongs to another merchant (callers can't tell which, on purpose)."""


@dataclass(frozen=True)
class Drop:
    drop_id: UUID
    merchant_id: UUID
    config: DropConfig
    state: DropState
    paused: bool = False

    def event(self) -> dict[str, Any]:
        c = self.config
        return {
            "drop_id": str(self.drop_id),
            "merchant_id": str(self.merchant_id),
            "total_units": c.total_units,
            "starts_at": c.starts_at.isoformat(),
            "max_units_per_order": c.max_units_per_order,
            "max_units_per_buyer": c.buyer_limit,
            "details_minutes": c.details_minutes,
            "payment_minutes": c.payment_minutes,
            "release_rate_per_s": c.release_rate_per_s,
            "unit_price_minor": c.unit_price_minor,
            "currency": c.currency,
            "pow_bits": c.pow_bits,
            "paused": self.paused,
        }


class DropStore(Protocol):
    async def add(self, drop: Drop) -> None: ...

    async def get(self, merchant_id: UUID | None, drop_id: UUID) -> Drop | None:
        """`merchant_id=None` reads any drop (internal callers such as Checkout)."""
        ...

    async def save(self, drop: Drop, topic: str) -> None:
        """Persist the new state AND enqueue `topic` with `drop.event()`, in one transaction."""
        ...


@dataclass(frozen=True)
class DropFacade:
    store: DropStore
    clock: Clock

    async def create(self, merchant_id: UUID, config: DropConfig) -> Drop:
        config.validate(self.clock.now())
        drop = Drop(uuid4(), merchant_id, config, DropState.DRAFT)
        await self.store.add(drop)
        return drop

    async def get(self, merchant_id: UUID | None, drop_id: UUID) -> Drop:
        if (drop := await self.store.get(merchant_id, drop_id)) is None:
            raise UnknownDrop(drop_id)
        return drop

    async def schedule(self, merchant_id: UUID, drop_id: UUID) -> Drop:
        drop = await self.get(merchant_id, drop_id)
        if drop.state is DropState.SCHEDULED:
            return drop  # idempotent
        if drop.state is not DropState.DRAFT:
            raise InvalidDrop(f"cannot schedule a drop that is {drop.state}")
        drop.config.validate(self.clock.now())  # starts_at may have passed since creation
        scheduled = replace(drop, state=DropState.SCHEDULED)
        await self.store.save(scheduled, TOPIC_DROP_SCHEDULED)
        return scheduled

    async def update_release(
        self, merchant_id: UUID, drop_id: UUID, rate_per_s: int | None, paused: bool | None
    ) -> Drop:
        drop = await self.get(merchant_id, drop_id)
        if drop.state is not DropState.SCHEDULED:
            raise InvalidDrop("only a scheduled drop's release can be changed")
        config = drop.config
        if rate_per_s is not None:
            lo, hi = LIMITS["release_rate_per_s"]
            if not lo <= rate_per_s <= hi:
                raise InvalidDrop(f"release_rate_per_s must be within {lo}..{hi}")
            config = replace(config, release_rate_per_s=rate_per_s)
        updated = replace(drop, config=config, paused=drop.paused if paused is None else paused)
        await self.store.save(updated, TOPIC_DROP_UPDATED)
        return updated


def parse_starts_at(value: str) -> datetime:
    return datetime.fromisoformat(value)
