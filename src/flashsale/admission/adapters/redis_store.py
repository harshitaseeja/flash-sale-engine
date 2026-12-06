"""Redis QueueStore (ADR-0014). Every per-drop key is hash-tagged `{<drop_id>}` so one drop's keys
share a Redis Cluster slot and its multi-key scripts stay atomic if Redis is ever sharded.

Keys for drop D:
  adm:{D}:cfg       hash: settings + counter (serving, state, updated_ms, shuffled)
  adm:{D}:pre       zset: pre-queue buyers, scored by a random priority drawn at join
  adm:{D}:pos       hash: buyer -> position (computed lazily: rank in pre, or FIFO after it)
  adm:{D}:seq       int: how many joined after the pre-queue closed (FIFO)
  adm:{D}:released  zset: position -> invitation expiry (ms): turns given out, not yet taken
  adm:{D}:admitted  zset: buyer -> admission expiry (ms): admitted, not yet in checkout
  (outstanding = open invitations + unconsumed admissions; see ADR-0014 amendment 1)
  adm:{D}:leader    string: ticker lease owner (PX expiry)
Global:
  adm:drops         set of drop ids the ticker should drive
  adm:merchants     hash merchant_id -> buyer-token secret (hex). Dev-grade: KMS in production.
"""

from uuid import UUID

from redis.asyncio import Redis

from flashsale.admission.application.ports import Counter, DropSettings, Joined
from flashsale.admission.domain.policy import AdmissionState

# KEYS: cfg, pre, pos, seq   ARGV: buyer, random priority (drawn by the server, not the buyer)
# Before the pre-queue closes: a pre-queue entry with a random score (first priority kept).
# After: a position, either the buyer's rank among the random scores, or FIFO after all of them.
# Closing is an O(1) flag flip by the ticker; there is no shuffle step at T0 (ADR-0014 amendment
# 2: the old shuffle script blocked Redis for 1.7 s at 500k buyers, at the busiest moment).
_JOIN = """
local p = redis.call('HGET', KEYS[3], ARGV[1])
if p then return tonumber(p) end
if not redis.call('HGET', KEYS[1], 'starts_at_ms') then return -2 end
if redis.call('HGET', KEYS[1], 'shuffled') ~= '1' then
  redis.call('ZADD', KEYS[2], 'NX', ARGV[2], ARGV[1])
  return -1
end
local rank = redis.call('ZRANK', KEYS[2], ARGV[1])
local n
if rank then
  n = rank + 1
else
  n = redis.call('ZCARD', KEYS[2]) + redis.call('INCR', KEYS[4])
end
redis.call('HSET', KEYS[3], ARGV[1], n)
return n
"""

_CLOSE = """
redis.call('HSET', KEYS[1], 'shuffled', '1')
return redis.call('ZCARD', KEYS[2])
"""

_RELEASE = """
local cur = tonumber(redis.call('HGET', KEYS[1], 'serving') or 0)
local new = tonumber(ARGV[1])
if new < cur then new = cur end  -- serving only moves forward, even with two tickers
for pos = cur + 1, new do redis.call('ZADD', KEYS[2], ARGV[4], pos) end  -- invitations
redis.call('HSET', KEYS[1], 'serving', new, 'state', ARGV[2], 'updated_ms', ARGV[3])
return new
"""

_ADMIT = """
-- KEYS: cfg, released, admitted   ARGV: buyer, position, expires_ms, now_ms
local now = tonumber(ARGV[4])
local exp = redis.call('ZSCORE', KEYS[3], ARGV[1])
if exp and tonumber(exp) > now then return tonumber(exp) end      -- already admitted: same expiry
if tonumber(ARGV[2]) > tonumber(redis.call('HGET', KEYS[1], 'serving') or 0) then
  return -1                                                       -- not your turn yet
end
local invite = redis.call('ZSCORE', KEYS[2], ARGV[2])
if invite and tonumber(invite) > now then
  redis.call('ZREM', KEYS[2], ARGV[2])                            -- take your invitation
else
  -- Invitation expired or never recorded: admit only if unclaimed stock remains.
  redis.call('ZREM', KEYS[2], ARGV[2])
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
  redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
  local available = tonumber(redis.call('HGET', KEYS[1], 'available') or 0)
  if available - redis.call('ZCARD', KEYS[2]) - redis.call('ZCARD', KEYS[3]) <= 0 then
    return -2                                                     -- turn expired, nothing left
  end
end
redis.call('ZADD', KEYS[3], ARGV[3], ARGV[1])
return tonumber(ARGV[3])
"""

_LEAD = """
local cur = redis.call('GET', KEYS[1])
if cur == ARGV[1] then redis.call('PEXPIRE', KEYS[1], ARGV[2]); return 1 end
if not cur then redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2]); return 1 end
return 0
"""


def _s(value: bytes | str) -> str:
    """redis-py types replies as bytes | str depending on decode_responses; accept both."""
    return value.decode() if isinstance(value, bytes) else value


def _k(drop_id: UUID, name: str) -> str:
    return f"adm:{{{drop_id}}}:{name}"


