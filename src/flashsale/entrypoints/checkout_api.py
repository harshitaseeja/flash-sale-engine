"""The checkout-api process role (ADR-0005). Wiring only.

It serves the buyer's checkout journey (Checkout), merchant endpoints (Merchant, Drop), and
Inventory's HTTP adapter (used by load tests and experiments).

Run:  uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import sqlalchemy.exc
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.checkout.adapters import http as checkout_http
from flashsale.drop.adapters import http as drop_http
from flashsale.drop.adapters.postgres import PostgresDropStore
from flashsale.drop.application.facade import DropFacade
from flashsale.edge import guard as edge
from flashsale.edge.guard import Guard
from flashsale.edge.observability import instrument, watch_loop_lag
from flashsale.edge.ratelimit import RateLimiter
from flashsale.entrypoints.settings import Settings
from flashsale.entrypoints.wiring import build_checkout, build_ledger
from flashsale.inventory.adapters import http as inventory_http
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.inventory.application.ports import StockLedger
from flashsale.merchant.adapters import http as merchant_http
from flashsale.merchant.adapters.postgres import PostgresMerchantStore
from flashsale.merchant.adapters.webhooks import HttpWebhookSender, PostgresWebhookStore
from flashsale.merchant.application.facade import MerchantFacade
from flashsale.merchant.application.webhooks import WebhookFacade
from flashsale.shared.clock import Clock, SystemClock

__all__ = ["Settings", "build_ledger", "create_app"]


async def warm_pool(engine: AsyncEngine, size: int) -> None:
    """Open the pool's connections at startup, not during the first burst of buyers: the drop's
    opening second is the worst moment to pay for connecting (decision log D-035)."""

    async def one() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            await asyncio.sleep(0.05)  # hold it so the next task opens a different connection

    await asyncio.gather(*(one() for _ in range(size)), return_exceptions=True)


def create_app(
    settings: Settings | None = None,
    ledger: StockLedger | None = None,
    clock: Clock | None = None,
    gateway_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Pass `ledger` to run Inventory against something other than Postgres (e.g. in memory).
    Merchant and Drop always use Postgres, so they're only mounted when no ledger is injected."""
    settings = settings or Settings()
    clock = clock or SystemClock()
    engine = None
    if ledger is None:
        engine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=0,
            pool_pre_ping=settings.db_pool_pre_ping,
        )
        ledger = build_ledger(engine, settings.inventory_adapter, settings.inventory_shards)

    redis = make_redis(settings.redis_url, settings.redis_max_connections)
    gateway_http = httpx.AsyncClient(
        base_url=settings.payment_gateway_url, transport=gateway_transport
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        lag = asyncio.create_task(watch_loop_lag("checkout-api"))
        if engine is not None:
            await warm_pool(engine, settings.db_pool_size)
        yield
        lag.cancel()
        await gateway_http.aclose()
        await redis.aclose()
        if engine is not None:
            await engine.dispose()

    app = FastAPI(title="flashsale checkout-api", lifespan=lifespan)
    guard = Guard(
        RateLimiter(redis),
        trust_forwarded_for=settings.trust_forwarded_for,
        enabled=settings.rate_limits_enabled,
    )
    edge.install(
        app,
        settings.checkout_max_in_flight,
        (*edge.DEPENDENCY_ERRORS, sqlalchemy.exc.OperationalError, sqlalchemy.exc.InterfaceError),
    )
    instrument(app, "checkout-api")
    inventory_http.install(app, InventoryFacade(ledger), clock)
    if engine is not None:
        merchants = MerchantFacade(PostgresMerchantStore(engine))
        merchant_http.install(app, merchants)
        merchant = merchant_http.merchant_auth(merchants)
        drop_http.install(app, DropFacade(PostgresDropStore(engine), clock), merchant)
        webhooks = WebhookFacade(
            PostgresWebhookStore(engine), HttpWebhookSender(gateway_http), clock
        )
        merchant_http.install_webhooks(app, webhooks, merchant)
        checkout = build_checkout(engine, settings, redis, gateway_http, clock)
        checkout_http.install(app, checkout, settings.platform_secret_bytes, guard)
    return app


def __getattr__(name: str) -> FastAPI:
    # `uvicorn ...checkout_api:app` builds the app lazily, so importing this module (tests,
    # import-linter) never opens a database pool.
    if name == "app":
        return create_app()
    raise AttributeError(name)
