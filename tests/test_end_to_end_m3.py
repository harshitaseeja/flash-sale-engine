"""M3 end to end, in process, with the real wiring: merchant registers → drop scheduled → events
relayed (stock pool created, queue opened) → buyers join the pre-queue → T0 shuffle → admission in
turn → stock sells out → admission stops and says so. Real Postgres, real Redis, one fake clock."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import AdmissionFacade
from flashsale.admission.application.ticker import Ticker
from flashsale.entrypoints import admission_api, checkout_api
from flashsale.entrypoints.outbox_relay import handlers
from flashsale.entrypoints.settings import Settings
from flashsale.entrypoints.wiring import InventoryStockSource, build_ledger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.platform.outbox import OutboxRelay
from flashsale.shared.clock import FakeClock
from flashsale.shared.signed import sign

pytestmark = pytest.mark.integration

# Start at the real time: Inventory checks leases against Postgres's own clock (ADR-0007 §8).
NOW = datetime.now(UTC).replace(microsecond=0)


class Clock:
    """A fake clock shared by every component; time moves only when the test says so."""

    def __init__(self) -> None:
        self.fake = FakeClock(NOW)

    def now(self) -> datetime:
        return self.fake.now()


@pytest.fixture
async def system(
    clean_db: AsyncEngine, redis: Redis, pg_url: str, redis_url: str
) -> AsyncIterator[dict[str, object]]:
    clock = Clock()
    settings = Settings(database_url=pg_url, redis_url=redis_url, inventory_shards=4)
    checkout = checkout_api.create_app(settings, clock=clock)
    admission = admission_api.create_app(settings, clock=clock)
    inventory = InventoryFacade(build_ledger(clean_db, "sharded", 4))
    adm = AdmissionFacade(RedisQueueStore(redis), clock, settings.platform_secret_bytes)
    relay = OutboxRelay(clean_db, handlers(inventory, adm))
    ticks = {"t": 0.0}
    ticker = Ticker(
        RedisQueueStore(redis), InventoryStockSource(inventory), clock, monotonic=lambda: ticks["t"]
    )
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(checkout), base_url="http://c") as c,
        httpx.AsyncClient(transport=httpx.ASGITransport(admission), base_url="http://a") as a,
    ):
        yield {"c": c, "a": a, "relay": relay, "ticker": ticker, "ticks": ticks, "clock": clock}


async def test_drop_to_admission(system: dict[str, object]) -> None:
    c, a = system["c"], system["a"]
    relay, ticker, ticks, clock = (
        system["relay"],
        system["ticker"],
        system["ticks"],
        system["clock"],
    )
    assert isinstance(c, httpx.AsyncClient) and isinstance(a, httpx.AsyncClient)
    assert isinstance(relay, OutboxRelay) and isinstance(ticker, Ticker)
    assert isinstance(ticks, dict) and isinstance(clock, Clock)

    async def tick(seconds: float) -> None:
        ticks["t"] += seconds
        await ticker.tick_once()

    m = (await c.post("/merchants", json={"name": "Kicks"})).json()
    key = {"X-Merchant-Key": m["api_key"]}
    starts = NOW + timedelta(minutes=10)
    drop = (
        await c.post(
            "/merchant/drops",
            headers=key,
            json={
                "name": "AJ1",
                "total_units": 3,
                "starts_at": starts.isoformat(),
                "unit_price_minor": 999_00,
                "release_rate_per_s": 50,
                "pow_bits": 0,
            },
        )
    ).json()
    d = drop["drop_id"]
    assert (await c.post(f"/merchant/drops/{d}/schedule", headers=key)).status_code == 200
    assert (await relay.deliver_batch()).delivered == 2  # merchant.registered, drop.scheduled
    assert (await c.get(f"/drops/{d}/stock")).json()["available"] == 3  # Inventory pool exists

    def buyer_token(ref: str) -> str:
        exp = int(clock.now().timestamp()) + 600
        return sign(
            {"m": m["merchant_id"], "b": ref, "exp": exp}, bytes.fromhex(m["buyer_token_secret"])
        )

    buyers = [f"buyer-{i}" for i in range(10)]
    for ref in buyers:  # all early: pre-queue
        r = await a.post(f"/a/drops/{d}/join", json={"buyer_token": buyer_token(ref)})
        assert r.status_code == 202 and r.json()["status"] == "prequeue"

    clock.fake.advance(timedelta(minutes=10))  # T0
    await tick(0.1)  # the shuffle
    tickets = {}
    for ref in buyers:
        r = (await a.post(f"/a/drops/{d}/join", json={"buyer_token": buyer_token(ref)})).json()
        tickets[ref] = (r["position"], r["ticket"])
    assert sorted(p for p, _ in tickets.values()) == list(range(1, 11))

    await tick(1.0)  # 50/s for 1 s, but only 3 units exist
    serving = await a.get(f"/a/drops/{d}/serving")
    assert serving.headers["cache-control"] == "public, max-age=1, stale-while-revalidate=2"
    assert serving.json()["serving"] == 3 and serving.json()["state"] == "open"

    first = [t for p, t in tickets.values() if p <= 3]
    rest = [t for p, t in tickets.values() if p > 3]
    assert (await a.post(f"/a/drops/{d}/admit", json={"ticket": rest[0]})).status_code == 409
    holds = []
    for t in first:
        grant = (await a.post(f"/a/drops/{d}/admit", json={"ticket": t})).json()
        assert grant["admission_token"]
        # In M4 Checkout does this with the admission token; here we hold through Inventory.
        h = str(uuid4())
        assert (await c.post(f"/drops/{d}/holds", json={"hold_id": h})).status_code == 201
        holds.append(h)
    await tick(1.0)
    status = (await a.get(f"/a/drops/{d}/serving")).json()
    assert (status["serving"], status["state"]) == (3, "open")  # held units may still come back

    for h in holds:  # the three buyers pay
        assert (await c.post(f"/holds/{h}/commit")).json() == {"result": "sold"}
    await tick(0.1)
    assert (await a.get(f"/a/drops/{d}/serving")).json()["state"] == "sold_out"
    late = await a.post(f"/a/drops/{d}/admit", json={"ticket": rest[0]})
    assert late.status_code == 410 and late.json() == {"error": "sold_out"}
