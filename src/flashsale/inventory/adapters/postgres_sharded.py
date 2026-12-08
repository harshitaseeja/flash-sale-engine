"""Sharded-rows StockLedger (M2 candidate B): one drop's stock split across N counter rows.

Why: a guarded UPDATE on ONE row is capped at about 1 / (commit latency), because each writer
holds that row's lock until its commit is durable. N rows give N independent locks, so N writers
can be mid-commit at once (and Postgres can flush their commits together).

How a hold works (`hold`):
  1. Fast path, one statement: pick a random shard that (in a plain snapshot read) has enough
     units, then run the guarded UPDATE on just that shard. If someone beat us to it, the UPDATE's
     guard re-checks the row after waiting for its lock and simply matches nothing.
  2. If the fast path missed twice: read the sum of all shards (no locks). One consistent
     snapshot that says "not enough" is a valid moment to answer "sold out", so we do.
  3. Otherwise enough stock exists but is spread across shards (a 3-unit hold, but no shard has
     3 left). Slow path: lock every shard in shard order and take units from several shards.
     All-or-nothing still holds (ADR-0003); the hold remembers where each unit came from
     (`hold_allocations`) so a release returns them to the right rows.

Without step 3, a sharded pool tells buyers "sold out" while units remain: fragmentation, the
classic cost of sharding a counter. The model-based test catches exactly that.

Lifecycle transitions reuse the guarded adapter's retry-on-contradiction loop; only their SQL
differs (counters move per allocation instead of on one pool row).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import TextClause, bindparam, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.types import DateTime, Integer, Uuid

from flashsale.inventory.adapters.postgres_guarded import NOW, GuardedPostgresLedger
from flashsale.inventory.application.ports import LedgerBusy, PoolAlreadyExists, UnknownPool
from flashsale.inventory.domain.stock_pool import (
    Held,
    HoldResult,
    HoldState,
    InvalidRequest,
    PoolAudit,
    PoolSnapshot,
    SoldOut,
)
from flashsale.shared.clock import Clock

DEADLOCK = "40P01"
DEADLOCK_RETRIES = 5


def _is_deadlock(e: DBAPIError) -> bool:
    return (getattr(e.orig, "sqlstate", None) or getattr(e.orig, "pgcode", None)) == DEADLOCK


_HOLD_PARAMS = (
    bindparam("qty", type_=Integer),
    bindparam("drop_id", type_=Uuid),
    bindparam("hold_id", type_=Uuid),
    bindparam("lease_until", type_=DateTime(timezone=True)),
)

FAST_HOLD = text("""
    WITH taken AS (
        UPDATE inventory.stock_shards s
           SET available = s.available - :qty,
               held      = s.held + :qty
         WHERE s.drop_id = :drop_id
           AND s.shard = (SELECT shard FROM inventory.stock_shards
                           WHERE drop_id = :drop_id AND available >= :qty
                           ORDER BY random() LIMIT 1)
           AND s.available >= :qty                    -- the guard, re-checked after any lock wait
     RETURNING s.shard
    ), h AS (
        INSERT INTO inventory.holds (hold_id, drop_id, qty, state, lease_until)
        SELECT :hold_id, :drop_id, :qty, 'active', :lease_until FROM taken
    )
    INSERT INTO inventory.hold_allocations (hold_id, shard, qty)
    SELECT :hold_id, shard, :qty FROM taken
    RETURNING shard
""").bindparams(*_HOLD_PARAMS)

TOTAL_AVAILABLE = text(
    "SELECT COALESCE(SUM(available), 0) FROM inventory.stock_shards WHERE drop_id = :d"
).bindparams(bindparam("d", type_=Uuid))

LOCK_ALL_SHARDS = text("""
    SELECT shard, available FROM inventory.stock_shards
     WHERE drop_id = :d ORDER BY shard FOR UPDATE
""").bindparams(bindparam("d", type_=Uuid))

TAKE_FROM_SHARD = text("""
    UPDATE inventory.stock_shards SET available = available - :n, held = held + :n
     WHERE drop_id = :d AND shard = :shard
""").bindparams(bindparam("d", type_=Uuid), bindparam("n", type_=Integer))

INSERT_HOLD = text("""
    INSERT INTO inventory.holds (hold_id, drop_id, qty, state, lease_until)
    VALUES (:hold_id, :drop_id, :qty, 'active', :lease_until)
