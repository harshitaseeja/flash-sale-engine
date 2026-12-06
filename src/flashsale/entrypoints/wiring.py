"""Builds adapters for process roles that use Postgres. Wiring only (ADR-0006 rule 3)."""

import contextlib
from uuid import UUID

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import AdmissionFacade
from flashsale.admission.domain.policy import StockView
from flashsale.checkout.adapters.postgres import PostgresReservationStore
from flashsale.checkout.application.facade import CheckoutFacade
from flashsale.drop.adapters.postgres import PostgresDropStore
from flashsale.drop.application.facade import DropFacade
from flashsale.entrypoints.settings import Settings
from flashsale.inventory.adapters.postgres_guarded import GuardedPostgresLedger
from flashsale.inventory.adapters.postgres_read_decide_write import Control, ReadDecideWriteLedger
from flashsale.inventory.adapters.postgres_sharded import ShardedPostgresLedger
from flashsale.inventory.adapters.postgres_units import UnitPoolPostgresLedger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.inventory.application.ports import PoolAlreadyExists, StockLedger
from flashsale.payments.adapters.http_gateway import HttpPaymentGateway
from flashsale.shared.clock import Clock


def build_ledger(engine: AsyncEngine, adapter: str, shards: int = 16) -> StockLedger:
    if adapter == "sharded":
        return ShardedPostgresLedger(engine, shards=shards)
    if adapter == "guarded":
        return GuardedPostgresLedger(engine)
    if adapter == "units":
        return UnitPoolPostgresLedger(engine)
    return ReadDecideWriteLedger(engine, Control(adapter))


class InventoryStockSource:
    """Adapts Inventory's facade to Admission's StockSource port, so neither context imports
    the other: the entrypoint is the only place that knows both (ADR-0005)."""

    def __init__(self, inventory: InventoryFacade) -> None:
        self._inventory = inventory

    async def stock(self, drop_id: UUID) -> StockView | None:
        snap = await self._inventory.ledger.snapshot(drop_id)
        return None if snap is None else StockView(snap.available, snap.held, snap.sold)


async def create_pool_on_schedule(inventory: InventoryFacade, event: dict[str, object]) -> None:
    """`drop.scheduled` -> Inventory creates the pool. Idempotent (at-least-once delivery)."""
    with contextlib.suppress(PoolAlreadyExists):
        await inventory.create_pool(UUID(str(event["drop_id"])), int(str(event["total_units"])))


def build_checkout(
    engine: AsyncEngine,
    settings: Settings,
    redis: Redis,
    gateway_http: httpx.AsyncClient,
    clock: Clock,
) -> CheckoutFacade:
    """Checkout orchestrates four other contexts; this is the one place that knows all of them."""
    inventory = InventoryFacade(
        build_ledger(engine, settings.inventory_adapter, settings.inventory_shards)
    )
    admission = AdmissionFacade(RedisQueueStore(redis), clock, settings.platform_secret_bytes)
    return CheckoutFacade(
        store=PostgresReservationStore(engine),
        inventory=inventory,
        admission=admission,
        drops=DropFacade(PostgresDropStore(engine), clock),
        payments=HttpPaymentGateway(gateway_http, settings.payment_timeout_s),
        clock=clock,
    )
