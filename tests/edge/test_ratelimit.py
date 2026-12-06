"""GCRA against real Redis: bursts, steady rate, retry-after, independent subjects."""

import asyncio

import pytest
from redis.asyncio import Redis

from flashsale.edge.ratelimit import Limit, RateLimiter

pytestmark = pytest.mark.integration


async def test_burst_then_denied_with_retry_after(redis: Redis) -> None:
    rl = RateLimiter(redis)
    limit = Limit(rate=10, period_s=1.0, burst=5)  # 10/s, 5 at once
    results = [await rl.check("ip:1", limit) for _ in range(7)]
    assert [r.allowed for r in results] == [True] * 5 + [False] * 2
    assert 0 < results[5].retry_after_s <= 0.1  # one interval at 10/s


async def test_steady_rate_is_allowed(redis: Redis) -> None:
    rl = RateLimiter(redis)
    limit = Limit(rate=20, period_s=1.0, burst=1)
    allowed = 0
    for _ in range(10):
        allowed += (await rl.check("buyer:1", limit)).allowed
        await asyncio.sleep(0.055)  # just slower than 20/s
    assert allowed == 10


async def test_subjects_are_independent(redis: Redis) -> None:
    rl = RateLimiter(redis)
    limit = Limit(rate=1, period_s=60.0, burst=1)
    assert (await rl.check("ip:a", limit)).allowed
    assert not (await rl.check("ip:a", limit)).allowed
    assert (await rl.check("ip:b", limit)).allowed


async def test_concurrent_requests_never_exceed_the_burst(redis: Redis) -> None:
    rl = RateLimiter(redis)
    limit = Limit(rate=1, period_s=60.0, burst=25)
    results = await asyncio.gather(*(rl.check("ip:hot", limit) for _ in range(200)))
    assert sum(r.allowed for r in results) == 25  # atomic: no race lets extra through
