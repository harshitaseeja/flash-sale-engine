"""Admission's rules as pure functions (ADR-0006 depth 2, ADR-0014). No I/O, no clock.

The hot state (counters, sets) lives in Redis and is changed by atomic scripts; what's here is the
*decision* the ticker makes each pass and the answers the API gives, so it can be tested alone.
"""

from dataclasses import dataclass
from enum import StrEnum


class AdmissionState(StrEnum):
    PREQUEUE = "prequeue"  # before T0: joins go into the pre-queue, nobody is admitted
    OPEN = "open"  # the serving counter advances
    PAUSED = "paused"  # the merchant paused release; positions are kept
    SOLD_OUT = "sold_out"  # no stock available or held: tell everyone, stop admitting


@dataclass(frozen=True)
class StockView:
    available: int
    held: int
    sold: int


@dataclass(frozen=True)
class Step:
    serving: int
    state: AdmissionState
    credit: float  # unspent fractional admissions carried to the next pass


def stock_room(stock: StockView, outstanding: int) -> int:
    """How many more turns we may release: units nobody holds, minus turns already given out that
    haven't reached checkout yet: open invitations AND unconsumed admissions (each will take at
    least one unit). Counting only admissions released the same room every pass, so serving ran
    to the end of the queue: M3's E1 experiment (ADR-0014 amendment 1)."""
    return max(0, stock.available - outstanding)


def next_step(
    *,
    serving: int,
    waiting_max_position: int,
    rate_per_s: float,
    dt_s: float,
    credit: float,
    stock: StockView,
    outstanding: int,
    started: bool,
    paused: bool,
) -> Step:
    """One ticker pass. Release `rate * dt` (with carried fractions), capped by stock and by how
    many people are actually waiting. State is derived, never stored stale."""
    if stock.available == 0 and stock.held == 0:
        return Step(serving, AdmissionState.SOLD_OUT, 0.0)
    if not started:
        return Step(serving, AdmissionState.PREQUEUE, 0.0)
    if paused:
        return Step(serving, AdmissionState.PAUSED, 0.0)
    budget = credit + rate_per_s * dt_s
    whole = int(budget)
    advance = min(whole, stock_room(stock, outstanding), max(0, waiting_max_position - serving))
    # Carry the unspent fraction only; never bank a backlog while capped (no burst on resume).
    carried = budget - whole if advance == whole else 0.0
    return Step(serving + advance, AdmissionState.OPEN, carried)


def poll_after_ms(position: int, serving: int, rate_per_s: float) -> int:
    """How long a buyer should wait before polling again: about a quarter of their expected wait,
    between 1 s and 20 s. Far from the front, poll rarely; near it, poll often."""
    distance = max(0, position - serving)
    expected_s = distance / max(rate_per_s, 1.0)
    return int(min(20_000, max(1_000, expected_s * 1000 / 4)))
