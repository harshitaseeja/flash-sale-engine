"""Merchant webhooks (ADR-0008; Tito's documented behaviour as the template).

- Each endpoint has its own signing secret. Every request carries
  `Flashsale-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>." + body)>`, so the
  merchant can verify it came from us and reject replays older than a few minutes.
- `order.placed` fans out into one `webhook.delivery` outbox event per enabled endpoint, written
  in the same transaction as the event log entry. Delivery is at least once (`Flashsale-Event-Id`
  lets the merchant de-duplicate).
- A failed delivery raises, so the outbox retries it with exponential backoff (up to 5 minutes
  apart). After 10 consecutive failures the endpoint is auto-disabled and its deliveries are
  dropped (recorded) instead of retried forever.
- Merchants can replay any logged event to their enabled endpoints.
"""

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID, uuid4

from flashsale.shared.clock import Clock

TOPIC_WEBHOOK_DELIVERY = "webhook.delivery"
DISABLE_AFTER = 10


class DeliveryFailed(RuntimeError):
    """Raised so the outbox keeps the delivery and retries it with backoff."""


class UnknownEvent(LookupError):
    pass


@dataclass(frozen=True)
class Endpoint:
    endpoint_id: UUID
    merchant_id: UUID
    url: str
    secret: bytes
    disabled: bool
    consecutive_failures: int


class WebhookStore(Protocol):
    async def add_endpoint(self, merchant_id: UUID, url: str, secret: bytes) -> UUID: ...

    async def endpoints(self, merchant_id: UUID) -> list[Endpoint]: ...

    async def endpoint(self, endpoint_id: UUID) -> Endpoint | None: ...

    async def log_and_fan_out(
        self, event_id: UUID, merchant_id: UUID, event_type: str, body: dict[str, Any]
    ) -> int:
        """Record the event (for replay) and enqueue one delivery per enabled endpoint, in one
        transaction. Returns how many deliveries were enqueued."""
        ...

    async def fan_out_again(self, merchant_id: UUID, event_id: UUID) -> int: ...

    async def record_result(self, endpoint_id: UUID, ok: bool, disable_after: int) -> None: ...


class WebhookSender(Protocol):
    async def post(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        """Returns the HTTP status; raises on a transport error (no response)."""
        ...


def signature(secret: bytes, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret, f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def verify_signature(
    secret: bytes, header: str, body: bytes, now_s: int, tolerance_s: int = 300
) -> bool:
    """What a merchant runs on receipt (published in our integration guide)."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        t = int(parts["t"])
    except ValueError, KeyError:
        return False
    if abs(now_s - t) > tolerance_s:
        return False
    return hmac.compare_digest(signature(secret, t, body), header)


@dataclass(frozen=True)
class WebhookFacade:
    store: WebhookStore
    sender: WebhookSender
    clock: Clock

    async def add_endpoint(self, merchant_id: UUID, url: str) -> tuple[UUID, str]:
        if not url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
            raise ValueError("webhook URLs must be https (or localhost for development)")
        secret = secrets.token_bytes(32)
        return await self.store.add_endpoint(merchant_id, url, secret), secret.hex()

    async def endpoints(self, merchant_id: UUID) -> list[Endpoint]:
        return await self.store.endpoints(merchant_id)

    async def publish(self, merchant_id: UUID, event_type: str, body: dict[str, Any]) -> int:
        return await self.store.log_and_fan_out(uuid4(), merchant_id, event_type, body)

    async def replay(self, merchant_id: UUID, event_id: UUID) -> int:
        return await self.store.fan_out_again(merchant_id, event_id)

    async def deliver(self, delivery: dict[str, Any]) -> None:
        """Outbox handler for `webhook.delivery`. Raises DeliveryFailed to be retried."""
        endpoint = await self.store.endpoint(UUID(delivery["endpoint_id"]))
        if endpoint is None or endpoint.disabled:
            return  # dropped: the endpoint is gone or auto-disabled (it's in the event log)
        body = json.dumps(
            {"id": delivery["event_id"], "type": delivery["type"], "data": delivery["body"]},
            separators=(",", ":"),
        ).encode()
        headers = {
            "Content-Type": "application/json",
            "Flashsale-Event-Id": delivery["event_id"],
            "Flashsale-Event-Type": delivery["type"],
            "Flashsale-Signature": signature(
                endpoint.secret, int(self.clock.now().timestamp()), body
            ),
        }
        try:
            status = await self.sender.post(endpoint.url, body, headers)
        except Exception as e:
            await self.store.record_result(endpoint.endpoint_id, False, DISABLE_AFTER)
            raise DeliveryFailed(f"{endpoint.url}: {e!r}") from e
        ok = 200 <= status < 300
        await self.store.record_result(endpoint.endpoint_id, ok, DISABLE_AFTER)
        if not ok:
            raise DeliveryFailed(f"{endpoint.url}: HTTP {status}")
