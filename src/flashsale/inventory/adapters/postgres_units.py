"""Row-per-unit StockLedger with SKIP LOCKED (M2 candidate C, Shopify's design).

There is no counter row at all. Every unit is its own row; a hold claims `qty` free rows:

    SELECT unit_no ... WHERE state = 'available' LIMIT :qty FOR UPDATE SKIP LOCKED

`SKIP LOCKED` means "rows someone else is in the middle of claiming don't exist for me", so buyers
never queue behind each other: each grabs different units. Counts (available / held / sold) are
derived by counting rows, so they can't drift from the records.

The catch (Shopify accepted it; we don't): if the only free units are locked by in-flight
claims, SKIP LOCKED sees nothing and a naive version answers "sold out", even if one of those
claims is about to roll back. That answer isn't linearizable. So after a short claim we check a
plain snapshot count: if it says there really aren't enough, "sold out" is a true statement at
that moment; if there are, we try again, and after a few tries report "busy" (retryable) rather
than lie.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import TextClause, bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.types import DateTime, Integer, Uuid

from flashsale.inventory.adapters.postgres_guarded import NOW, GuardedPostgresLedger
from flashsale.inventory.application.ports import LedgerBusy, PoolAlreadyExists, UnknownPool
from flashsale.inventory.domain.stock_pool import (
    Held,
    HoldResult,
    InvalidRequest,
    PoolAudit,
    PoolSnapshot,
    SoldOut,
)
from flashsale.shared.clock import Clock

CLAIM_ATTEMPTS = 5

CLAIM = text("""
    WITH picked AS (
        SELECT unit_no FROM inventory.stock_units
         WHERE drop_id = :drop_id AND state = 'available'
         LIMIT :qty
           FOR UPDATE SKIP LOCKED
    )
    UPDATE inventory.stock_units u
       SET state = 'held', hold_id = :hold_id
      FROM picked
     WHERE u.drop_id = :drop_id AND u.unit_no = picked.unit_no
    RETURNING u.unit_no
""").bindparams(
    bindparam("drop_id", type_=Uuid),
    bindparam("hold_id", type_=Uuid),
    bindparam("qty", type_=Integer),
)

INSERT_HOLD = text("""
    INSERT INTO inventory.holds (hold_id, drop_id, qty, state, lease_until)
    VALUES (:hold_id, :drop_id, :qty, 'active', :lease_until)
""").bindparams(
    bindparam("hold_id", type_=Uuid),
    bindparam("drop_id", type_=Uuid),
    bindparam("qty", type_=Integer),
    bindparam("lease_until", type_=DateTime(timezone=True)),
)

FREE_UNITS = text(
    "SELECT COUNT(*) FROM inventory.stock_units WHERE drop_id = :d AND state = 'available'"
).bindparams(bindparam("d", type_=Uuid))

PRECHECK = text(f"""
    SELECT {NOW} AS now,
           EXISTS (SELECT 1 FROM inventory.holds WHERE hold_id = :hold_id) AS seen,
           EXISTS (SELECT 1 FROM inventory.stock_pools WHERE drop_id = :drop_id) AS pool_exists
""").bindparams(
    bindparam("hold_id", type_=Uuid),
    bindparam("drop_id", type_=Uuid),
    bindparam("now", type_=DateTime(timezone=True)),
)

# A hold moves state (guarded on its current state) and its unit rows move with it.
_UNIT_TRANSITION = """
    WITH moved AS (
        UPDATE inventory.holds
           SET state = :to_state
         WHERE hold_id = :hold_id
           AND state = :from_state {extra_guard}
     RETURNING hold_id
    )
    UPDATE inventory.stock_units u
       SET state = '{unit_state}', hold_id = {unit_hold}
      FROM moved
     WHERE u.hold_id = moved.hold_id
    RETURNING u.unit_no
"""


def _unit_transition(unit_state: str, extra_guard: str = "") -> TextClause:
    unit_hold = "NULL" if unit_state == "available" else "u.hold_id"
    sql = _UNIT_TRANSITION.format(
        unit_state=unit_state, unit_hold=unit_hold, extra_guard=extra_guard
    )
    stmt = text(sql).bindparams(bindparam("hold_id", type_=Uuid))
    if ":now" in sql:
        stmt = stmt.bindparams(bindparam("now", type_=DateTime(timezone=True)))
    return stmt


EXPIRE = text(f"""
    WITH ended AS (
        UPDATE inventory.holds
           SET state = 'expired'
         WHERE drop_id = :drop_id AND state = 'active' AND lease_until <= {NOW}
     RETURNING hold_id
    ), freed AS (
        UPDATE inventory.stock_units u
           SET state = 'available', hold_id = NULL
          FROM ended
         WHERE u.hold_id = ended.hold_id
     RETURNING 1
    )
    SELECT (SELECT COUNT(*) FROM ended) AS n,
           (SELECT COUNT(*) FROM freed) AS units,
           EXISTS (SELECT 1 FROM inventory.stock_pools WHERE drop_id = :drop_id) AS pool_exists