class RedisQueueStore:
    def __init__(self, redis: Redis) -> None:
        self._r = redis
        self._join = redis.register_script(_JOIN)
        self._close = redis.register_script(_CLOSE)
        self._release = redis.register_script(_RELEASE)
        self._admit = redis.register_script(_ADMIT)
        self._lead = redis.register_script(_LEAD)

    async def register_merchant(self, merchant_id: UUID, secret: bytes) -> None:
        await self._r.hset("adm:merchants", str(merchant_id), secret.hex())

    async def merchant_secret(self, merchant_id: UUID) -> bytes | None:
        value = await self._r.hget("adm:merchants", str(merchant_id))
        return None if value is None else bytes.fromhex(_s(value))

    async def open_drop(self, s: DropSettings) -> None:
        cfg = _k(s.drop_id, "cfg")
        # HSETNX for the counter fields: re-delivering the event must not reset a live queue.
        async with self._r.pipeline(transaction=True) as p:
            p.hset(
                cfg,
                mapping={
                    "merchant_id": str(s.merchant_id),
                    "starts_at_ms": s.starts_at_ms,
                    "total_units": s.total_units,
                    "max_units_per_order": s.max_units_per_order,
                    "rate": s.release_rate_per_s,
                    "paused": int(s.paused),
                    "pow_bits": s.pow_bits,
                },
            )
            p.hsetnx(cfg, "serving", 0)
            p.hsetnx(cfg, "state", "prequeue")
            p.hsetnx(cfg, "updated_ms", 0)
            p.sadd("adm:drops", str(s.drop_id))
            await p.execute()

    async def update_drop(self, drop_id: UUID, rate_per_s: int, paused: bool) -> None:
        await self._r.hset(_k(drop_id, "cfg"), mapping={"rate": rate_per_s, "paused": int(paused)})

    async def settings(self, drop_id: UUID) -> DropSettings | None:
        f = {_s(k): _s(v) for k, v in (await self._r.hgetall(_k(drop_id, "cfg"))).items()}
        if "starts_at_ms" not in f:
            return None
        return DropSettings(
            drop_id=drop_id,
            merchant_id=UUID(f["merchant_id"]),
            starts_at_ms=int(f["starts_at_ms"]),
            total_units=int(f["total_units"]),
            max_units_per_order=int(f["max_units_per_order"]),
            release_rate_per_s=int(f["rate"]),
            paused=f["paused"] == "1",
            pow_bits=int(f.get("pow_bits", 0)),
        )

    async def active_drops(self) -> list[UUID]:
        return [UUID(_s(d)) for d in await self._r.smembers("adm:drops")]

    async def join(self, drop_id: UUID, buyer_id: UUID, priority: int) -> Joined | None:
        keys = [_k(drop_id, n) for n in ("cfg", "pre", "pos", "seq")]
        result = int(await self._join(keys=keys, args=[str(buyer_id), priority]))
        if result == -2:
            return None
        return Joined(None if result == -1 else result)

    async def close_prequeue(self, drop_id: UUID) -> int:
        keys = [_k(drop_id, "cfg"), _k(drop_id, "pre")]
        return int(await self._close(keys=keys))

    async def counter(self, drop_id: UUID) -> Counter | None:
        serving, state, rate, shuffled, updated = await self._r.hmget(
            _k(drop_id, "cfg"), ["serving", "state", "rate", "shuffled", "updated_ms"]
        )
        if state is None:
            return None
        return Counter(
            serving=int(serving or 0),
            state=AdmissionState(_s(state)),
            rate_per_s=int(rate or 0),
            prequeue_assigned=shuffled is not None and _s(shuffled) == "1",
            updated_ms=int(updated or 0),
        )

    async def last_position(self, drop_id: UUID) -> int:
        async with self._r.pipeline(transaction=True) as p:
            p.zcard(_k(drop_id, "pre"))
            p.get(_k(drop_id, "seq"))
            pre, fifo = await p.execute()
        return int(pre or 0) + int(fifo or 0)

    async def release(
        self,
        drop_id: UUID,
        serving: int,
        state: AdmissionState,
        now_ms: int,
        invite_expires_ms: int,
    ) -> None:
        await self._release(
            keys=[_k(drop_id, "cfg"), _k(drop_id, "released")],
            args=[serving, state.value, now_ms, invite_expires_ms],
        )

    async def publish_stock(self, drop_id: UUID, available: int, held: int, sold: int) -> None:
        await self._r.hset(
            _k(drop_id, "cfg"), mapping={"available": available, "held": held, "sold": sold}
        )

    async def outstanding(self, drop_id: UUID, now_ms: int) -> int:
        released, admitted = _k(drop_id, "released"), _k(drop_id, "admitted")
        async with self._r.pipeline(transaction=True) as p:
            p.zremrangebyscore(released, "-inf", now_ms)
            p.zremrangebyscore(admitted, "-inf", now_ms)
            p.zcard(released)
            p.zcard(admitted)
            _, _, invitations, admissions = await p.execute()
        return int(invitations) + int(admissions)

    async def admit(
        self, drop_id: UUID, buyer_id: UUID, position: int, expires_ms: int, now_ms: int
    ) -> int:
        keys = [_k(drop_id, "cfg"), _k(drop_id, "released"), _k(drop_id, "admitted")]
        args: list[str | int] = [str(buyer_id), position, expires_ms, now_ms]
        return int(await self._admit(keys=keys, args=args))

    async def consume(self, drop_id: UUID, buyer_id: UUID) -> None:
        await self._r.zrem(_k(drop_id, "admitted"), str(buyer_id))

    async def paused_everywhere(self) -> bool:
        return bool(await self._r.exists("adm:abort"))

    async def set_paused_everywhere(self, paused: bool) -> None:
        if paused:
            await self._r.set("adm:abort", "1")
        else:
            await self._r.delete("adm:abort")

    async def lead(self, drop_id: UUID, owner: str, ttl_ms: int) -> bool:
        return bool(await self._lead(keys=[_k(drop_id, "leader")], args=[owner, ttl_ms]))
