"""Postgres store for drops (schema `drop`). State changes and their events commit together."""

from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.types import Uuid

from flashsale.drop.application.facade import Drop, DropConfig, DropState
from flashsale.platform.outbox import enqueue

_COLS = """drop_id, merchant_id, name, total_units, starts_at, max_units_per_order,
           max_units_per_buyer, details_minutes, payment_minutes, release_rate_per_s,
           paused, state, unit_price_minor, currency, pow_bits"""

_INSERT = text(f"""
    INSERT INTO drop.drops ({_COLS})
    VALUES (:drop_id, :merchant_id, :name, :total_units, :starts_at, :max_units_per_order,
            :max_units_per_buyer, :details_minutes, :payment_minutes, :release_rate_per_s,
            :paused, :state, :unit_price_minor, :currency, :pow_bits)
""").bindparams(bindparam("drop_id", type_=Uuid), bindparam("merchant_id", type_=Uuid))

_UPDATE = text("""
    UPDATE drop.drops
       SET state = :state, paused = :paused, release_rate_per_s = :release_rate_per_s
     WHERE drop_id = :drop_id
""").bindparams(bindparam("drop_id", type_=Uuid))

_GET = text(f"SELECT {_COLS} FROM drop.drops WHERE drop_id = :drop_id").bindparams(
    bindparam("drop_id", type_=Uuid)
)


def _params(d: Drop) -> dict[str, object]:
    c = d.config
    return {
        "drop_id": d.drop_id,
        "merchant_id": d.merchant_id,
        "name": c.name,
        "total_units": c.total_units,
        "starts_at": c.starts_at,
        "max_units_per_order": c.max_units_per_order,
        "max_units_per_buyer": c.buyer_limit,
        "details_minutes": c.details_minutes,
        "payment_minutes": c.payment_minutes,
        "release_rate_per_s": c.release_rate_per_s,
        "paused": d.paused,
        "state": d.state,
        "unit_price_minor": c.unit_price_minor,
        "currency": c.currency,
        "pow_bits": c.pow_bits,
    }


def _drop(r: Row[tuple[object, ...]]) -> Drop:
    m = r._mapping
    config = DropConfig(
        name=m["name"],
        total_units=m["total_units"],
        starts_at=m["starts_at"],
        unit_price_minor=m["unit_price_minor"],
        currency=m["currency"],
        pow_bits=m["pow_bits"],
        max_units_per_order=m["max_units_per_order"],
        max_units_per_buyer=m["max_units_per_buyer"],
        details_minutes=m["details_minutes"],
        payment_minutes=m["payment_minutes"],
        release_rate_per_s=m["release_rate_per_s"],
    )
    return Drop(m["drop_id"], m["merchant_id"], config, DropState(m["state"]), m["paused"])


class PostgresDropStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(self, drop: Drop) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(_INSERT, _params(drop))

    async def get(self, merchant_id: UUID | None, drop_id: UUID) -> Drop | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_GET, {"drop_id": drop_id})).one_or_none()
        if row is None:
            return None
        drop = _drop(row)
        if merchant_id is not None and drop.merchant_id != merchant_id:
            return None  # another merchant's drop looks exactly like a missing one
        return drop

    async def save(self, drop: Drop, topic: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(_UPDATE, _params(drop))
            await enqueue(conn, topic, drop.event())
