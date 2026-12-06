"""The outbox: delivered only if the writer commits, at least once, with backoff on failure."""

from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.platform.outbox import OutboxRelay, enqueue

pytestmark = pytest.mark.integration


@pytest.fixture
async def clean_outbox(engine: AsyncEngine) -> AsyncEngine:
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE platform.outbox"))
    return engine


async def test_event_is_delivered_only_if_the_writer_commits(clean_outbox: AsyncEngine) -> None:
    seen: list[dict[str, Any]] = []

    async def handler(p: dict[str, Any]) -> None:
        seen.append(p)

    relay = OutboxRelay(clean_outbox, {"t": [handler]})
    async with clean_outbox.connect() as conn:
        tx = await conn.begin()
        await enqueue(conn, "t", {"n": 1})
        await tx.rollback()  # the business change failed: its event must vanish with it
    async with clean_outbox.begin() as conn:
        await enqueue(conn, "t", {"n": 2})

    report = await relay.deliver_batch()
    assert (report.delivered, report.failed) == (1, 0)
    assert seen == [{"n": 2}]
    assert await relay.pending() == 0


async def test_failing_handler_backs_off_and_keeps_the_event(clean_outbox: AsyncEngine) -> None:
    calls = 0

    async def flaky(_: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("downstream is down")

    relay = OutboxRelay(clean_outbox, {"t": [flaky]})
    async with clean_outbox.begin() as conn:
        await enqueue(conn, "t", {"n": 1})
    assert (await relay.deliver_batch()).failed == 1
    assert (await relay.deliver_batch()).failed == 0  # backed off: not due yet
    assert calls == 1
    async with clean_outbox.connect() as conn:
        attempts, err = (
            await conn.execute(text("SELECT attempts, last_error FROM platform.outbox"))
        ).one()
    assert attempts == 1 and "downstream is down" in err


async def test_two_relays_never_deliver_the_same_event_at_once(clean_outbox: AsyncEngine) -> None:
    import asyncio

    seen: list[int] = []

    async def handler(p: dict[str, Any]) -> None:
        seen.append(p["n"])

    async with clean_outbox.begin() as conn:
        for n in range(50):
            await enqueue(conn, "t", {"n": n})
    a, b = OutboxRelay(clean_outbox, {"t": [handler]}), OutboxRelay(clean_outbox, {"t": [handler]})
    await asyncio.gather(a.deliver_batch(30), b.deliver_batch(30))
    await a.deliver_batch(30)
    assert sorted(seen) == list(range(50))  # each exactly once in the happy path
