"""Shared fixture for Checkout tests: a shop with real Postgres and Redis, the in-process mock
gateway, one fake clock for Checkout AND Inventory, and fault injection on both sides."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import AdmissionFacade
from flashsale.checkout.adapters.postgres import PostgresReservationStore
from flashsale.checkout.application.facade import (
    CheckoutFacade,
)
from flashsale.drop.adapters.postgres import PostgresDropStore
from flashsale.drop.application.facade import DropConfig, DropFacade
from flashsale.inventory.adapters.postgres_sharded import ShardedPostgresLedger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.payments.adapters.http_gateway import HttpPaymentGateway
from flashsale.payments.adapters.mock_gateway_app import create_app as gateway_app
from flashsale.shared.clock import FakeClock
from flashsale.shared.signed import sign
from tests.support.faults import FaultyGateway, FaultyLedger

PLATFORM = b"p" * 32
X, Y = 5, 5  # minutes


@dataclass
class Shop:
    checkout: CheckoutFacade
    inventory: InventoryFacade
    clock: FakeClock
    drop_id: UUID
    gateway: httpx.AsyncClient
    engine: AsyncEngine
    faults: FaultyGateway
    ledger_faults: FaultyLedger

    def admission_token(self, buyer: UUID, max_units: int = 2) -> str:
        exp = int(self.clock.now().timestamp()) + 120
        return sign({"d": str(self.drop_id), "b": str(buyer), "u": max_units, "exp": exp}, PLATFORM)

    async def start(self, buyer: UUID, qty: int = 1, key: str | None = None) -> Any:
        return await self.checkout.start(self.admission_token(buyer), qty, key or f"k-{uuid4()}")

    async def stock(self) -> tuple[int, int, int]:
        s = await self.inventory.snapshot(self.drop_id)
        return s.available, s.held, s.sold

    async def payments(self) -> list[dict[str, Any]]:
        return (await self.gateway.get("/v1/payments")).json()  # type: ignore[no-any-return]

    async def orders(self) -> int:
        async with self.engine.connect() as conn:
            return int(
                await conn.scalar(
                    text("SELECT count(*) FROM platform.outbox WHERE topic = 'order.placed'")
                )
            )


@pytest.fixture
async def shop(clean_db: AsyncEngine, redis: Redis) -> AsyncIterator[Shop]:
    async with clean_db.begin() as conn:
        await conn.execute(text("TRUNCATE checkout.reservations"))
    clock = FakeClock(datetime.now(UTC).replace(microsecond=0))
    ledger_faults = FaultyLedger(ShardedPostgresLedger(clean_db, clock, shards=2))
    inventory = InventoryFacade(ledger_faults)
    drops = DropFacade(PostgresDropStore(clean_db), clock)
    drop = await drops.create(
        uuid4(),
        DropConfig(
            name="Phone",
            total_units=3,
            starts_at=clock.now() + timedelta(minutes=1),
            unit_price_minor=50_000_00,
            max_units_per_order=2,
            max_units_per_buyer=2,
            details_minutes=X,
            payment_minutes=Y,
        ),
    )
    await inventory.create_pool(drop.drop_id, 3)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(gateway_app()), base_url="http://gw"
    ) as gw:
        faults = FaultyGateway(HttpPaymentGateway(gw, timeout_s=0.3))
        checkout = CheckoutFacade(
            store=PostgresReservationStore(clean_db),
            inventory=inventory,
            admission=AdmissionFacade(RedisQueueStore(redis), clock, PLATFORM),
            drops=drops,
            payments=faults,
            clock=clock,
        )
        shop = Shop(checkout, inventory, clock, drop.drop_id, gw, clean_db, faults, ledger_faults)
        yield shop
        # Whatever the test did, once the saga settles both contexts must agree (ADR-0010 s4).
        shop.faults.unknown, shop.faults.crash = set(), set()
        ledger_faults.crash, ledger_faults.crash_after = set(), set()
        await checkout.sweep_once()
        assert await checkout.reconcile(drop.drop_id) == []
