"""Plumbing shared by every Postgres StockLedger: pool creation, snapshots, the audit, and "now".

Time: lease checks use the database's `clock_timestamp()` (never `now()`, which is frozen at
transaction start; ADR-0007 §8). Tests may inject a Clock instead, so the reference model and
the adapter see the same "now".
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, DateTime, func, insert, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from flashsale.inventory.adapters.tables import holds, stock_pools
from flashsale.inventory.application.ports import PoolAlreadyExists
from flashsale.inventory.domain.stock_pool import HoldState, PoolAudit, PoolSnapshot
from flashsale.shared.clock import Clock


class PostgresLedgerBase:
    def __init__(self, engine: AsyncEngine, clock: Clock | None = None) -> None:
        self._engine = engine
        self._clock = clock

    def _now(self) -> ColumnElement[datetime]:
        if self._clock is not None:
            return literal(self._clock.now(), DateTime(timezone=True))
        return func.clock_timestamp()

    def _now_param(self) -> datetime | None:
        """For raw SQL: `COALESCE(CAST(:now AS timestamptz), clock_timestamp())`."""
        return None if self._clock is None else self._clock.now()

    async def create_pool(self, drop_id: UUID, total: int) -> None:
        try:
            async with self._engine.begin() as conn:
                await conn.execute(
                    insert(stock_pools).values(
                        drop_id=drop_id, total=total, available=total, held=0, sold=0
                    )
                )
        except IntegrityError as e:
            raise PoolAlreadyExists(drop_id) from e

    async def snapshot(self, drop_id: UUID) -> PoolSnapshot | None:
        async with self._engine.connect() as conn:
            return await self._snapshot(conn, drop_id)

    async def _snapshot(self, conn: AsyncConnection, drop_id: UUID) -> PoolSnapshot | None:
        row = (
            await conn.execute(
                select(
                    stock_pools.c.total,
                    stock_pools.c.available,
                    stock_pools.c.held,
                    stock_pools.c.sold,
                ).where(stock_pools.c.drop_id == drop_id)
            )
        ).one_or_none()
        return None if row is None else PoolSnapshot(*row)

    async def hold_states(self, drop_id: UUID) -> dict[UUID, HoldState]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(holds.c.hold_id, holds.c.state).where(holds.c.drop_id == drop_id)
            )
            return {hold_id: HoldState(state) for hold_id, state in rows}

    async def drops_with_expired_leases(self, limit: int) -> list[UUID]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(holds.c.drop_id)
                .where(holds.c.state == HoldState.ACTIVE, holds.c.lease_until <= self._now())
                .group_by(holds.c.drop_id)
                .limit(limit)
            )
            return [drop_id for (drop_id,) in rows]

    async def audit(self, drop_id: UUID) -> PoolAudit | None:
        async with self._engine.connect() as conn:
            if (snap := await self._snapshot(conn, drop_id)) is None:
                return None
            rows = await conn.execute(
                select(holds.c.state, func.sum(holds.c.qty))
                .where(holds.c.drop_id == drop_id)
                .group_by(holds.c.state)
            )
            by_state = {state: int(qty) for state, qty in rows}
        return PoolAudit(
            snap, by_state.get(HoldState.ACTIVE, 0), by_state.get(HoldState.COMMITTED, 0)
        )
