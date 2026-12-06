"""Inventory's driven port. Command-shaped (ADR-0006 depth 2): each call is one atomic decision
that the *adapter* must make in its store. The StockPool reference model defines what "correct" is.

Every state-changing call is idempotent by hold_id (ADR-0010), and the adapter decides lease
expiry with its own store's clock (ADR-0007 §8).
"""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from flashsale.inventory.domain.stock_pool import (
    CommitResult,
    HoldResult,
    HoldState,
    PoolAudit,
    PoolSnapshot,
    ReleaseResult,
    RevertResult,
)


class PoolAlreadyExists(Exception):
    pass


class UnknownPool(Exception):
    pass


class LedgerBusy(Exception):
    """The store gave up under contention (e.g. too many serialization retries). Retryable."""


class StockLedger(Protocol):
    async def create_pool(self, drop_id: UUID, total: int) -> None: ...

    async def snapshot(self, drop_id: UUID) -> PoolSnapshot | None: ...

    async def audit(self, drop_id: UUID) -> PoolAudit | None: ...

    async def hold(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult: ...

    async def release(self, hold_id: UUID) -> ReleaseResult: ...

    async def commit(self, hold_id: UUID) -> CommitResult: ...

    async def revert(self, hold_id: UUID) -> RevertResult: ...

    async def expire_leases(self, drop_id: UUID) -> int: ...

    async def hold_states(self, drop_id: UUID) -> dict[UUID, HoldState]:
        """Every hold of one drop and its state, for reconciliation (ADR-0010 section 4)."""
        ...

    async def drops_with_expired_leases(self, limit: int) -> list[UUID]:
        """Drops that have at least one ACTIVE hold whose lease has ended (store's clock)."""
        ...
