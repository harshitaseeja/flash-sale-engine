"""Merchant Integration's public API (ADR-0008, decision log D-016).

M3 scope: register a merchant, authenticate its API key, and hand Admission the secret it needs
to verify buyer tokens (ADR-0013). Gateway connections and webhook endpoints come in M4.
"""

import hashlib
import secrets
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID, uuid4

TOPIC_MERCHANT_REGISTERED = "merchant.registered"


@dataclass(frozen=True)
class NewMerchant:
    """Returned ONCE at registration. The API key isn't stored, so it can't be shown again."""

    merchant_id: UUID
    api_key: str
    buyer_token_secret: str  # hex; the merchant signs buyer tokens with it


class MerchantStore(Protocol):
    async def add(
        self, merchant_id: UUID, name: str, api_key_hash: bytes, buyer_token_secret: bytes
    ) -> None:
        """Persist the merchant AND enqueue `merchant.registered` in the same transaction."""
        ...

    async def by_api_key_hash(self, api_key_hash: bytes) -> UUID | None: ...


def hash_api_key(api_key: str) -> bytes:
    # A 256-bit random key needs no slow hash (bcrypt etc. defend low-entropy passwords).
    return hashlib.sha256(api_key.encode()).digest()


@dataclass(frozen=True)
class MerchantFacade:
    store: MerchantStore

    async def register(self, name: str) -> NewMerchant:
        if not name.strip():
            raise ValueError("merchant name is required")
        merchant_id = uuid4()
        api_key = "fsk_" + secrets.token_urlsafe(32)
        buyer_secret = secrets.token_bytes(32)
        await self.store.add(merchant_id, name.strip(), hash_api_key(api_key), buyer_secret)
        return NewMerchant(merchant_id, api_key, buyer_secret.hex())

    async def authenticate(self, api_key: str) -> UUID | None:
        return await self.store.by_api_key_hash(hash_api_key(api_key))
