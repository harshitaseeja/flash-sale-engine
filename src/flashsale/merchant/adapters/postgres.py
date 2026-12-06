"""Postgres store for merchants. Registration writes the merchant and its event atomically."""

from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.types import LargeBinary, Uuid

from flashsale.merchant.application.facade import TOPIC_MERCHANT_REGISTERED
from flashsale.platform.outbox import enqueue

_INSERT = text("""
    INSERT INTO merchant.merchants (merchant_id, name, api_key_hash, buyer_token_secret)
    VALUES (:merchant_id, :name, :api_key_hash, :secret)
""").bindparams(
    bindparam("merchant_id", type_=Uuid),
    bindparam("api_key_hash", type_=LargeBinary),
    bindparam("secret", type_=LargeBinary),
)
_BY_KEY = text("SELECT merchant_id FROM merchant.merchants WHERE api_key_hash = :h").bindparams(
    bindparam("h", type_=LargeBinary)
)


class PostgresMerchantStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(
        self, merchant_id: UUID, name: str, api_key_hash: bytes, buyer_token_secret: bytes
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                _INSERT,
                {
                    "merchant_id": merchant_id,
                    "name": name,
                    "api_key_hash": api_key_hash,
                    "secret": buyer_token_secret,
                },
            )
            await enqueue(
                conn,
                TOPIC_MERCHANT_REGISTERED,
                {"merchant_id": str(merchant_id), "buyer_token_secret": buyer_token_secret.hex()},
            )

    async def by_api_key_hash(self, api_key_hash: bytes) -> UUID | None:
        async with self._engine.connect() as conn:
            merchant_id: UUID | None = await conn.scalar(_BY_KEY, {"h": api_key_hash})
            return merchant_id
