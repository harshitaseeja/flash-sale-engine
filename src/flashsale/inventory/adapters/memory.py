"""In-memory StockLedger: the reference model wrapped as an adapter (ADR-0007 §10).

Useful for fast application-level tests and as the "always correct" side of model-based tests.
Not safe across processes; it exists to be obviously right, not fast or shared.
"""

from datetime import datetime
from uuid import UUID

from flashsale.inventory.application.ports import PoolAlreadyExists, UnknownPool
from flashsale.inventory.domain.stock_pool import (
    CommitResult,
    HoldResult,
    HoldState,
    PoolAudit,
    PoolSnapshot,
    ReleaseResult,
    RevertResult,
    StockPool,
)
from flashsale.shared.clock import Clock


class InMemoryLedger:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._pools: dict[UUID, StockPool] = {}
        self._pool_of_hold: dict[UUID, UUID] = {}

    def _pool(self, drop_id: UUID) -> StockPool:
        if (p := self._pools.get(drop_id)) is None:
            raise UnknownPool(drop_id)
        return p

    def _pool_for_hold(self, hold_id: UUID) -> StockPool | None:
        drop_id = self._pool_of_hold.get(hold_id)
        return None if drop_id is None else self._pools[drop_id]

    async def create_pool(self, drop_id: UUID, total: int) -> None:
        if drop_id in self._pools:
            raise PoolAlreadyExists(drop_id)
        self._pools[drop_id] = StockPool(drop_id, total)

    async def snapshot(self, drop_id: UUID) -> PoolSnapshot | None:
        p = self._pools.get(drop_id)
        return None if p is None else p.snapshot()

    async def audit(self, drop_id: UUID) -> PoolAudit | None:
        p = self._pools.get(drop_id)
        return None if p is None else p.audit()

    async def hold(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult:
        if (existing := self._pool_for_hold(hold_id)) is not None:
            return existing.hold(hold_id, qty, lease_until, self._clock.now())
        result = self._pool(drop_id).hold(hold_id, qty, lease_until, self._clock.now())
        if hold_id in self._pools[drop_id].holds:
            self._pool_of_hold[hold_id] = drop_id
        return result

    async def release(self, hold_id: UUID) -> ReleaseResult:
        p = self._pool_for_hold(hold_id)
        return ReleaseResult.UNKNOWN_HOLD if p is None else p.release(hold_id)

    async def commit(self, hold_id: UUID) -> CommitResult:
        p = self._pool_for_hold(hold_id)
        return CommitResult.UNKNOWN_HOLD if p is None else p.commit(hold_id, self._clock.now())

    async def revert(self, hold_id: UUID) -> RevertResult:
        p = self._pool_for_hold(hold_id)
        return RevertResult.UNKNOWN_HOLD if p is None else p.revert(hold_id)

    async def expire_leases(self, drop_id: UUID) -> int:
        return self._pool(drop_id).expire(self._clock.now())

    async def hold_states(self, drop_id: UUID) -> dict[UUID, HoldState]:
        pool = self._pools.get(drop_id)
        return {} if pool is None else {h: hold.state for h, hold in pool.holds.items()}

    async def drops_with_expired_leases(self, limit: int) -> list[UUID]:
        now = self._clock.now()
        due = [
            drop_id
            for drop_id, pool in self._pools.items()
            if any(
                h.state is HoldState.ACTIVE and now >= h.lease_until for h in pool.holds.values()
            )
        ]
        return due[:limit]
