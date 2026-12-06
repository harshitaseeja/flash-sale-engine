"""Inventory's public API: the only module other contexts may import (ADR-0005, ADR-0006 rule 2).

Plain data in and out, every state change idempotent, so swapping this in-process facade for a
network client later is a deployment change, not a redesign.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from flashsale.inventory.application.ports import StockLedger, UnknownPool
from flashsale.inventory.domain.stock_pool import (
    CommitResult,
    Held,
    HoldResult,
    HoldState,
    InvalidRequest,
    PoolAudit,
    PoolSnapshot,
    ReleaseResult,
    RevertResult,
    SoldOut,
)

__all__ = [
    "CommitResult",
    "Held",
    "HoldResult",
    "HoldState",
    "InvalidRequest",
    "InventoryFacade",
    "PoolAudit",
    "PoolSnapshot",
    "ReleaseResult",
    "RevertResult",
    "SoldOut",
    "UnknownPool",
]


@dataclass(frozen=True)
class InventoryFacade:
    ledger: StockLedger

    async def create_pool(self, drop_id: UUID, total: int) -> None:
        if total < 0:
            raise InvalidRequest("total must be >= 0")
        await self.ledger.create_pool(drop_id, total)

    async def snapshot(self, drop_id: UUID) -> PoolSnapshot:
        if (snap := await self.ledger.snapshot(drop_id)) is None:
            raise UnknownPool(drop_id)
        return snap

    async def audit(self, drop_id: UUID) -> PoolAudit:
        if (audit := await self.ledger.audit(drop_id)) is None:
            raise UnknownPool(drop_id)
        return audit

    async def hold(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult:
        if qty <= 0:
            raise InvalidRequest("qty must be positive")
        return await self.ledger.hold(drop_id, hold_id, qty, lease_until)

    async def release(self, hold_id: UUID) -> ReleaseResult:
        return await self.ledger.release(hold_id)

    async def commit(self, hold_id: UUID) -> CommitResult:
        return await self.ledger.commit(hold_id)

    async def revert(self, hold_id: UUID) -> RevertResult:
        return await self.ledger.revert(hold_id)

    async def expire_leases(self, drop_id: UUID) -> int:
        return await self.ledger.expire_leases(drop_id)

    async def hold_states(self, drop_id: UUID) -> dict[UUID, HoldState]:
        return await self.ledger.hold_states(drop_id)

    async def drops_with_expired_leases(self, limit: int = 100) -> list[UUID]:
        return await self.ledger.drops_with_expired_leases(limit)
