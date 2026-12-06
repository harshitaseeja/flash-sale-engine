"""The outbox-relay process role (decision log D-015): delivers platform.outbox events to the
handlers registered below. This table IS the context map's event arrows (01-architecture §2).

Run:  uv run python -m flashsale.entrypoints.outbox_relay   (several may run: SKIP LOCKED)
"""

import asyncio
from typing import Any
from uuid import UUID

import httpx
from prometheus_client import Counter, Gauge
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import AdmissionFacade
from flashsale.drop.adapters.postgres import PostgresDropStore
from flashsale.drop.application.facade import TOPIC_DROP_SCHEDULED, TOPIC_DROP_UPDATED, DropFacade
from flashsale.edge.observability import setup_logging
from flashsale.entrypoints.loop import run_forever
from flashsale.entrypoints.settings import Settings
from flashsale.entrypoints.wiring import build_ledger, create_pool_on_schedule
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.merchant.adapters.webhooks import HttpWebhookSender, PostgresWebhookStore
from flashsale.merchant.application.facade import TOPIC_MERCHANT_REGISTERED
from flashsale.merchant.application.webhooks import TOPIC_WEBHOOK_DELIVERY, WebhookFacade
from flashsale.platform.outbox import Handler, OutboxRelay
from flashsale.shared.clock import SystemClock

DELIVERED = Counter("flashsale_outbox_delivered_total", "Events delivered")
FAILED = Counter("flashsale_outbox_failed_total", "Deliveries that failed (will retry)")
PENDING = Gauge("flashsale_outbox_pending", "Undelivered events")
OLDEST = Gauge("flashsale_outbox_oldest_age_seconds", "Age of the oldest undelivered event")

TOPIC_ORDER_PLACED = "order.placed"  # published by Checkout's Reservation aggregate


def handlers(
    inventory: InventoryFacade,
    admission: AdmissionFacade,
    drops: DropFacade | None = None,
    webhooks: WebhookFacade | None = None,
) -> dict[str, list[Handler]]:
    async def create_pool(e: dict[str, Any]) -> None:
        await create_pool_on_schedule(inventory, e)

    table: dict[str, list[Handler]] = {
        TOPIC_MERCHANT_REGISTERED: [admission.on_merchant_registered],
        # Inventory first: the ticker waits for the pool before admitting anyone.
        TOPIC_DROP_SCHEDULED: [create_pool, admission.on_drop_scheduled],
        TOPIC_DROP_UPDATED: [admission.on_drop_updated],
    }
    if drops is not None and webhooks is not None:
        catalog, hooks = drops, webhooks

        async def notify_merchant(e: dict[str, Any]) -> None:
            # Checkout doesn't know merchants; the drop does. Composed here, in the wiring.
            drop = await catalog.get(None, UUID(e["drop_id"]))
            await hooks.publish(drop.merchant_id, TOPIC_ORDER_PLACED, e)

        table[TOPIC_ORDER_PLACED] = [notify_merchant]
        table[TOPIC_WEBHOOK_DELIVERY] = [hooks.deliver]
    return table


def build_relay(
    engine: AsyncEngine, settings: Settings
) -> tuple[OutboxRelay, Any, httpx.AsyncClient]:
    redis = make_redis(settings.redis_url, 10)
    http = httpx.AsyncClient()
    clock = SystemClock()
    inventory = InventoryFacade(
        build_ledger(engine, settings.inventory_adapter, settings.inventory_shards)
    )
    admission = AdmissionFacade(RedisQueueStore(redis), clock, settings.platform_secret_bytes)
    drops = DropFacade(PostgresDropStore(engine), clock)
    webhooks = WebhookFacade(PostgresWebhookStore(engine), HttpWebhookSender(http), clock)
    return OutboxRelay(engine, handlers(inventory, admission, drops, webhooks)), redis, http


async def main(settings: Settings, interval_s: float = 0.2) -> None:
    engine = create_async_engine(
        settings.database_url, pool_size=2, max_overflow=0, pool_pre_ping=True
    )
    relay, redis, http = build_relay(engine, settings)
    try:

        async def one_pass() -> None:
            report = await relay.deliver_batch()
            DELIVERED.inc(report.delivered)
            FAILED.inc(report.failed)
            PENDING.set(await relay.pending())
            OLDEST.set(await relay.oldest_age_s())

        await run_forever("outbox-relay", one_pass, interval_s, metrics_port=9106)
    finally:
        await http.aclose()
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    setup_logging("outbox-relay")
    asyncio.run(main(Settings()))
