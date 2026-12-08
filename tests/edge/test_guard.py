"""The edge in the composed admission-api: proof-of-work required, per-buyer and per-IP limits
answered 429 with Retry-After, X-Forwarded-For only when trusted, and failing open."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis

from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.ports import DropSettings
from flashsale.admission.domain.pow import solve, subject_of
from flashsale.edge.guard import DEFAULT_RULES, Guard
from flashsale.edge.ratelimit import Limit
from flashsale.entrypoints import admission_api
from flashsale.entrypoints.settings import Settings
from flashsale.shared.clock import FakeClock
from flashsale.shared.signed import sign

pytestmark = pytest.mark.integration
SECRET = b"m" * 32


async def open_drop(redis: Redis, bits: int) -> tuple[str, str]:
    merchant, drop = uuid4(), uuid4()
    store = RedisQueueStore(redis)
    await store.register_merchant(merchant, SECRET)
    starts = int((datetime.now(UTC) + timedelta(hours=1)).timestamp() * 1000)
    await store.open_drop(DropSettings(drop, merchant, starts, 10, 1, 10, False, bits))
    return str(merchant), str(drop)


def token(merchant: str, ref: str) -> str:
    exp = int(datetime.now(UTC).timestamp()) + 600
    return sign({"m": merchant, "b": ref, "exp": exp}, SECRET)


@pytest.fixture
async def api(redis_url: str, redis: Redis) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(redis_url=redis_url, trusted_proxy_hops=1)
    app = admission_api.create_app(settings, clock=FakeClock(datetime.now(UTC)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://a") as c:
        yield c


async def test_proof_of_work_is_required_and_bound_to_the_buyer(api: Any, redis: Redis) -> None:
    m, d = await open_drop(redis, bits=12)
    alice, bob = token(m, "alice"), token(m, "bob")
    ch = (await api.get(f"/a/drops/{d}/challenge")).json()
    assert ch["bits"] == 12
    assert (await api.post(f"/a/drops/{d}/join", json={"buyer_token": alice})).status_code == 403
    nonce = solve(ch["seed"], subject_of(alice), 12)
    ok = await api.post(f"/a/drops/{d}/join", json={"buyer_token": alice, "pow_nonce": nonce})
    assert ok.status_code == 202  # pre-queue
    stolen = await api.post(f"/a/drops/{d}/join", json={"buyer_token": bob, "pow_nonce": nonce})
    assert stolen.status_code == 403  # alice's work can't admit bob


async def test_per_buyer_limit_answers_429_with_retry_after(api: Any, redis: Redis) -> None:
    m, d = await open_drop(redis, bits=0)
    t = token(m, "hammer")
    codes = [
        (
            await api.post(
                f"/a/drops/{d}/join",
                json={"buyer_token": t},
                headers={"X-Forwarded-For": f"10.0.0.{i}"},
            )
        ).status_code
        for i in range(DEFAULT_RULES["join_buyer"].burst + 3)
    ]
    assert codes.count(202) == DEFAULT_RULES["join_buyer"].burst  # different IPs don't help
    limited = await api.post(f"/a/drops/{d}/join", json={"buyer_token": t})
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1
    assert limited.json()["rule"] == "join_buyer"


async def test_ip_floor_applies_across_identities(api: Any, redis: Redis) -> None:
    m, d = await open_drop(redis, bits=0)
    burst = DEFAULT_RULES["join_ip"].burst
    ip = f"203.0.{uuid4().int % 250}.{uuid4().int % 250 + 1}"  # fresh: Redis outlives test runs
    codes = [
        (
            await api.post(
                f"/a/drops/{d}/join",
                json={"buyer_token": token(m, f"b{i}")},
                headers={"X-Forwarded-For": ip},
            )
        ).status_code
        for i in range(burst + 5)
    ]
    assert codes.count(429) == 5  # one IP, many identities: the floor catches the excess


async def test_limiter_failure_fails_open() -> None:
    class Broken:
        async def check(self, subject: str, limit: Limit) -> object:
            raise ConnectionError("redis down")

    guard = Guard(limiter=Broken())  # type: ignore[arg-type]
    await guard.limit("join_ip", "1.2.3.4")  # no exception: allowed, logged


async def test_kill_switch(redis: Redis) -> None:
    from flashsale.edge.ratelimit import RateLimiter

    guard = Guard(RateLimiter(redis), rules={"r": Limit(1, 60, 1)}, enabled=False)
    for _ in range(5):
        await guard.limit("r", "x")


async def test_dependency_outage_is_503_not_500() -> None:
    settings = Settings(redis_url="redis://127.0.0.1:1/0")  # nothing listens on port 1
    app = admission_api.create_app(settings, clock=FakeClock(datetime.now(UTC)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://a") as c:
        r = await c.get(f"/a/drops/{uuid4()}/serving")
    assert r.status_code == 503
    assert r.json() == {"error": "temporarily_unavailable"} and r.headers["Retry-After"] == "2"


def _request(xff: str | None, peer: str = "10.9.9.9") -> Any:
    from starlette.requests import Request

    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    return Request({"type": "http", "headers": headers, "client": (peer, 1234)})


@pytest.mark.parametrize(
    ("hops", "xff", "expected"),
    [
        (0, "6.6.6.6", "10.9.9.9"),  # no proxy trusted: the header is ignored entirely
        (1, "6.6.6.6, 1.2.3.4", "1.2.3.4"),  # one proxy appended the real client after the forgery
        (2, "6.6.6.6, 1.2.3.4, 52.0.0.1", "1.2.3.4"),  # CDN appended client, LB appended CDN
        (2, "1.2.3.4", "1.2.3.4"),  # skipped a proxy: furthest address seen
        (1, None, "10.9.9.9"),  # no header at all: the socket peer
    ],
)
def test_client_ip_counts_trusted_hops_from_the_right(
    hops: int, xff: str | None, expected: str
) -> None:
    """D-039: the left-most X-Forwarded-For entry is whatever the client sent; it must never win
    once a proxy has appended the real address after it."""
    assert Guard(limiter=None, trusted_proxy_hops=hops).client_ip(_request(xff)) == expected
