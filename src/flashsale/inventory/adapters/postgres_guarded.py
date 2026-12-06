"""Guarded-UPDATE StockLedger: the database checks and changes in one statement.

Instead of reading a number into Python and writing a computed value back, every decision is a
condition inside the UPDATE itself:

    UPDATE stock_pools SET available = available - :qty ... WHERE available >= :qty

Postgres evaluates `available >= :qty` against the row's *current* value while holding the row
lock, so no one can ever act on a stale read. If the WHERE doesn't match, nothing happens and we
learn "sold out" from the empty RETURNING.

Each operation is ONE statement: a data-modifying CTE changes the hold row and the pool row
together. That keeps the hot pool-row lock held for the shortest possible time (one statement
plus commit), which is what sets the throughput ceiling on a single row.

The SQL is written out by hand on purpose: "the SQL we write is the SQL that runs" (ADR-0007).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import TextClause, bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.types import DateTime, Integer, Uuid

from flashsale.inventory.adapters.postgres_common import PostgresLedgerBase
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

NOW = "COALESCE(CAST(:now AS timestamptz), clock_timestamp())"


def _sql(sql: str) -> TextClause:
    return text(sql).bindparams(
        bindparam("now", type_=DateTime(timezone=True)),
    )


HOLD = text("""
    WITH taken AS (
        UPDATE inventory.stock_pools
           SET available = available - :qty,
               held      = held + :qty
         WHERE drop_id = :drop_id
           AND available >= :qty                     -- the guard
     RETURNING drop_id
    )
    INSERT INTO inventory.holds (hold_id, drop_id, qty, state, lease_until)
    SELECT :hold_id, drop_id, :qty, 'active', :lease_until FROM taken
    RETURNING hold_id
""").bindparams(
    bindparam("qty", type_=Integer),
    bindparam("drop_id", type_=Uuid),
    bindparam("hold_id", type_=Uuid),
    bindparam("lease_until", type_=DateTime(timezone=True)),
)

# Shape shared by release / commit / revert: move ONE hold from one state to another (guarded on
# its current state), then shift its qty between two pool counters, in one statement.
_TRANSITION = """
    WITH moved AS (
        UPDATE inventory.holds
           SET state = :to_state
         WHERE hold_id = :hold_id
           AND state = :from_state {extra_guard}
     RETURNING drop_id, qty
    )
    UPDATE inventory.stock_pools p
       SET {dec} = p.{dec} - m.qty,
           {inc} = p.{inc} + m.qty
      FROM moved m
     WHERE p.drop_id = m.drop_id
    RETURNING p.drop_id
"""


def _transition(dec: str, inc: str, extra_guard: str = "") -> TextClause:
    sql = _TRANSITION.format(dec=dec, inc=inc, extra_guard=extra_guard)
    stmt = _sql(sql) if ":now" in sql else text(sql)
    return stmt.bindparams(bindparam("hold_id", type_=Uuid))


RELEASE = _transition(dec="held", inc="available")
COMMIT = _transition(dec="held", inc="sold", extra_guard=f"AND lease_until > {NOW}")
REVERT = _transition(dec="sold", inc="available")

EXPIRE = _sql(f"""
    WITH ended AS (
        UPDATE inventory.holds
           SET state = 'expired'
         WHERE drop_id = :drop_id
           AND state = 'active'
           AND lease_until <= {NOW}
     RETURNING qty
    ), total AS (
        SELECT COALESCE(SUM(qty), 0) AS qty, COUNT(*) AS n FROM ended
    )
    UPDATE inventory.stock_pools p
       SET held = p.held - t.qty,
           available = p.available + t.qty
      FROM total t
     WHERE p.drop_id = :drop_id
    RETURNING t.n
""").bindparams(bindparam("drop_id", type_=Uuid))

HOLD_STATE = _sql(f"""
    SELECT state, lease_until > {NOW} AS in_lease FROM inventory.holds WHERE hold_id = :hold_id
""").bindparams(bindparam("hold_id", type_=Uuid))

# How many times a guarded transition is re-run when the read-back says it should have applied.
TRANSITION_ATTEMPTS = 5
PRECHECK = _sql(f"""
    SELECT {NOW} AS now,
           EXISTS (SELECT 1 FROM inventory.holds WHERE hold_id = :hold_id) AS seen,
           (SELECT available FROM inventory.stock_pools WHERE drop_id = :drop_id) AS available
