"""Rate limiting with GCRA (the generic cell rate algorithm), atomically in Redis (ADR-0016).

GCRA keeps ONE number per subject: the "theoretical arrival time" (TAT) the next request would be
due at if requests arrived exactly at the allowed rate. A request is allowed if it isn't earlier
than TAT minus the burst allowance; allowing it pushes TAT forward by one emission interval.
Equivalent to a token bucket that refills continuously, but with one key, no refill writes, and
an exact retry-after. The time is Redis's own (`TIME` inside the script), never the app's clock.
"""

from dataclasses import dataclass

from redis.asyncio import Redis

# KEYS[1] = subject key   ARGV: emission interval (µs), burst tolerance (µs), cost
_GCRA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000000 + tonumber(t[2])
local interval = tonumber(ARGV[1])
local tolerance = tonumber(ARGV[2])
local increment = interval * tonumber(ARGV[3])
local tat = tonumber(redis.call('GET', KEYS[1]) or now)
if tat < now then tat = now end
local new_tat = tat + increment
local allow_at = new_tat - tolerance - interval
if now < allow_at then
  return {0, allow_at - now}                          -- denied; retry after (µs)
end
redis.call('SET', KEYS[1], new_tat, 'PX', math.ceil((new_tat - now) / 1000) + 1)
return {1, 0}
"""


@dataclass(frozen=True)
class Limit:
    """`rate` requests per `period_s`, allowing bursts of up to `burst` at once."""

    rate: int
    period_s: float
    burst: int = 1

    @property
    def interval_us(self) -> int:
        return int(self.period_s * 1_000_000 / self.rate)

    @property
    def tolerance_us(self) -> int:
        return self.interval_us * (self.burst - 1)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after_s: float


class RateLimiter:
    def __init__(self, redis: Redis, prefix: str = "rl") -> None:
        self._script = redis.register_script(_GCRA)
        self._prefix = prefix

    async def check(self, subject: str, limit: Limit, cost: int = 1) -> Decision:
        allowed, wait_us = await self._script(
            keys=[f"{self._prefix}:{subject}"],
            args=[limit.interval_us, limit.tolerance_us, cost],
        )
        return Decision(bool(allowed), int(wait_us) / 1_000_000)
