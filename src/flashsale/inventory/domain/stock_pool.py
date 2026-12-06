"""The StockPool reference model (ADR-0006 depth 2, ADR-0010).

This is the *specification* of Inventory, not the production hot path. It is small, in memory,
and obviously correct. Every real store adapter (naive Postgres in M0, guarded UPDATE /
SKIP LOCKED / Redis Lua later) is tested against it. Time is passed in as `now`, never read here.

Business outcomes such as "sold out" or "refused" are return values, not exceptions
(ADR-0006): for most hold attempts during a drop, sold out *is* the normal answer.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID


class InvalidRequest(ValueError):
    """The caller asked for something impossible (a bug on their side, not a business outcome)."""


class InvariantViolation(AssertionError):
    """The pool's books don't balance. Should never happen; tests hunt for it."""


class HoldState(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"
    EXPIRED = "expired"
    COMMITTED = "committed"
    REVERTED = "reverted"


@dataclass(frozen=True)
class Held:
    hold_id: UUID


@dataclass(frozen=True)
class SoldOut:
    remaining: int


type HoldResult = Held | SoldOut


class ReleaseResult(StrEnum):
    RELEASED = "released"  # now, or by an earlier call with the same hold_id
    NOT_ACTIVE = "not_active"  # already expired, committed or reverted
    UNKNOWN_HOLD = "unknown_hold"


class CommitResult(StrEnum):
    SOLD = "sold"  # now, or by an earlier call with the same hold_id
    REFUSED = "refused"  # lease ended, or the hold was released/expired/reverted
    UNKNOWN_HOLD = "unknown_hold"


class RevertResult(StrEnum):
    REVERTED = "reverted"  # now, or by an earlier call with the same hold_id
    NOT_COMMITTED = "not_committed"
    UNKNOWN_HOLD = "unknown_hold"


@dataclass(frozen=True)
class PoolSnapshot:
    total: int
    available: int
    held: int
    sold: int


@dataclass(frozen=True)
class PoolAudit:
    """The pool's counters next to what its hold records say. They must agree."""

    counters: PoolSnapshot
    held_by_records: int
    sold_by_records: int

    @property
    def units_promised(self) -> int:
        """Units buyers currently believe they have (active holds plus sales)."""
        return self.held_by_records + self.sold_by_records

    @property
    def oversold_by(self) -> int:
        return max(0, self.units_promised - self.counters.total)

    @property
    def problems(self) -> list[str]:
        c = self.counters
        found: list[str] = []
        if c.available + c.held + c.sold != c.total:
            found.append(f"available+held+sold={c.available + c.held + c.sold} != total={c.total}")
        if min(c.available, c.held, c.sold) < 0:
            found.append(f"negative counter: {c}")
        if c.held != self.held_by_records:
            found.append(f"held counter {c.held} != active hold records {self.held_by_records}")
        if c.sold != self.sold_by_records:
            found.append(f"sold counter {c.sold} != committed hold records {self.sold_by_records}")
        if self.oversold_by:
            found.append(f"oversold by {self.oversold_by} units")
        return found


@dataclass
class Hold:
    hold_id: UUID
    qty: int
    lease_until: datetime
    state: HoldState = HoldState.ACTIVE


@dataclass
class StockPool:
    """One drop's stock. Invariant: available + held + sold = total, all non-negative."""

    drop_id: UUID
    total: int
    available: int = field(init=False)
    held: int = field(init=False, default=0)
    sold: int = field(init=False, default=0)
    holds: dict[UUID, Hold] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        if self.total < 0:
            raise InvalidRequest("total must be >= 0")
        self.available = self.total

    def hold(self, hold_id: UUID, qty: int, lease_until: datetime, now: datetime) -> HoldResult:
        """Take `qty` units, all or nothing (ADR-0003). Idempotent by hold_id."""
        if hold_id in self.holds:
            return Held(hold_id)
        if qty <= 0:
            raise InvalidRequest("qty must be positive")
        if lease_until <= now:
            raise InvalidRequest("lease must end in the future")
        if self.available < qty:
            return SoldOut(remaining=self.available)
        self.available -= qty
        self.held += qty
        self.holds[hold_id] = Hold(hold_id, qty, lease_until)
        return Held(hold_id)

    def release(self, hold_id: UUID) -> ReleaseResult:
        """Give an active hold's units back. A no-op once the hold has ended another way."""
        h = self.holds.get(hold_id)
        if h is None:
            return ReleaseResult.UNKNOWN_HOLD
        if h.state is HoldState.RELEASED:
            return ReleaseResult.RELEASED
        if h.state is not HoldState.ACTIVE:
            return ReleaseResult.NOT_ACTIVE
        h.state = HoldState.RELEASED
        self.held -= h.qty
        self.available += h.qty
        return ReleaseResult.RELEASED

    def commit(self, hold_id: UUID, now: datetime) -> CommitResult:
        """Sell a hold. The single referee (ADR-0010): only if ACTIVE and still within its lease."""
        h = self.holds.get(hold_id)
        if h is None:
            return CommitResult.UNKNOWN_HOLD
        if h.state is HoldState.COMMITTED:
            return CommitResult.SOLD
        if h.state is not HoldState.ACTIVE or now >= h.lease_until:
            return CommitResult.REFUSED
        h.state = HoldState.COMMITTED
        self.held -= h.qty
        self.sold += h.qty
        return CommitResult.SOLD

    def revert(self, hold_id: UUID) -> RevertResult:
        """Compensation for a capture that definitely failed: sold units go back on sale."""
        h = self.holds.get(hold_id)
        if h is None:
            return RevertResult.UNKNOWN_HOLD
        if h.state is HoldState.REVERTED:
            return RevertResult.REVERTED
        if h.state is not HoldState.COMMITTED:
            return RevertResult.NOT_COMMITTED
        h.state = HoldState.REVERTED
        self.sold -= h.qty
        self.available += h.qty
        return RevertResult.REVERTED

    def expire(self, now: datetime) -> int:
        """The lease backstop: every active hold whose lease has ended returns its units."""
        expired = 0
        for h in self.holds.values():
            if h.state is HoldState.ACTIVE and now >= h.lease_until:
                h.state = HoldState.EXPIRED
                self.held -= h.qty
                self.available += h.qty
                expired += 1
        return expired

    def snapshot(self) -> PoolSnapshot:
        return PoolSnapshot(self.total, self.available, self.held, self.sold)

    def audit(self) -> PoolAudit:
        by_state = {s: 0 for s in HoldState}
        for h in self.holds.values():
            by_state[h.state] += h.qty
        return PoolAudit(self.snapshot(), by_state[HoldState.ACTIVE], by_state[HoldState.COMMITTED])

    def check_invariants(self) -> None:
        if problems := self.audit().problems:
            raise InvariantViolation("; ".join(problems))