""").bindparams(*_HOLD_PARAMS)

INSERT_ALLOCATION = text(
    "INSERT INTO inventory.hold_allocations (hold_id, shard, qty) VALUES (:h, :shard, :n)"
).bindparams(bindparam("h", type_=Uuid), bindparam("n", type_=Integer))

# One hold moves state (guarded on its current state); each of its allocations shifts qty between
# two counters on its own shard. Returns a row per touched shard, so "moved" = any row back.
_SHARDED_TRANSITION = """
    WITH moved AS (
        UPDATE inventory.holds
           SET state = :to_state
         WHERE hold_id = :hold_id
           AND state = :from_state {extra_guard}
     RETURNING hold_id, drop_id
    ), alloc AS (
        SELECT m.drop_id, a.shard, a.qty
          FROM inventory.hold_allocations a JOIN moved m USING (hold_id)
    )
    UPDATE inventory.stock_shards s
       SET {dec} = s.{dec} - alloc.qty,
           {inc} = s.{inc} + alloc.qty
      FROM alloc
     WHERE s.drop_id = alloc.drop_id AND s.shard = alloc.shard
    RETURNING s.shard
"""


def _sharded_transition(dec: str, inc: str, extra_guard: str = "") -> TextClause:
    sql = _SHARDED_TRANSITION.format(dec=dec, inc=inc, extra_guard=extra_guard)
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
    ), per_shard AS (
        SELECT a.shard, SUM(a.qty) AS qty
          FROM inventory.hold_allocations a JOIN ended USING (hold_id)
         GROUP BY a.shard
    ), shifted AS (
        UPDATE inventory.stock_shards s
           SET held = s.held - p.qty, available = s.available + p.qty
          FROM per_shard p
         WHERE s.drop_id = :drop_id AND s.shard = p.shard
     RETURNING 1
    )
    SELECT (SELECT COUNT(*) FROM ended) AS n,
           EXISTS (SELECT 1 FROM inventory.stock_pools WHERE drop_id = :drop_id) AS pool_exists,
           (SELECT COUNT(*) FROM shifted) AS shards_touched
""").bindparams(bindparam("drop_id", type_=Uuid), bindparam("now", type_=DateTime(timezone=True)))

SHARD_TOTALS = text("""
    SELECT p.total,
           COALESCE(SUM(s.available), 0), COALESCE(SUM(s.held), 0), COALESCE(SUM(s.sold), 0)
      FROM inventory.stock_pools p
      LEFT JOIN inventory.stock_shards s USING (drop_id)
     WHERE p.drop_id = :d
     GROUP BY p.total
""").bindparams(bindparam("d", type_=Uuid))

PRECHECK = text(f"""
    SELECT {NOW} AS now,
           EXISTS (SELECT 1 FROM inventory.holds WHERE hold_id = :hold_id) AS seen,
           EXISTS (SELECT 1 FROM inventory.stock_pools WHERE drop_id = :drop_id) AS pool_exists
""").bindparams(
    bindparam("hold_id", type_=Uuid),
    bindparam("drop_id", type_=Uuid),
    bindparam("now", type_=DateTime(timezone=True)),
)


