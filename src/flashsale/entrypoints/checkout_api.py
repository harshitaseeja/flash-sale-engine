"""The checkout-api process role (ADR-0005).

Wiring only: settings -> engine -> adapter -> facade -> HTTP.

Run:  uv run uvicorn flashsale.entrypoints.checkout_api:app --workers 4
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from flashsale.inventory.adapters import http as inventory_http
from flashsale.inventory.adapters.postgres_guarded import GuardedPostgresLedger
from flashsale.inventory.adapters.postgres_read_decide_write import Control, ReadDecideWriteLedger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.inventory.application.ports import StockLedger
from flashsale.shared.clock import Clock, SystemClock


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FLASHSALE_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale"
    db_pool_size: int = 20
    # "guarded" (the M1 default), or a read-decide-write Control: none (M0's naive adapter),
    # row_locks, repeatable_read, serializable. Swappable so M1 can measure each one.
    inventory_adapter: str = "guarded"


def build_ledger(engine: AsyncEngine, adapter: str) -> StockLedger:
    if adapter == "guarded":
        return GuardedPostgresLedger(engine)
    return ReadDecideWriteLedger(engine, Control(adapter))


def create_app(
    settings: Settings | None = None,
    ledger: StockLedger | None = None,
    clock: Clock | None = None,
) -> FastAPI:
    """Pass `ledger` to run against something other than Postgres (e.g. the in-memory ledger)."""
    settings = settings or Settings()
    clock = clock or SystemClock()
    engine = None
    if ledger is None:
        engine = create_async_engine(
            settings.database_url, pool_size=settings.db_pool_size, max_overflow=0
        )
        ledger = build_ledger(engine, settings.inventory_adapter)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if engine is not None:
            await engine.dispose()

    app = FastAPI(title="flashsale checkout-api", lifespan=lifespan)
    inventory_http.install(app, InventoryFacade(ledger), clock)
    return app


def __getattr__(name: str) -> FastAPI:
    # `uvicorn ...checkout_api:app` builds the app lazily, so importing this module (tests,
    # import-linter) never opens a database pool.
    if name == "app":
        return create_app()
    raise AttributeError(name)
