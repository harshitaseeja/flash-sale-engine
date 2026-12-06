"""Postgres WebhookStore and an httpx WebhookSender."""

from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.types import LargeBinary, Uuid

from flashsale.merchant.application.webhooks import TOPIC_WEBHOOK_DELIVERY, Endpoint, UnknownEvent
from flashsale.platform.outbox import enqueue

_E, _M = bindparam("e", type_=Uuid), bindparam("m", type_=Uuid)
_COLS = "endpoint_id, merchant_id, url, secret, disabled, consecutive_failures"

_ADD = text("""
    INSERT INTO merchant.webhook_endpoints (endpoint_id, merchant_id, url, secret)
    VALUES (:e, :m, :url, :s)
""").bindparams(_E, _M, bindparam("s", type_=LargeBinary))
_BY_MERCHANT = text(
    f"SELECT {_COLS} FROM merchant.webhook_endpoints WHERE merchant_id = :m"
).bindparams(_M)
_BY_ID = text(f"SELECT {_COLS} FROM merchant.webhook_endpoints WHERE endpoint_id = :e").bindparams(
    _E
)
_ENABLED = text("""
    SELECT endpoint_id FROM merchant.webhook_endpoints WHERE merchant_id = :m AND NOT disabled
""").bindparams(_M)
_LOG = text("""
    INSERT INTO merchant.webhook_events (event_id, merchant_id, type, body)
    VALUES (:e, :m, :t, :b)
""").bindparams(_E, _M, bindparam("b", type_=JSONB))
_LOGGED = text("""
    SELECT type, body FROM merchant.webhook_events WHERE event_id = :e AND merchant_id = :m
""").bindparams(_E, _M)
_OK = text(
    "UPDATE merchant.webhook_endpoints SET consecutive_failures = 0 WHERE endpoint_id = :e"
).bindparams(_E)
_FAILED = text("""
    UPDATE merchant.webhook_endpoints
       SET consecutive_failures = consecutive_failures + 1,
           disabled = consecutive_failures + 1 >= :n
     WHERE endpoint_id = :e
""").bindparams(_E)


class PostgresWebhookStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add_endpoint(self, merchant_id: UUID, url: str, secret: bytes) -> UUID:
        endpoint_id = uuid4()
        async with self._engine.begin() as conn:
            await conn.execute(_ADD, {"e": endpoint_id, "m": merchant_id, "url": url, "s": secret})
        return endpoint_id

    async def endpoints(self, merchant_id: UUID) -> list[Endpoint]:
        async with self._engine.connect() as conn:
            return [Endpoint(*r) for r in await conn.execute(_BY_MERCHANT, {"m": merchant_id})]

    async def endpoint(self, endpoint_id: UUID) -> Endpoint | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_BY_ID, {"e": endpoint_id})).one_or_none()
        return None if row is None else Endpoint(*row)

    async def _fan_out(
        self,
        conn: AsyncConnection,
        merchant_id: UUID,
        event_id: UUID,
        event_type: str,
        body: dict[str, Any],
    ) -> int:
        n = 0
        for (endpoint_id,) in await conn.execute(_ENABLED, {"m": merchant_id}):
            delivery = {
                "endpoint_id": str(endpoint_id),
                "event_id": str(event_id),
                "type": event_type,
                "body": body,
            }
            await enqueue(conn, TOPIC_WEBHOOK_DELIVERY, delivery)
            n += 1
        return n

    async def log_and_fan_out(
        self, event_id: UUID, merchant_id: UUID, event_type: str, body: dict[str, Any]
    ) -> int:
        async with self._engine.begin() as conn:
            await conn.execute(_LOG, {"e": event_id, "m": merchant_id, "t": event_type, "b": body})
            return await self._fan_out(conn, merchant_id, event_id, event_type, body)

    async def fan_out_again(self, merchant_id: UUID, event_id: UUID) -> int:
        async with self._engine.begin() as conn:
            row = (await conn.execute(_LOGGED, {"e": event_id, "m": merchant_id})).one_or_none()
            if row is None:
                raise UnknownEvent(event_id)
            return await self._fan_out(conn, merchant_id, event_id, row.type, row.body)

    async def record_result(self, endpoint_id: UUID, ok: bool, disable_after: int) -> None:
        async with self._engine.begin() as conn:
            if ok:
                await conn.execute(_OK, {"e": endpoint_id})
            else:
                await conn.execute(_FAILED, {"e": endpoint_id, "n": disable_after})


class HttpWebhookSender:
    def __init__(self, client: httpx.AsyncClient, timeout_s: float = 5.0) -> None:
        self._http = client
        self._timeout = timeout_s

    async def post(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        r = await self._http.post(url, content=body, headers=headers, timeout=self._timeout)
        return r.status_code