class ShardedPostgresLedger(GuardedPostgresLedger):
    RELEASE_SQL = _sharded_transition(dec="held", inc="available")
    COMMIT_SQL = _sharded_transition(dec="held", inc="sold", extra_guard=f"AND lease_until > {NOW}")
    REVERT_SQL = _sharded_transition(dec="sold", inc="available")

    def __init__(self, engine: AsyncEngine, clock: Clock | None = None, shards: int = 8) -> None:
        super().__init__(engine, clock)
        if shards < 1:
            raise ValueError("shards must be >= 1")
        self.shards = shards

    async def create_pool(self, drop_id: UUID, total: int) -> None:
        n = max(1, min(self.shards, total))  # never more shards than units
        sizes = [total // n + (1 if i < total % n else 0) for i in range(n)]
        try:
            async with self._engine.begin() as conn:
                await conn.execute(
                    text("""INSERT INTO inventory.stock_pools
                            (drop_id, total, available, held, sold, layout)
                            VALUES (:d, :t, 0, 0, 0, 'sharded')""").bindparams(
                        bindparam("d", type_=Uuid)
                    ),
                    {"d": drop_id, "t": total},
                )
                await conn.execute(
                    text("""INSERT INTO inventory.stock_shards
                            (drop_id, shard, available, held, sold)
                            VALUES (:d, :shard, :size, 0, 0)""").bindparams(
                        bindparam("d", type_=Uuid)
                    ),
                    [{"d": drop_id, "shard": i, "size": size} for i, size in enumerate(sizes)],
                )
        except IntegrityError as e:
            raise PoolAlreadyExists(drop_id) from e

    async def snapshot(self, drop_id: UUID) -> PoolSnapshot | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(SHARD_TOTALS, {"d": drop_id})).one_or_none()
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
        params = {"qty": qty, "drop_id": drop_id, "hold_id": hold_id, "lease_until": lease_until}
        try:
            for attempt in range(2):  # 1. fast path: one random eligible shard
                async with self._engine.begin() as conn:
                    if attempt == 0:  # the precheck shares the first attempt's transaction (TC-4)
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
                    if await conn.scalar(FAST_HOLD, params) is not None:
                        return Held(hold_id)
                    # 2. a consistent "not enough anywhere" is a valid moment to say sold out
                    total = int(await conn.scalar(TOTAL_AVAILABLE, {"d": drop_id}))
                if total < qty:
                    return SoldOut(remaining=total)
            return await self._slow_hold(drop_id, hold_id, qty, lease_until)
        except IntegrityError:
            # The same hold_id raced itself: the other request won, so this one is a repeat.
            return Held(hold_id)

    async def _slow_hold(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult:
        """3. Lock every shard and take units from several. Shard order alone does NOT prevent
        deadlocks: a multi-shard release/commit/revert or lease expiry locks shards in any order,
        and Postgres may abort this side to break the cycle. Then we simply run again (D-047)."""
        for _ in range(DEADLOCK_RETRIES):
            try:
                return await self._slow_hold_once(drop_id, hold_id, qty, lease_until)
            except DBAPIError as e:
                if not _is_deadlock(e):
                    raise
        raise LedgerBusy(f"hold {hold_id}: repeated deadlocks")

    async def _slow_hold_once(
        self, drop_id: UUID, hold_id: UUID, qty: int, lease_until: datetime
    ) -> HoldResult:
        async with self._engine.begin() as conn:
            shards = (await conn.execute(LOCK_ALL_SHARDS, {"d": drop_id})).all()
            total = sum(available for _, available in shards)
            if total < qty:
                return SoldOut(remaining=total)
            await conn.execute(
                INSERT_HOLD,
                {"qty": qty, "drop_id": drop_id, "hold_id": hold_id, "lease_until": lease_until},
            )
            need = qty
            for shard, available in sorted(shards, key=lambda s: -s[1]):  # fewest pieces
                take = min(need, available)
                if take == 0:
                    break
                await conn.execute(TAKE_FROM_SHARD, {"d": drop_id, "shard": shard, "n": take})
                await conn.execute(INSERT_ALLOCATION, {"h": hold_id, "shard": shard, "n": take})
                need -= take
            return Held(hold_id)

    async def _try(
        self, stmt: TextClause, hold_id: UUID, from_state: HoldState, to_state: HoldState
    ) -> tuple[bool, HoldState | None]:
        # Two multi-shard holds ending at once can lock the same shards in different orders.
        # Postgres detects the deadlock and aborts one; that one simply runs again.
        for _ in range(DEADLOCK_RETRIES):
            try:
                return await super()._try(stmt, hold_id, from_state, to_state)
            except DBAPIError as e:
                if not _is_deadlock(e):
                    raise
        raise LedgerBusy(f"hold {hold_id}: repeated deadlocks")

    async def expire_leases(self, drop_id: UUID) -> int:
        for _ in range(DEADLOCK_RETRIES):  # many shards at once, in any order: same as above
            try:
                async with self._engine.begin() as conn:
                    params = {"now": self._now_param(), "drop_id": drop_id}
                    row = (await conn.execute(EXPIRE, params)).one()
                break
            except DBAPIError as e:
                if not _is_deadlock(e):
                    raise
        else:
            raise LedgerBusy(f"drop {drop_id}: repeated deadlocks expiring leases")
        if not row.pool_exists:
            raise UnknownPool(drop_id)
        return int(row.n)
