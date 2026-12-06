"""HTTP adapter tests, wired to the in-memory ledger (fast, no Docker)."""

from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from flashsale.entrypoints.checkout_api import create_app
from flashsale.inventory.adapters.memory import InMemoryLedger
from flashsale.shared.clock import FakeClock


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def client(clock: FakeClock) -> AsyncIterator[AsyncClient]:
    app = create_app(ledger=InMemoryLedger(clock), clock=clock)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_hold_until_sold_out(client: AsyncClient) -> None:
    drop = uuid4()
    assert (await client.post(f"/drops/{drop}/stock", json={"total": 2})).status_code == 201

    first = await client.post(f"/drops/{drop}/holds", json={"hold_id": str(uuid4()), "qty": 2})
    assert first.status_code == 201
    second = await client.post(f"/drops/{drop}/holds", json={"hold_id": str(uuid4())})
    assert second.status_code == 409
    assert second.json() == {"result": "sold_out", "remaining": 0}

    audit = (await client.get(f"/drops/{drop}/stock/audit")).json()
    assert audit["problems"] == []
    assert audit["counters"] == {"total": 2, "available": 0, "held": 2, "sold": 0}


async def test_hold_lifecycle(client: AsyncClient, clock: FakeClock) -> None:
    drop, h = uuid4(), uuid4()
    await client.post(f"/drops/{drop}/stock", json={"total": 5})
    await client.post(f"/drops/{drop}/holds", json={"hold_id": str(h), "lease_seconds": 60})

    assert (await client.post(f"/holds/{h}/commit")).json() == {"result": "sold"}
    assert (await client.post(f"/holds/{h}/revert")).json() == {"result": "reverted"}

    late = uuid4()
    await client.post(f"/drops/{drop}/holds", json={"hold_id": str(late), "lease_seconds": 60})
    clock.advance(timedelta(seconds=61))
    assert (await client.post(f"/holds/{late}/commit")).json() == {"result": "refused"}
    assert (await client.post(f"/drops/{drop}/expire")).json() == {"expired": 1}
    assert (await client.get(f"/drops/{drop}/stock")).json()["available"] == 5


async def test_errors_map_to_http_codes(client: AsyncClient) -> None:
    drop = uuid4()
    assert (await client.get(f"/drops/{drop}/stock")).status_code == 404
    await client.post(f"/drops/{drop}/stock", json={"total": 1})
    assert (await client.post(f"/drops/{drop}/stock", json={"total": 1})).status_code == 409
    bad = await client.post(f"/drops/{drop}/holds", json={"hold_id": str(uuid4()), "qty": 0})
    assert bad.status_code == 422
