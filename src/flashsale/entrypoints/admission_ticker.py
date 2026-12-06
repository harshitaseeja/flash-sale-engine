"""The admission-ticker process role (ADR-0005, ADR-0014): drives every drop's serving counter.

It's the one place Admission meets Inventory: the entrypoint adapts Inventory's facade into
Admission's StockSource port, so neither context imports the other.

Run:  uv run python -m flashsale.entrypoints.admission_ticker   (run 2+ for failover)
"""

import asyncio

from prometheus_client import Gauge
from sqlalchemy.ext.asyncio import create_async_engine

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.ticker import Ticker
from flashsale.admission.domain.policy import AdmissionState
from flashsale.edge.observability import setup_logging
from flashsale.entrypoints.loop import run_forever
from flashsale.entrypoints.settings import Settings
from flashsale.entrypoints.wiring import InventoryStockSource, build_ledger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.shared.clock import SystemClock

SERVING = Gauge("flashsale_admission_serving", "Turns given out", ["drop"])
OUTSTANDING = Gauge("flashsale_admission_outstanding", "Open invitations + admissions", ["drop"])
STATE = Gauge("flashsale_admission_state", "1 for the drop's current state", ["drop", "state"])


async def main(settings: Settings, interval_s: float = 0.1, metrics_port: int = 9107) -> None:
    engine = create_async_engine(
        settings.database_url, pool_size=2, max_overflow=0, pool_pre_ping=True
    )
    redis = make_redis(settings.redis_url, 10)
    inventory = InventoryFacade(
        build_ledger(engine, settings.inventory_adapter, settings.inventory_shards)
    )
    ticker = Ticker(RedisQueueStore(redis), InventoryStockSource(inventory), SystemClock())
    try:
        store = RedisQueueStore(redis)

        async def one_pass() -> None:
            await ticker.tick_once()
            now_ms = int(SystemClock().now().timestamp() * 1000)
            for drop_id in await store.active_drops():
                if (c := await store.counter(drop_id)) is not None:
                    SERVING.labels(str(drop_id)).set(c.serving)
                    for state in AdmissionState:
                        STATE.labels(str(drop_id), state.value).set(int(c.state is state))
                OUTSTANDING.labels(str(drop_id)).set(await store.outstanding(drop_id, now_ms))

        await run_forever("admission-ticker", one_pass, interval_s, metrics_port=metrics_port)
    finally:
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    setup_logging("admission-ticker")
    asyncio.run(main(Settings()))
