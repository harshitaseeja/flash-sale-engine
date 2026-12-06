"""M0's deliberately naive Postgres StockLedger. **It oversells under concurrency.**

Every operation follows the pattern a typical ORM-backed service would write:

    1. SELECT the pool's counters
    2. decide in Python ("is there enough?")
    3. UPDATE the counters to the value *computed in Python*

Run one call at a time and it matches the reference model exactly (the stateful test proves it).
Run two at once at READ COMMITTED and both can read `available = 1`, both decide "yes", and both
write `available = 0`: a *lost update*. Two buyers now hold the last unit, and the counter only
dropped once. M0's load test measures how often this happens; M1 replaces this adapter.

Time: lease checks use the database's `clock_timestamp()` (ADR-0007 §8). Tests may inject a
Clock instead, so the model and the adapter see the same "now".
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, DateTime, func, insert, literal, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from flashsale.inventory.adapters.tables import holds, stock_pools
from flashsale.inventory.application.ports import PoolAlreadyExists, UnknownPool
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
from flashsale.shared.clock import Clock


class NaivePostgresLedger:
    def __init__(self, engine: AsyncEngine, clock: Clock | None = None) -> None:
        self._engine = engine
        self._clock = clock

    def _now(self) -> ColumnElement[datetime]:
        if self._clock is not None:
            return literal(self._clock.now(), DateTime(timezone=True))
        return func.clock_timestamp()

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

    async def hold(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult:
        try:
            async with self._engine.begin() as conn:
                if await conn.scalar(select(holds.c.hold_id).where(holds.c.hold_id == hold_id)):
                    return Held(hold_id)
                # 1. read
                row = (
                    await conn.execute(
                        select(stock_pools.c.available, stock_pools.c.held, self._now()).where(
                            stock_pools.c.drop_id == drop_id
                        )
                    )
                ).one_or_none()
                if row is None:
                    raise UnknownPool(drop_id)
                available, held, now = row
                if lease_until <= now:
                    raise InvalidRequest("lease must end in the future")
                # 2. decide in Python
                if available < qty:
                    return SoldOut(remaining=available)
                # 3. write back the computed value  <-- the lost update lives here
                await conn.execute(
                    update(stock_pools)
                    .where(stock_pools.c.drop_id == drop_id)
                    .values(available=available - qty, held=held + qty)
                )
                await conn.execute(
                    insert(holds).values(
                        hold_id=hold_id,
                        drop_id=drop_id,
                        qty=qty,
                        state=HoldState.ACTIVE,
                        lease_until=lease_until,
                    )
                )
                return Held(hold_id)
        except IntegrityError:
            # The same hold_id raced itself: the other request won, so this one is a repeat.
            return Held(hold_id)

    async def _load_hold(
        self, conn: AsyncConnection, hold_id: UUID
    ) -> tuple[UUID, int, HoldState, datetime, datetime] | None:
        row = (
            await conn.execute(
                select(
                    holds.c.drop_id, holds.c.qty, holds.c.state, holds.c.lease_until, self._now()
                ).where(holds.c.hold_id == hold_id)
            )
        ).one_or_none()
        if row is None:
            return None
        drop_id, qty, state, lease_until, now = row
        return drop_id, qty, HoldState(state), lease_until, now

    async def _move(
        self,
        conn: AsyncConnection,
        drop_id: UUID,
        hold_id: UUID,
        new_state: HoldState,
        **deltas: int,
    ) -> None:
        """Read the counters, add `deltas` in Python, write them back. Naive on purpose."""
        cols = [stock_pools.c[name] for name in deltas]
        current = (await conn.execute(select(*cols).where(stock_pools.c.drop_id == drop_id))).one()
        new_values = {
            name: value + deltas[name] for name, value in zip(deltas, current, strict=True)
        }
        await conn.execute(
            update(stock_pools).where(stock_pools.c.drop_id == drop_id).values(**new_values)
        )
        await conn.execute(update(holds).where(holds.c.hold_id == hold_id).values(state=new_state))

    async def release(self, hold_id: UUID) -> ReleaseResult:
        async with self._engine.begin() as conn:
            if (h := await self._load_hold(conn, hold_id)) is None:
                return ReleaseResult.UNKNOWN_HOLD
            drop_id, qty, state, _, _ = h
            if state is HoldState.RELEASED:
                return ReleaseResult.RELEASED
            if state is not HoldState.ACTIVE:
                return ReleaseResult.NOT_ACTIVE
            await self._move(conn, drop_id, hold_id, HoldState.RELEASED, held=-qty, available=qty)
            return ReleaseResult.RELEASED

    async def commit(self, hold_id: UUID) -> CommitResult:
        async with self._engine.begin() as conn:
            if (h := await self._load_hold(conn, hold_id)) is None:
                return CommitResult.UNKNOWN_HOLD
            drop_id, qty, state, lease_until, now = h
            if state is HoldState.COMMITTED:
                return CommitResult.SOLD
            if state is not HoldState.ACTIVE or now >= lease_until:
                return CommitResult.REFUSED
            await self._move(conn, drop_id, hold_id, HoldState.COMMITTED, held=-qty, sold=qty)
            return CommitResult.SOLD

    async def revert(self, hold_id: UUID) -> RevertResult:
        async with self._engine.begin() as conn:
            if (h := await self._load_hold(conn, hold_id)) is None:
                return RevertResult.UNKNOWN_HOLD
            drop_id, qty, state, _, _ = h
            if state is HoldState.REVERTED:
                return RevertResult.REVERTED
            if state is not HoldState.COMMITTED:
                return RevertResult.NOT_COMMITTED
            await self._move(conn, drop_id, hold_id, HoldState.REVERTED, sold=-qty, available=qty)
            return RevertResult.REVERTED

    async def expire_leases(self, drop_id: UUID) -> int:
        async with self._engine.begin() as conn:
            due = (
                await conn.execute(
                    select(holds.c.hold_id, holds.c.qty).where(
                        holds.c.drop_id == drop_id,
                        holds.c.state == HoldState.ACTIVE,
                        holds.c.lease_until <= self._now(),
                    )
                )
            ).all()
            for hold_id, qty in due:
                await self._move(
                    conn, drop_id, hold_id, HoldState.EXPIRED, held=-qty, available=qty
                )
            return len(due)
