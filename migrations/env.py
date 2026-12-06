"""Alembic environment (async, asyncpg). One migration history for all contexts' schemas."""

import asyncio
import os

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from flashsale.inventory.adapters.tables import metadata as inventory_metadata

target_metadata = [inventory_metadata]


def _url() -> str:
    url = context.config.get_main_option("sqlalchemy.url") or os.environ.get(
        "FLASHSALE_DATABASE_URL"
    )
    if not url:
        raise RuntimeError("set FLASHSALE_DATABASE_URL")
    return url


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, include_schemas=True)
    with context.begin_transaction():
        context.run_migrations()


async def _run_online() -> None:
    engine = create_async_engine(_url())
    async with engine.connect() as conn:
        await conn.run_sync(_run)
        await conn.commit()
    await engine.dispose()


if context.is_offline_mode():
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(_run_online())
