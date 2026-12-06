"""Shared fixtures. Integration tests run against a real Postgres 18 in a throwaway container,
because concurrency bugs don't show up against mocks or SQLite (ADR-0007 §10)."""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.community.postgres import PostgresContainer

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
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
        await conn.execute(text("TRUNCATE inventory.holds, inventory.stock_pools"))


@pytest.fixture
async def clean_engine(engine: AsyncEngine) -> AsyncEngine:
    await truncate_inventory(engine)
    return engine
