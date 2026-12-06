"""The `sweeper` process role (ADR-0005): the backstops, on a timer.

- Checkout: drive every reservation that's due (deadlines, unknown outcomes, unfinished
  compensations, stuck CAPTURING) to where it should be (ADR-0015 section 2).
- Inventory: expire holds whose lease has run out (ADR-0010): the backstop under the backstop.

Run:  uv run python -m flashsale.entrypoints.sweeper

Several sweepers can run at once safely: expiry is a guarded statement per drop, so two
sweepers racing on the same drop expire each hold exactly once.
"""

import asyncio

import httpx
from sqlalchemy.ext.asyncio import create_async_engine

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.edge.observability import setup_logging
from flashsale.entrypoints.loop import run_forever
from flashsale.entrypoints.settings import Settings
from flashsale.entrypoints.wiring import build_checkout, build_ledger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.inventory.application.sweeper import sweep_once
from flashsale.shared.clock import SystemClock


async def main(settings: Settings, interval_s: float = 1.0) -> None:
    engine = create_async_engine(
        settings.database_url, pool_size=4, max_overflow=0, pool_pre_ping=True
    )
    redis = make_redis(settings.redis_url, 10)
    gateway_http = httpx.AsyncClient(base_url=settings.payment_gateway_url)
    inventory = InventoryFacade(
        build_ledger(engine, settings.inventory_adapter, settings.inventory_shards)
    )
    checkout = build_checkout(engine, settings, redis, gateway_http, SystemClock())

    async def one_pass() -> None:
        await checkout.sweep_once()
        await sweep_once(inventory)

    try:
        await run_forever("sweeper", one_pass, interval_s, metrics_port=9105)
    finally:
        await gateway_http.aclose()
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    setup_logging("sweeper")
    asyncio.run(main(Settings()))
