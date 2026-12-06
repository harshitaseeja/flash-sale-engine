"""Admission against a real Redis: join, the T0 shuffle, fairness, admit, stock-awareness,
pausing, leadership, and tokens (ADR-0013, ADR-0014)."""

import asyncio
import itertools
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis

from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import (
    AdmissionFacade,
    AdmissionState,
    InvalidToken,
    NotYourTurn,
    Paused,
    SoldOut,
    TurnExpired,
)
from flashsale.admission.application.ports import DropSettings
from flashsale.admission.application.ticker import Ticker
from flashsale.admission.domain.policy import StockView
from flashsale.shared.clock import FakeClock
from flashsale.shared.signed import sign

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
PLATFORM = b"p" * 32
MERCHANT_SECRET = b"m" * 32


class FakeStock:
    def __init__(self, available: int, held: int = 0, sold: int = 0) -> None:
        self.view = StockView(available, held, sold)

    async def stock(self, drop_id: UUID) -> StockView | None:
        return self.view


class FakeTime:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class World:
    def __init__(self, redis: Redis, stock: FakeStock, rate: int = 100) -> None:
        self.clock = FakeClock(T0 - timedelta(minutes=5))
        self.store = RedisQueueStore(redis)
        self.admission = AdmissionFacade(self.store, self.clock, PLATFORM)
        self.time = FakeTime()
        self.ticker = Ticker(self.store, stock, self.clock, monotonic=self.time)
        self.merchant, self.drop, self.rate = uuid4(), uuid4(), rate

    async def open(self) -> None:
        await self.store.register_merchant(self.merchant, MERCHANT_SECRET)
        await self.store.open_drop(
            DropSettings(
                self.drop, self.merchant, int(T0.timestamp() * 1000), 100, 2, self.rate, False
            )
        )

    def buyer_token(self, ref: str, secret: bytes = MERCHANT_SECRET) -> str:
        exp = int(self.clock.now().timestamp()) + 600
        return sign({"m": str(self.merchant), "b": ref, "exp": exp}, secret)

    async def tick(self, seconds: float = 0.1) -> None:
        self.time.t += seconds
        await self.ticker.tick_once()

    def at_t0(self) -> None:
        self.clock = FakeClock(T0)
        self.admission = AdmissionFacade(self.store, self.clock, PLATFORM)
        self.ticker.clock = self.clock


async def test_join_prequeue_shuffle_then_admit(redis: Redis) -> None:
    w = World(redis, FakeStock(available=100))
    await w.open()
    pre = await w.admission.join(w.drop, w.buyer_token("alice"))
    assert pre.position is None and pre.ticket is None  # before T0: pre-queue

    w.at_t0()
    await w.tick()  # T0: shuffle
    joined = await w.admission.join(w.drop, w.buyer_token("alice"))
    assert joined.position == 1 and joined.ticket
    again = await w.admission.join(w.drop, w.buyer_token("alice"))
    assert again.position == 1  # joining is idempotent per buyer

    late = await w.admission.join(w.drop, w.buyer_token("bob"))
    assert late.position == 2
    assert late.ticket is not None
    with pytest.raises(NotYourTurn):
        await w.admission.admit(w.drop, late.ticket)
    await w.tick(1.0)  # 100/s for 1 s, but only 2 people are waiting
    assert (await w.admission.counter(w.drop)).serving == 2

    grant = await w.admission.admit(w.drop, late.ticket)
    assert (await w.admission.admit(w.drop, late.ticket)).token == grant.token  # idempotent
    passed = w.admission.verify_admission(grant.token)
    assert (passed.drop_id, passed.max_units) == (w.drop, 2)


async def test_bad_tokens_are_rejected(redis: Redis) -> None:
    w = World(redis, FakeStock(available=10))
    await w.open()
    with pytest.raises(InvalidToken):
        await w.admission.join(w.drop, w.buyer_token("eve", secret=b"x" * 32))
    other = sign({"m": str(uuid4()), "b": "eve", "exp": int(T0.timestamp())}, MERCHANT_SECRET)
    with pytest.raises(InvalidToken):  # another merchant's buyer
        await w.admission.join(w.drop, other)
    with pytest.raises(InvalidToken):
        await w.admission.admit(w.drop, "forged.ticket")