""").bindparams(bindparam("drop_id", type_=Uuid), bindparam("now", type_=DateTime(timezone=True)))

UNIT_TOTALS = text("""
    SELECT p.total,
           COUNT(*) FILTER (WHERE u.state = 'available'),
           COUNT(*) FILTER (WHERE u.state = 'held'),
           COUNT(*) FILTER (WHERE u.state = 'sold')
      FROM inventory.stock_pools p
      LEFT JOIN inventory.stock_units u USING (drop_id)
     WHERE p.drop_id = :d
     GROUP BY p.total
""").bindparams(bindparam("d", type_=Uuid))


class UnitPoolPostgresLedger(GuardedPostgresLedger):
    RELEASE_SQL = _unit_transition("available")
    COMMIT_SQL = _unit_transition("sold", extra_guard=f"AND lease_until > {NOW}")
    REVERT_SQL = _unit_transition("available")

    def __init__(self, engine: AsyncEngine, clock: Clock | None = None) -> None:
        super().__init__(engine, clock)

    async def create_pool(self, drop_id: UUID, total: int) -> None:
        try:
            async with self._engine.begin() as conn:
                await conn.execute(
                    text("""INSERT INTO inventory.stock_pools
                            (drop_id, total, available, held, sold, layout)
                            VALUES (:d, :t, 0, 0, 0, 'units')""").bindparams(
                        bindparam("d", type_=Uuid)
                    ),
                    {"d": drop_id, "t": total},
                )
                await conn.execute(
                    text("""INSERT INTO inventory.stock_units (drop_id, unit_no, state)
                            SELECT :d, g, 'available' FROM generate_series(1, :t) g""").bindparams(
                        bindparam("d", type_=Uuid), bindparam("t", type_=Integer)
                    ),
                    {"d": drop_id, "t": total},
                )
        except IntegrityError as e:
            raise PoolAlreadyExists(drop_id) from e
        # Without fresh statistics the planner doesn't know the free-unit index is selective,
        # and a new pool crawled at ~10 claims/s until auto-analyze ran (M2 measurement).
        async with self._engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text("ANALYZE inventory.stock_units"))

    async def snapshot(self, drop_id: UUID) -> PoolSnapshot | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(UNIT_TOTALS, {"d": drop_id})).one_or_none()
        return None if row is None else PoolSnapshot(*(int(v) for v in row))

    async def audit(self, drop_id: UUID) -> PoolAudit | None:
        base = await super().audit(drop_id)  # hold records by state
        snap = await self.snapshot(drop_id)
        if base is None or snap is None:
            return None
        return PoolAudit(snap, base.held_by_records, base.sold_by_records)

    async def hold(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult:
        try:
            async with self._engine.begin() as conn:
                pre = (
                    await conn.execute(
                        PRECHECK,
                        {"now": self._now_param(), "hold_id": hold_id, "drop_id": drop_id},
                    )
                ).one()
            if pre.seen:
                return Held(hold_id)
            if not pre.pool_exists:
                raise UnknownPool(drop_id)
            if lease_until <= pre.now:
                raise InvalidRequest("lease must end in the future")
            for _ in range(CLAIM_ATTEMPTS):
                async with self._engine.connect() as conn, conn.begin() as tx:
                    claimed = len(
                        (
                            await conn.execute(
                                CLAIM, {"drop_id": drop_id, "hold_id": hold_id, "qty": qty}
                            )
                        ).all()
                    )
                    if claimed == qty:
                        await conn.execute(
                            INSERT_HOLD,
                            {
                                "hold_id": hold_id,
                                "drop_id": drop_id,
                                "qty": qty,
                                "lease_until": lease_until,
                            },
                        )
                        return Held(hold_id)
                    await tx.rollback()  # all or nothing: give back the partial claim
                async with self._engine.connect() as conn:
                    free = int(await conn.scalar(FREE_UNITS, {"d": drop_id}))
                if free < qty:
                    return SoldOut(remaining=free)  # true at this snapshot: linearizable
            raise LedgerBusy("free units exist but are all being claimed; try again")
        except IntegrityError:
            return Held(hold_id)

    async def expire_leases(self, drop_id: UUID) -> int:
        async with self._engine.begin() as conn:
            row = (await conn.execute(EXPIRE, {"now": self._now_param(), "drop_id": drop_id})).one()
        if not row.pool_exists:
            raise UnknownPool(drop_id)
        return int(row.n)