""").bindparams(bindparam("hold_id", type_=Uuid), bindparam("drop_id", type_=Uuid))


class GuardedPostgresLedger(PostgresLedgerBase):
    # Subclasses (e.g. the sharded ledger) swap in their own transition statements.
    RELEASE_SQL: TextClause = RELEASE
    COMMIT_SQL: TextClause = COMMIT
    REVERT_SQL: TextClause = REVERT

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
                if pre.available is None:
                    raise UnknownPool(drop_id)
                if lease_until <= pre.now:
                    raise InvalidRequest("lease must end in the future")
                taken = await conn.scalar(
                    HOLD,
                    {
                        "qty": qty,
                        "drop_id": drop_id,
                        "hold_id": hold_id,
                        "lease_until": lease_until,
                    },
                )
                if taken is not None:
                    return Held(hold_id)
                # The guard didn't match. Report what's left (informational; it may change).
                remaining = await conn.scalar(
                    text("SELECT available FROM inventory.stock_pools WHERE drop_id = :d"),
                    {"d": drop_id},
                )
                return SoldOut(remaining=int(remaining))
        except IntegrityError:
            # The same hold_id raced itself: the other request won, so this one is a repeat.
            return Held(hold_id)

    async def _try(
        self, stmt: TextClause, hold_id: UUID, from_state: HoldState, to_state: HoldState
    ) -> tuple[bool, HoldState | None]:
        """Run a guarded transition. Returns (moved, state afterwards if it didn't move).

        Why the loop: at READ COMMITTED every *statement* gets a fresh snapshot. If the hold's
        INSERT commits between our UPDATE (which didn't see the row, so matched nothing) and
        our read-back (which does see it, as ACTIVE), the read-back contradicts the UPDATE.
        Answering from that read-back gave "refused" for a perfectly valid hold; the
        linearizability test caught it. When the read-back says the transition *should* have
        applied, the only honest move is to try it again.
        """
        params: dict[str, object] = {
            "hold_id": hold_id,
            "from_state": from_state,
            "to_state": to_state,
        }
        if ":now" in str(stmt):
            params["now"] = self._now_param()
        lease_matters = stmt is self.COMMIT_SQL
        for _ in range(TRANSITION_ATTEMPTS):
            async with self._engine.begin() as conn:
                if await conn.scalar(stmt, params) is not None:
                    return True, None
                row = (
                    await conn.execute(HOLD_STATE, {"hold_id": hold_id, "now": self._now_param()})
                ).one_or_none()
            if row is None:
                return False, None
            state = HoldState(row.state)
            should_have_moved = state is from_state and (row.in_lease or not lease_matters)
            if not should_have_moved:
                return False, state
        raise LedgerBusy(f"hold {hold_id} kept changing under us")

    async def release(self, hold_id: UUID) -> ReleaseResult:
        moved, state = await self._try(
            self.RELEASE_SQL, hold_id, HoldState.ACTIVE, HoldState.RELEASED
        )
        if moved or state is HoldState.RELEASED:
            return ReleaseResult.RELEASED
        return ReleaseResult.UNKNOWN_HOLD if state is None else ReleaseResult.NOT_ACTIVE

    async def commit(self, hold_id: UUID) -> CommitResult:
        moved, state = await self._try(
            self.COMMIT_SQL, hold_id, HoldState.ACTIVE, HoldState.COMMITTED
        )
        if moved or state is HoldState.COMMITTED:
            return CommitResult.SOLD
        return CommitResult.UNKNOWN_HOLD if state is None else CommitResult.REFUSED

    async def revert(self, hold_id: UUID) -> RevertResult:
        moved, state = await self._try(
            self.REVERT_SQL, hold_id, HoldState.COMMITTED, HoldState.REVERTED
        )
        if moved or state is HoldState.REVERTED:
            return RevertResult.REVERTED
        return RevertResult.UNKNOWN_HOLD if state is None else RevertResult.NOT_COMMITTED

    async def expire_leases(self, drop_id: UUID) -> int:
        async with self._engine.begin() as conn:
            n = await conn.scalar(EXPIRE, {"now": self._now_param(), "drop_id": drop_id})
        if n is None:
            raise UnknownPool(drop_id)
        return int(n)
