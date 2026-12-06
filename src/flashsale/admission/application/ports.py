"""Admission's driven ports. The Redis adapter implements QueueStore; the entrypoint adapts the
Inventory facade into a StockSource, so Admission never imports Inventory (ADR-0005)."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from flashsale.admission.domain.policy import AdmissionState, StockView


@dataclass(frozen=True)
class DropSettings:
    drop_id: UUID
    merchant_id: UUID
    starts_at_ms: int
    total_units: int
    max_units_per_order: int
    release_rate_per_s: int
    paused: bool
    pow_bits: int = 0


@dataclass(frozen=True)
class Counter:
    """The public, cacheable view of a drop's queue (ADR-0014 §6)."""

    serving: int
    state: AdmissionState
    rate_per_s: int
    prequeue_assigned: bool
    updated_ms: int


@dataclass(frozen=True)
class Joined:
    position: int | None  # None while in the pre-queue (before the T0 shuffle)


class QueueStore(Protocol):
    async def register_merchant(self, merchant_id: UUID, secret: bytes) -> None: ...

    async def merchant_secret(self, merchant_id: UUID) -> bytes | None: ...

    async def open_drop(self, s: DropSettings) -> None: ...

    async def update_drop(self, drop_id: UUID, rate_per_s: int, paused: bool) -> None: ...

    async def settings(self, drop_id: UUID) -> DropSettings | None: ...

    async def active_drops(self) -> list[UUID]: ...

    async def join(self, drop_id: UUID, buyer_id: UUID, priority: int) -> Joined | None:
        """Before the pre-queue closes: enter it with `priority` (random, drawn by the server;
        a re-join keeps the first). After: return the position (rank by priority, or FIFO after
        the pre-queue). None if the drop is unknown."""
        ...

    async def close_prequeue(self, drop_id: UUID) -> int:
        """At T0: close the pre-queue (O(1)); returns how many are in it."""
        ...

    async def counter(self, drop_id: UUID) -> Counter | None: ...

    async def last_position(self, drop_id: UUID) -> int: ...

    async def release(
        self,
        drop_id: UUID,
        serving: int,
        state: AdmissionState,
        now_ms: int,
        invite_expires_ms: int,
    ) -> None:
        """Move serving forward (never back) and give each newly released position an
        invitation that expires at `invite_expires_ms`."""
        ...

    async def publish_stock(self, drop_id: UUID, available: int, held: int, sold: int) -> None:
        """The ticker's latest stock snapshot, so admit can decide atomically in Redis."""
        ...

    async def outstanding(self, drop_id: UUID, now_ms: int) -> int:
        """Open invitations + admissions not yet consumed by Checkout (expired ones dropped)."""
        ...

    async def admit(
        self, drop_id: UUID, buyer_id: UUID, position: int, expires_ms: int, now_ms: int
    ) -> int:
        """Atomically: an existing valid admission → its expiry (idempotent); position beyond
        serving → -1; take the position's invitation, or if it expired admit only while unclaimed
        stock remains, else -2. Otherwise returns the new admission's expiry."""
        ...

    async def consume(self, drop_id: UUID, buyer_id: UUID) -> None: ...

    async def paused_everywhere(self) -> bool:
        """The platform-wide abort switch (case-study convergence 7): pause every drop."""
        ...

    async def set_paused_everywhere(self, paused: bool) -> None: ...

    async def lead(self, drop_id: UUID, owner: str, ttl_ms: int) -> bool:
        """Take or renew the ticker lease for this drop. True if `owner` leads now."""
        ...


class StockSource(Protocol):
    async def stock(self, drop_id: UUID) -> StockView | None: ...
