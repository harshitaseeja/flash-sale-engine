"""The transactional outbox and its relay (ADR-0007 §7, decision log D-015).

Writing: a context's adapter calls `enqueue(conn, topic, payload)` on the SAME connection and
transaction as its state change. Both commit or neither does, so there's no dual write.

Delivering (`OutboxRelay.deliver_batch`), without holding a transaction open while handlers run
(long transactions are hazardous for Postgres queues):
  1. claim: in one short statement, take up to N due events with `FOR UPDATE SKIP LOCKED` and push
     their `available_at` 30 s into the future (a lease), then commit;
  2. run every handler for each event, outside any transaction;
  3. success → DELETE the row. Failure → attempts + 1, back off exponentially, record the error.
If the relay dies between 1 and 3, the lease runs out and another relay delivers it again:
**at-least-once**, so every handler must be idempotent.
"""

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.types import Integer, Text, Uuid

log = logging.getLogger("flashsale.outbox")

type Payload = dict[str, Any]
type Handler = Callable[[Payload], Awaitable[None]]

LEASE_S = 30
MAX_BACKOFF_S = 300

_INSERT = text("""
    INSERT INTO platform.outbox (event_id, topic, payload) VALUES (:event_id, :topic, :payload)
""").bindparams(
    bindparam("event_id", type_=Uuid),
    bindparam("topic", type_=Text),
    bindparam("payload", type_=JSONB),
)

_CLAIM = text(f"""
    WITH due AS (
        SELECT event_id FROM platform.outbox
         WHERE available_at <= clock_timestamp()
         ORDER BY created_at
         LIMIT :n
           FOR UPDATE SKIP LOCKED
    )
    UPDATE platform.outbox o
       SET available_at = clock_timestamp() + interval '{LEASE_S} seconds'
      FROM due
     WHERE o.event_id = due.event_id
    RETURNING o.event_id, o.topic, o.payload, o.attempts
""").bindparams(bindparam("n", type_=Integer))

_DELETE = text("DELETE FROM platform.outbox WHERE event_id = :event_id").bindparams(
    bindparam("event_id", type_=Uuid)
)

_RESCHEDULE = text("""
    UPDATE platform.outbox
       SET attempts = attempts + 1,
           available_at = clock_timestamp() + make_interval(secs => :backoff_s),
           last_error = :error
     WHERE event_id = :event_id
""").bindparams(bindparam("event_id", type_=Uuid), bindparam("backoff_s", type_=Integer))


async def enqueue(conn: AsyncConnection, topic: str, payload: Payload) -> uuid.UUID:
    """Record an event inside the caller's transaction. It's delivered only if that commits."""
    event_id = uuid.uuid4()
    # Round-trip through JSON now so a payload that can't be serialised fails at the write site.
    await conn.execute(
        _INSERT, {"event_id": event_id, "topic": topic, "payload": json.loads(json.dumps(payload))}
    )
    return event_id


@dataclass(frozen=True)
class DeliveryReport:
    delivered: int
    failed: int


class OutboxRelay:
    def __init__(self, engine: AsyncEngine, handlers: Mapping[str, Sequence[Handler]]) -> None:
        self._engine = engine
        self._handlers = handlers

    async def deliver_batch(self, limit: int = 100) -> DeliveryReport:
        async with self._engine.begin() as conn:
            claimed = (await conn.execute(_CLAIM, {"n": limit})).all()
        delivered = failed = 0
        for event_id, topic, payload, attempts in claimed:
            try:
                for handler in self._handlers.get(topic, ()):
                    await handler(payload)
            except Exception as e:
                failed += 1
                backoff = min(MAX_BACKOFF_S, 2 ** min(attempts, 16))
                log.warning("outbox %s %s failed (attempt %d): %r", topic, event_id, attempts, e)
                async with self._engine.begin() as conn:
                    await conn.execute(
                        _RESCHEDULE,
                        {"event_id": event_id, "backoff_s": backoff, "error": repr(e)[:2000]},
                    )
                continue
            delivered += 1
            async with self._engine.begin() as conn:
                await conn.execute(_DELETE, {"event_id": event_id})
        return DeliveryReport(delivered, failed)

    async def oldest_age_s(self) -> float:
        """Age of the oldest undelivered event: the relay's lag (ADR-0007 section 7 trigger)."""
        async with self._engine.connect() as conn:
            age = await conn.scalar(
                text(
                    "SELECT EXTRACT(EPOCH FROM clock_timestamp() - min(created_at))"
                    " FROM platform.outbox"
                )
            )
        return float(age or 0.0)

    async def pending(self) -> int:
        async with self._engine.connect() as conn:
            return int(await conn.scalar(text("SELECT count(*) FROM platform.outbox")) or 0)
