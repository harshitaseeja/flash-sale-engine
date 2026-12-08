"""Shared fixtures. Integration tests run against a real Postgres 18 in a throwaway container,
because concurrency bugs don't show up against mocks or SQLite (ADR-0007 §10)."""

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from flashsale.admission.adapters.redis_client import make_redis

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    # M8 soak: run against an existing database (e.g. the primary with an emulated-latency
    # synchronous standby) instead of a fresh container. Migrated to head first.
    if existing := os.environ.get("FLASHSALE_TEST_PG_URL"):
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("sqlalchemy.url", existing)
        command.upgrade(cfg, "head")
        yield existing
        return
    container = PostgresContainer(
        "postgres:18", username="test", password="test", dbname="test"
    ).with_command("postgres -c max_connections=200")
    with container as pg:
        host, port = pg.get_container_host_ip(), pg.get_exposed_port(5432)
        url = f"postgresql+asyncpg://test:test@{host}:{port}/test"
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")  # sync fixture: no event loop is running here
        yield url


@pytest.fixture(scope="session")
async def engine(pg_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(pg_url, pool_size=60, max_overflow=0)
    yield eng
    await eng.dispose()


async def truncate_inventory(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE inventory.hold_allocations, inventory.stock_units,"
                " inventory.stock_shards, inventory.holds, inventory.stock_pools"
            )
        )


async def truncate_all(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE platform.outbox, merchant.webhook_events, merchant.webhook_endpoints,"
                " merchant.merchants, drop.drops, checkout.reservations,"
                " inventory.hold_allocations, inventory.stock_units, inventory.stock_shards,"
                " inventory.holds, inventory.stock_pools"
            )
        )


@pytest.fixture
async def clean_db(engine: AsyncEngine) -> AsyncEngine:
    await truncate_all(engine)
    return engine


@pytest.fixture
async def clean_engine(engine: AsyncEngine) -> AsyncEngine:
    await truncate_inventory(engine)
    return engine


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:8") as r:
        yield f"redis://{r.get_container_host_ip()}:{r.get_exposed_port(6379)}/0"


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = make_redis(redis_url)
    await client.flushdb()
    yield client
    await client.aclose()
