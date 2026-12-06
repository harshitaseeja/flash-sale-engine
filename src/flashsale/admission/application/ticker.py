"""The admission ticker (ADR-0014 sections 3 and 4): each pass, for every drop this process
leads, shuffle the pre-queue at T0 and advance the serving counter by the policy's decision.

Leadership is a per-drop Redis lease, so several ticker processes can run: each drop is driven by
exactly one of them at a time, and a dead leader is replaced within the lease TTL.
"""

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from flashsale.admission.application.ports import QueueStore, StockSource
from flashsale.admission.domain.policy import next_step
from flashsale.shared.clock import Clock

log = logging.getLogger("flashsale.ticker")

LEASE_MS = 3_000
# How long a released turn waits for its buyer. Buyers poll at most every 20 s (policy), so 60 s
# covers three polls; after that the unit goes to the next person in line (ADR-0014 amendment 1).
INVITE_TTL_MS = 60_000


@dataclass
class Ticker:
    store: QueueStore
    stock: StockSource
    clock: Clock
    owner: str = field(default_factory=lambda: f"ticker-{uuid.uuid4()}")
    monotonic: Callable[[], float] = time.monotonic  # injectable so tests control elapsed time
    _credit: dict[UUID, float] = field(default_factory=dict)
    _last: dict[UUID, float] = field(default_factory=dict)

    async def tick_once(self) -> int:
        """Drive every led drop once. Returns how many drops this process led."""
        led = 0
        for drop_id in await self.store.active_drops():
            if await self.store.lead(drop_id, self.owner, LEASE_MS):
                led += 1
                try:
                    await self._drive(drop_id)
                except Exception:  # one bad drop must not stall the others
                    log.exception("ticker failed for drop %s", drop_id)
        return led

    async def _drive(self, drop_id: UUID) -> None:
        settings = await self.store.settings(drop_id)
        counter = await self.store.counter(drop_id)
        if settings is None or counter is None:
            return
        now_ms = int(self.clock.now().timestamp() * 1000)
        started = now_ms >= settings.starts_at_ms
        if started and not counter.prequeue_assigned:
            # O(1): positions were randomised at join (server-drawn priorities), so closing the
            # pre-queue is just a flag. No shuffle step blocks Redis at T0 (ADR-0014 amendment 2).
            await self.store.close_prequeue(drop_id)
        stock = await self.stock.stock(drop_id)
        if stock is None:  # Inventory hasn't created the pool yet (events race): wait
            return
        await self.store.publish_stock(drop_id, stock.available, stock.held, stock.sold)
        now_s = self.monotonic()
        dt = min(1.0, now_s - self._last.get(drop_id, now_s))  # cap: no burst after a stall
        self._last[drop_id] = now_s
        step = next_step(
            serving=counter.serving,
            waiting_max_position=await self.store.last_position(drop_id),
            rate_per_s=settings.release_rate_per_s,
            dt_s=dt,
            credit=self._credit.get(drop_id, 0.0),
            stock=stock,
            outstanding=await self.store.outstanding(drop_id, now_ms),
            started=started,
            paused=settings.paused or await self.store.paused_everywhere(),
        )
        self._credit[drop_id] = step.credit
        await self.store.release(drop_id, step.serving, step.state, now_ms, now_ms + INVITE_TTL_MS)