async def test_fairness_prequeue_random_then_fifo(redis: Redis) -> None:
    w = World(redis, FakeStock(available=10_000), rate=10_000)
    await w.open()
    early = [f"early-{i}" for i in range(200)]
    for ref in early:
        await w.admission.join(w.drop, w.buyer_token(ref))
    w.at_t0()
    await w.tick()
    late = [f"late-{i}" for i in range(50)]
    late_pos = [(await w.admission.join(w.drop, w.buyer_token(r))).position for r in late]
    early_pos = [(await w.admission.join(w.drop, w.buyer_token(r))).position for r in early]

    assert sorted(early_pos) == list(range(1, 201))  # every early joiner ahead of every late one
    assert late_pos == list(range(201, 251))  # post-T0: exact FIFO
    tau = kendall_tau(list(range(200)), early_pos)  # type: ignore[arg-type]
    assert abs(tau) < 0.2, tau  # pre-queue order unrelated to join order


async def test_joins_racing_the_shuffle_are_never_lost(redis: Redis) -> None:
    w = World(redis, FakeStock(available=10_000))
    await w.open()
    for i in range(100):
        await w.admission.join(w.drop, w.buyer_token(f"a{i}"))
    w.at_t0()
    racing = [w.admission.join(w.drop, w.buyer_token(f"b{i}")) for i in range(100)]
    await asyncio.gather(w.tick(), *racing)
    positions = [
        (await w.admission.join(w.drop, w.buyer_token(r))).position
        for r in [f"a{i}" for i in range(100)] + [f"b{i}" for i in range(100)]
    ]
    assert sorted(positions) == list(range(1, 201))  # type: ignore[type-var]


async def test_stock_awareness_caps_soldout_and_resume(redis: Redis) -> None:
    stock = FakeStock(available=5)
    w = World(redis, stock, rate=1_000)
    await w.open()
    w.at_t0()
    await w.tick()
    tickets = [(await w.admission.join(w.drop, w.buyer_token(f"b{i}"))).ticket for i in range(50)]
    await w.tick(1.0)
    assert (await w.admission.counter(w.drop)).serving == 5  # not 50: only 5 units exist
    grants = [await w.admission.admit(w.drop, t) for t in tickets[:5] if t is not None]
    await w.tick(1.0)
    assert (await w.admission.counter(w.drop)).serving == 5  # 5 admitted, nobody has held yet

    for g in grants:  # all 5 started checkout (Checkout consumes their admissions)...
        await w.admission.consume(w.drop, w.admission.verify_admission(g.token).buyer_id)
    stock.view = StockView(available=0, held=0, sold=5)  # ...and bought
    await w.tick()
    assert (await w.admission.counter(w.drop)).state is AdmissionState.SOLD_OUT
    assert tickets[10] is not None
    with pytest.raises(SoldOut):
        await w.admission.admit(w.drop, tickets[10])

    stock.view = StockView(available=2, held=0, sold=3)  # two captures failed and reverted
    await w.tick(1.0)
    c = await w.admission.counter(w.drop)
    assert (c.state, c.serving) == (AdmissionState.OPEN, 7)  # admission resumed, by exactly 2


async def test_pause_holds_the_line(redis: Redis) -> None:
    w = World(redis, FakeStock(available=100))
    await w.open()
    w.at_t0()
    await w.tick()
    t = (await w.admission.join(w.drop, w.buyer_token("x"))).ticket
    await w.store.update_drop(w.drop, 100, paused=True)
    await w.tick(1.0)
    assert (await w.admission.counter(w.drop)).state is AdmissionState.PAUSED
    assert t is not None
    with pytest.raises(Paused):
        await w.admission.admit(w.drop, t)


