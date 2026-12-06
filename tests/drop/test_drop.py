"""Drop and Merchant: validation rules, tenancy, state changes, and the events they emit."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.drop.adapters.postgres import PostgresDropStore
from flashsale.drop.application.facade import (
    DropConfig,
    DropFacade,
    DropState,
    InvalidDrop,
    UnknownDrop,
)
from flashsale.merchant.adapters.postgres import PostgresMerchantStore
from flashsale.merchant.application.facade import MerchantFacade
from flashsale.shared.clock import FakeClock

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def config(**overrides: object) -> DropConfig:
    base: dict[str, object] = {
        "name": "Sneaker",
        "total_units": 100,
        "starts_at": NOW + timedelta(hours=1),
        "unit_price_minor": 1_299_900,
    }
    return DropConfig(**(base | overrides))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"total_units": 0}, "total_units"),
        ({"starts_at": NOW}, "future"),
        ({"starts_at": datetime(2026, 2, 1)}, "timezone"),
        ({"details_minutes": 1}, "details_minutes"),
        ({"payment_minutes": 11}, "payment_minutes"),
        ({"max_units_per_order": 3, "max_units_per_buyer": 2}, ">= max_units_per_order"),
        ({"release_rate_per_s": 0}, "release_rate"),
        ({"name": " "}, "name"),
        ({"unit_price_minor": 0}, "unit_price_minor"),
        ({"currency": "XYZ"}, "currency"),
    ],
)
def test_invalid_configs_are_rejected(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(InvalidDrop, match=message):
        config(**overrides).validate(NOW)


def test_buyer_limit_defaults_to_order_limit() -> None:
    assert config(max_units_per_order=3).buyer_limit == 3


@pytest.mark.integration
async def test_lifecycle_tenancy_and_events(clean_db: AsyncEngine) -> None:
    merchants = MerchantFacade(PostgresMerchantStore(clean_db))
    a, b = await merchants.register("A"), await merchants.register("B")
    assert await merchants.authenticate(a.api_key) == a.merchant_id
    assert await merchants.authenticate("fsk_wrong") is None

    drops = DropFacade(PostgresDropStore(clean_db), FakeClock(NOW))
    drop = await drops.create(a.merchant_id, config())
    assert drop.state is DropState.DRAFT
    with pytest.raises(UnknownDrop):  # B can't see or touch A's drop
        await drops.schedule(b.merchant_id, drop.drop_id)

    scheduled = await drops.schedule(a.merchant_id, drop.drop_id)
    assert scheduled.state is DropState.SCHEDULED
    assert await drops.schedule(a.merchant_id, drop.drop_id) == scheduled  # idempotent, no event
    paused = await drops.update_release(a.merchant_id, drop.drop_id, 250, True)
    assert (paused.config.release_rate_per_s, paused.paused) == (250, True)
    with pytest.raises(InvalidDrop):
        await drops.update_release(a.merchant_id, drop.drop_id, 0, None)

    async with clean_db.connect() as conn:
        topics = (
            (await conn.execute(text("SELECT topic FROM platform.outbox ORDER BY created_at")))
            .scalars()
            .all()
        )
    assert topics == [
        "merchant.registered",
        "merchant.registered",
        "drop.scheduled",
        "drop.updated",
    ]


@pytest.mark.integration
async def test_schedule_rechecks_start_time(clean_db: AsyncEngine) -> None:
    merchants = MerchantFacade(PostgresMerchantStore(clean_db))
    m = await merchants.register("A")
    clock = FakeClock(NOW)
    drops = DropFacade(PostgresDropStore(clean_db), clock)
    drop = await drops.create(m.merchant_id, config())
    clock.advance(timedelta(hours=2))  # the start time passed while it sat in draft
    with pytest.raises(InvalidDrop, match="future"):
        await drops.schedule(m.merchant_id, drop.drop_id)
