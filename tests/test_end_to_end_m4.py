"""M4 end to end over HTTP, through the composed apps: merchant + webhook endpoint → drop →
queue → admission → checkout → details → pay → confirmed → order.placed → signed webhook to the
merchant. Real Postgres and Redis, the mock gateway in process, one fake clock (started at the
real time because Inventory checks leases against Postgres's own clock)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import AdmissionFacade
from flashsale.admission.application.ticker import Ticker
from flashsale.admission.domain.pow import solve, subject_of
from flashsale.drop.adapters.postgres import PostgresDropStore
from flashsale.drop.application.facade import DropFacade
from flashsale.entrypoints import admission_api, checkout_api
from flashsale.entrypoints.outbox_relay import handlers
from flashsale.entrypoints.settings import Settings
from flashsale.entrypoints.wiring import InventoryStockSource, build_ledger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.merchant.adapters.webhooks import PostgresWebhookStore
from flashsale.merchant.application.webhooks import WebhookFacade, verify_signature
from flashsale.payments.adapters.mock_gateway_app import create_app as gateway_app
from flashsale.platform.outbox import OutboxRelay
from flashsale.shared.clock import FakeClock
from flashsale.shared.signed import sign

pytestmark = pytest.mark.integration


class Sender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes, dict[str, str]]] = []

    async def post(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        self.sent.append((url, body, headers))
        return 200


@pytest.fixture
async def system(
    clean_db: AsyncEngine, redis: Redis, pg_url: str, redis_url: str
) -> AsyncIterator[dict[str, Any]]:
    clock = FakeClock(datetime.now(UTC).replace(microsecond=0))
    settings = Settings(database_url=pg_url, redis_url=redis_url, inventory_shards=4)
    gateway = httpx.ASGITransport(gateway_app())
    checkout = checkout_api.create_app(settings, clock=clock, gateway_transport=gateway)
    admission = admission_api.create_app(settings, clock=clock)
    inventory = InventoryFacade(build_ledger(clean_db, "sharded", 4))
    adm = AdmissionFacade(RedisQueueStore(redis), clock, settings.platform_secret_bytes)
    sender = Sender()
    hooks = WebhookFacade(PostgresWebhookStore(clean_db), sender, clock)
    drops = DropFacade(PostgresDropStore(clean_db), clock)
    relay = OutboxRelay(clean_db, handlers(inventory, adm, drops, hooks))
    ticks = {"t": 0.0}
    ticker = Ticker(
        RedisQueueStore(redis), InventoryStockSource(inventory), clock, monotonic=lambda: ticks["t"]
    )
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(checkout), base_url="http://c") as c,
        httpx.AsyncClient(transport=httpx.ASGITransport(admission), base_url="http://a") as a,
    ):
        yield {
            "c": c,
            "a": a,
            "relay": relay,
            "ticker": ticker,
            "ticks": ticks,
            "clock": clock,
            "sender": sender,
        }


async def test_buyer_journey_to_signed_webhook(system: dict[str, Any]) -> None:
    c, a, relay, clock = system["c"], system["a"], system["relay"], system["clock"]

    async def tick(seconds: float) -> None:
        system["ticks"]["t"] += seconds
        await system["ticker"].tick_once()

    m = (await c.post("/merchants", json={"name": "Kicks"})).json()
    key = {"X-Merchant-Key": m["api_key"]}
    hook = (
        await c.post("/merchant/webhooks", headers=key, json={"url": "https://kicks.test/orders"})
    ).json()
    starts = clock.now() + timedelta(minutes=5)
    d = (
        await c.post(
            "/merchant/drops",
            headers=key,
            json={
                "name": "AJ1",
                "total_units": 2,
                "starts_at": starts.isoformat(),
                "unit_price_minor": 12_999_00,
                "release_rate_per_s": 10,
            },
        )
    ).json()["drop_id"]
    assert (await c.post(f"/merchant/drops/{d}/schedule", headers=key)).status_code == 200
    await relay.deliver_batch()

    exp = int(clock.now().timestamp()) + 600
    buyer_token = sign(
        {"m": m["merchant_id"], "b": "alice", "exp": exp}, bytes.fromhex(m["buyer_token_secret"])
    )
    challenge = (await a.get(f"/a/drops/{d}/challenge")).json()
    assert challenge["bits"] == 18  # proof-of-work is on by default (ADR-0017)
    no_work = await a.post(f"/a/drops/{d}/join", json={"buyer_token": buyer_token})
    assert no_work.status_code == 403
    nonce = solve(challenge["seed"], subject_of(buyer_token), challenge["bits"])
    join = {"buyer_token": buyer_token, "pow_nonce": nonce}
    assert (await a.post(f"/a/drops/{d}/join", json=join)).status_code == 202
    clock.advance(timedelta(minutes=5))
    await tick(0.1)  # T0 shuffle
    # Five minutes later the seed has rotated, so this join needs a fresh solve: proofs can't
    # be stockpiled before a drop (ADR-0017). The position itself is unchanged (join is idempotent).
    challenge = (await a.get(f"/a/drops/{d}/challenge")).json()
    nonce = solve(challenge["seed"], subject_of(buyer_token), challenge["bits"])
    join = {"buyer_token": buyer_token, "pow_nonce": nonce}
    ticket = (await a.post(f"/a/drops/{d}/join", json=join)).json()["ticket"]
    await tick(1.0)
    admission_token = (await a.post(f"/a/drops/{d}/admit", json={"ticket": ticket})).json()[
        "admission_token"
    ]

    started = await c.post(
        "/checkout",
        json={"admission_token": admission_token, "qty": 1, "idempotency_key": "alice-start-1"},
    )
    assert started.status_code == 201, started.text
    rid = started.json()["reservation"]["reservation_id"]
    session = {"X-Checkout-Session": started.json()["session_token"]}
    assert (
        await c.get(f"/reservations/{rid}", headers={"X-Checkout-Session": "forged.x"})
    ).status_code == 401
    await c.put(f"/reservations/{rid}/details", headers=session, json={"city": "Pune"})
    paid = await c.post(
        f"/reservations/{rid}/pay",
        headers=session,
        json={"method_token": "tok_card", "idempotency_key": "alice-pay-1"},
    )
    assert paid.json()["state"] == "confirmed" and paid.json()["amount_minor"] == 12_999_00

    await relay.deliver_batch()  # order.placed → one webhook.delivery per endpoint
    await relay.deliver_batch()  # the delivery itself
    [(url, body, headers)] = system["sender"].sent
    assert url == "https://kicks.test/orders"
    assert verify_signature(
        bytes.fromhex(hook["secret"]),
        headers["Flashsale-Signature"],
        body,
        int(clock.now().timestamp()),
    )
    assert rid.encode() in body
