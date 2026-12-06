"""Merchant webhooks: signed, delivered at least once through the outbox, retried with backoff,
auto-disabled after repeated failures, replayable (ADR-0008)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.merchant.adapters.postgres import PostgresMerchantStore
from flashsale.merchant.adapters.webhooks import PostgresWebhookStore
from flashsale.merchant.application.facade import MerchantFacade
from flashsale.merchant.application.webhooks import (
    TOPIC_WEBHOOK_DELIVERY,
    WebhookFacade,
    verify_signature,
)
from flashsale.platform.outbox import OutboxRelay
from flashsale.shared.clock import FakeClock

pytestmark = pytest.mark.integration

NOW = datetime(2026, 6, 1, tzinfo=UTC)


class RecordingSender:
    def __init__(self) -> None:
        self.status = 200
        self.sent: list[tuple[str, bytes, dict[str, str]]] = []

    async def post(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        self.sent.append((url, body, headers))
        return self.status


@pytest.fixture
async def world(clean_db: AsyncEngine) -> dict[str, Any]:
    async with clean_db.begin() as conn:
        await conn.execute(text("TRUNCATE merchant.webhook_endpoints, merchant.webhook_events"))
    merchant = await MerchantFacade(PostgresMerchantStore(clean_db)).register("Kicks")
    sender = RecordingSender()
    hooks = WebhookFacade(PostgresWebhookStore(clean_db), sender, FakeClock(NOW))
    endpoint_id, secret = await hooks.add_endpoint(merchant.merchant_id, "https://kicks.test/hook")
    relay = OutboxRelay(clean_db, {TOPIC_WEBHOOK_DELIVERY: [hooks.deliver]})
    async with clean_db.begin() as conn:  # drop merchant.registered: not under test here
        await conn.execute(text("TRUNCATE platform.outbox"))
    return {
        "m": merchant.merchant_id,
        "hooks": hooks,
        "sender": sender,
        "relay": relay,
        "secret": bytes.fromhex(secret),
        "endpoint": endpoint_id,
        "db": clean_db,
    }


async def test_delivery_is_signed_and_verifiable(world: dict[str, Any]) -> None:
    assert await world["hooks"].publish(world["m"], "order.placed", {"order_id": "o1"}) == 1
    assert (await world["relay"].deliver_batch()).delivered == 1
    url, body, headers = world["sender"].sent[0]
    assert url == "https://kicks.test/hook"
    assert verify_signature(
        world["secret"], headers["Flashsale-Signature"], body, int(NOW.timestamp())
    )
    assert not verify_signature(
        world["secret"], headers["Flashsale-Signature"], body + b" ", int(NOW.timestamp())
    )
    assert not verify_signature(  # a captured request replayed an hour later
        world["secret"], headers["Flashsale-Signature"], body, int(NOW.timestamp()) + 3600
    )
    assert b'"order_id":"o1"' in body and headers["Flashsale-Event-Type"] == "order.placed"


async def test_failures_are_retried_and_counted(world: dict[str, Any]) -> None:
    world["sender"].status = 500
    await world["hooks"].publish(world["m"], "order.placed", {"order_id": "o1"})
    report = await world["relay"].deliver_batch()
    assert (report.delivered, report.failed) == (0, 1)
    assert await world["relay"].pending() == 1  # kept for a retry with backoff
    [e] = await world["hooks"].endpoints(world["m"])
    assert (e.consecutive_failures, e.disabled) == (1, False)


async def test_endpoint_auto_disables_after_ten_failures(world: dict[str, Any]) -> None:
    async with world["db"].begin() as conn:
        await conn.execute(text("UPDATE merchant.webhook_endpoints SET consecutive_failures = 9"))
    world["sender"].status = 503
    await world["hooks"].publish(world["m"], "order.placed", {"order_id": "o1"})
    await world["relay"].deliver_batch()
    [e] = await world["hooks"].endpoints(world["m"])
    assert e.disabled
    assert await world["hooks"].publish(world["m"], "order.placed", {"order_id": "o2"}) == 0


async def test_success_resets_the_failure_count_and_replay_redelivers(
    world: dict[str, Any],
) -> None:
    async with world["db"].begin() as conn:
        await conn.execute(text("UPDATE merchant.webhook_endpoints SET consecutive_failures = 4"))
    await world["hooks"].publish(world["m"], "order.placed", {"order_id": "o1"})
    await world["relay"].deliver_batch()
    [e] = await world["hooks"].endpoints(world["m"])
    assert e.consecutive_failures == 0
    async with world["db"].connect() as conn:
        event_id = await conn.scalar(text("SELECT event_id FROM merchant.webhook_events"))
    assert await world["hooks"].replay(world["m"], event_id) == 1
    await world["relay"].deliver_batch()
    first, second = world["sender"].sent
    assert first[2]["Flashsale-Event-Id"] == second[2]["Flashsale-Event-Id"]  # same id: dedupable


async def test_webhook_urls_must_be_https(world: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="https"):
        await world["hooks"].add_endpoint(world["m"], "http://evil.test/hook")
