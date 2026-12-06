"""Read-decide-write StockLedger: one piece of code, four ways of controlling concurrency.

Every operation follows the pattern a typical ORM-backed service would write:

    1. SELECT the rows it needs (the pool's counters, the hold's state)
    2. decide in Python ("is there enough?", "is the hold still active?")
    3. UPDATE the rows to the values *computed in Python*

What makes it right or wrong is only the concurrency `Control`:

- `NONE` (M0's naive adapter): **oversells.** At READ COMMITTED two transactions can both read
  `available = 1`, both decide "yes", and both write `available = 0`: a *lost update*.
- `ROW_LOCKS`: step 1 is `SELECT … FOR UPDATE`, so a second writer waits until we commit and
  then reads the new value. Pessimistic: correct, but the lock is held across every round trip.
- `REPEATABLE_READ` / `SERIALIZABLE`: the same code as NONE, but Postgres aborts the second
  writer of a row ("could not serialize access", SQLSTATE 40001) and we retry from scratch.
  Optimistic: correct, but under contention most of the work is thrown away.

Lock order is always hold row, then pool row, so ROW_LOCKS can't deadlock with itself.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import Select, insert, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from flashsale.inventory.adapters.postgres_common import PostgresLedgerBase
from flashsale.inventory.adapters.tables import holds, stock_pools
from flashsale.inventory.application.ports import LedgerBusy, UnknownPool
from flashsale.inventory.domain.stock_pool import (
    CommitResult,
    Held,
    HoldResult,
    HoldState,
    InvalidRequest,
    ReleaseResult,
    RevertResult,
    SoldOut,
)
from flashsale.shared.clock import Clock

RETRYABLE_SQLSTATES = {"40001", "40P01"}  # serialization failure, deadlock detected


class Control(StrEnum):
    NONE = "none"
    ROW_LOCKS = "row_locks"
    REPEATABLE_READ = "repeatable_read"
    SERIALIZABLE = "serializable"


@dataclass
class RetryStats:
    attempts: int = 0
    retries: int = 0
    gave_up: int = 0


def _sqlstate(e: DBAPIError) -> str | None:
    orig = e.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


class ReadDecideWriteLedger(PostgresLedgerBase):
    def __init__(
        self,
        engine: AsyncEngine,
        control: Control,
        clock: Clock | None = None,
        max_attempts: int = 10,
    ) -> None:
        if control is Control.REPEATABLE_READ:
            engine = engine.execution_options(isolation_level="REPEATABLE READ")
        elif control is Control.SERIALIZABLE:
            engine = engine.execution_options(isolation_level="SERIALIZABLE")
        super().__init__(engine, clock)
        self.control = control
        self.max_attempts = max_attempts
        self.stats = RetryStats()

    def _read(self, stmt: Select[Any]) -> Select[Any]:
        return stmt.with_for_update() if self.control is Control.ROW_LOCKS else stmt

    async def _retrying[R](self, attempt: Callable[[], Awaitable[R]]) -> R:
        for n in range(1, self.max_attempts + 1):
            self.stats.attempts += 1
            try:
                return await attempt()
            except DBAPIError as e:
                if _sqlstate(e) not in RETRYABLE_SQLSTATES:
                    raise
                if n == self.max_attempts:
                    self.stats.gave_up += 1
                    raise LedgerBusy("too much contention; try again") from e
                self.stats.retries += 1
                # Jittered exponential backoff, so losers don't all collide again at once.
                await asyncio.sleep(random.uniform(0, 0.001 * 2**n))
        raise AssertionError("unreachable")

    # --- hold ------------------------------------------------------------------------------

    async def hold(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult:
        try:
            return await self._retrying(lambda: self._hold_once(drop_id, hold_id, qty, lease_until))
        except IntegrityError:
            # The same hold_id raced itself: the other request won, so this one is a repeat.
            return Held(hold_id)

    async def _hold_once(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult:
        async with self._engine.begin() as conn:
            if await conn.scalar(select(holds.c.hold_id).where(holds.c.hold_id == hold_id)):
                return Held(hold_id)
            # 1. read (and, with ROW_LOCKS, lock)
            row = (
                await conn.execute(
                    self._read(
                        select(stock_pools.c.available, stock_pools.c.held, self._now()).where(
                            stock_pools.c.drop_id == drop_id
                        )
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
            # 3. write back the computed value  <-- with Control.NONE, the lost update lives here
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

    # --- hold lifecycle --------------------------------------------------------------------

    async def _load_hold(
        self, conn: AsyncConnection, hold_id: UUID
    ) -> tuple[UUID, int, HoldState, datetime, datetime] | None:
        row = (
            await conn.execute(
                self._read(
                    select(
                        holds.c.drop_id,
                        holds.c.qty,
                        holds.c.state,
                        holds.c.lease_until,
                        self._now(),
                    ).where(holds.c.hold_id == hold_id)
                )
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
        """Read the counters, add `deltas` in Python, write them back."""
        cols = [stock_pools.c[name] for name in deltas]
        current = (
            await conn.execute(self._read(select(*cols).where(stock_pools.c.drop_id == drop_id)))
        ).one()
        new_values = {
            name: value + deltas[name] for name, value in zip(deltas, current, strict=True)
        }
        await conn.execute(
            update(stock_pools).where(stock_pools.c.drop_id == drop_id).values(**new_values)
        )
        await conn.execute(update(holds).where(holds.c.hold_id == hold_id).values(state=new_state))

    async def release(self, hold_id: UUID) -> ReleaseResult:
        return await self._retrying(lambda: self._release_once(hold_id))

    async def _release_once(self, hold_id: UUID) -> ReleaseResult:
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
        return await self._retrying(lambda: self._commit_once(hold_id))

    async def _commit_once(self, hold_id: UUID) -> CommitResult:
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
        return await self._retrying(lambda: self._revert_once(hold_id))

    async def _revert_once(self, hold_id: UUID) -> RevertResult:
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
        return await self._retrying(lambda: self._expire_once(drop_id))

    async def _expire_once(self, drop_id: UUID) -> int:
        async with self._engine.begin() as conn:
            due = (
                await conn.execute(
                    self._read(
                        select(holds.c.hold_id, holds.c.qty).where(
                            holds.c.drop_id == drop_id,
                            holds.c.state == HoldState.ACTIVE,
                            holds.c.lease_until <= self._now(),
                        )
                    )
                )
            ).all()
            for hold_id, qty in due:
                await self._move(
                    conn, drop_id, hold_id, HoldState.EXPIRED, held=-qty, available=qty
                )
            return len(due)


def NaivePostgresLedger(engine: AsyncEngine, clock: Clock | None = None) -> ReadDecideWriteLedger:
    """M0's adapter: read-decide-write with no concurrency control. Oversells."""
    return ReadDecideWriteLedger(engine, Control.NONE, clock)