async def test_one_leader_per_drop_and_takeover(redis: Redis) -> None:
    store, drop = RedisQueueStore(redis), uuid4()
    assert await store.lead(drop, "a", ttl_ms=100)
    assert not await store.lead(drop, "b", ttl_ms=100)
    assert await store.lead(drop, "a", ttl_ms=100)  # renewal
    await asyncio.sleep(0.15)  # the leader died: its lease runs out
    assert await store.lead(drop, "b", ttl_ms=100)


async def test_serving_never_moves_backwards(redis: Redis) -> None:
    w = World(redis, FakeStock(available=100))
    await w.open()
    await w.store.release(w.drop, 10, AdmissionState.OPEN, 1, 10**15)
    await w.store.release(w.drop, 7, AdmissionState.OPEN, 2, 10**15)  # a stale second ticker
    assert (await w.admission.counter(w.drop)).serving == 10


def kendall_tau(a: list[int], b: list[int]) -> float:
    pairs = list(itertools.combinations(range(len(a)), 2))
    s = sum(1 if (a[i] - a[j]) * (b[i] - b[j]) > 0 else -1 for i, j in pairs if a[i] != a[j])
    return s / len(pairs)


async def test_unclaimed_turns_are_not_released_again(redis: Redis) -> None:
    """Regression (M3 E1): with nobody admitting yet, every pass saw the same room and released it
    again, so serving ran to the end of the queue. Invitations count as outstanding now."""
    w = World(redis, FakeStock(available=4), rate=1_000)
    await w.open()
    w.at_t0()
    await w.tick()
    for i in range(50):
        await w.admission.join(w.drop, w.buyer_token(f"b{i}"))
    for _ in range(20):  # 20 passes, nobody admits
        await w.tick(0.5)
    assert (await w.admission.counter(w.drop)).serving == 4


async def test_expired_invitations_pass_to_the_next_buyer(redis: Redis) -> None:
    w = World(redis, FakeStock(available=2), rate=1_000)
    await w.open()
    w.at_t0()
    await w.tick()
    tickets = [(await w.admission.join(w.drop, w.buyer_token(f"b{i}"))).ticket for i in range(5)]
    await w.tick(1.0)
    assert (await w.admission.counter(w.drop)).serving == 2  # positions 1 and 2 invited

    w.clock.advance(timedelta(seconds=61))  # nobody came: both invitations lapse
    await w.tick(1.0)
    assert (await w.admission.counter(w.drop)).serving == 4  # 3 and 4 invited instead

    assert tickets[2] is not None and tickets[3] is not None and tickets[0] is not None
    await w.admission.admit(w.drop, tickets[2])
    await w.admission.admit(w.drop, tickets[3])
    with pytest.raises(TurnExpired):  # 1 came back too late: both units are spoken for
        await w.admission.admit(w.drop, tickets[0])


async def test_a_late_buyer_is_still_admitted_while_stock_is_unclaimed(redis: Redis) -> None:
    w = World(redis, FakeStock(available=10), rate=2)
    await w.open()
    w.at_t0()
    await w.tick()
    t = (await w.admission.join(w.drop, w.buyer_token("slow"))).ticket
    await w.tick(1.0)
    w.clock.advance(timedelta(seconds=61))  # their invitation lapsed...
    await w.tick(0.1)
    assert t is not None
    assert (await w.admission.admit(w.drop, t)).token  # ...but 10 units are unclaimed


async def test_abort_switch_pauses_every_drop_at_once(redis: Redis) -> None:
    w = World(redis, FakeStock(available=100))
    await w.open()
    w.at_t0()
    await w.tick()
    t = (await w.admission.join(w.drop, w.buyer_token("x"))).ticket
    await w.tick(1.0)
    await w.admission.abort_all(True)
    assert t is not None
    with pytest.raises(Paused):  # immediate, before the ticker even runs
        await w.admission.admit(w.drop, t)
    await w.tick(1.0)
    assert (await w.admission.counter(w.drop)).state is AdmissionState.PAUSED
    await w.admission.abort_all(False)
    await w.tick(1.0)
    assert (await w.admission.counter(w.drop)).state is AdmissionState.OPEN
    assert (await w.admission.admit(w.drop, t)).token
