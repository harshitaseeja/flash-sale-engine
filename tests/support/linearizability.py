"""A small linearizability checker for StockPool histories (ADR-0007 §10).

A concurrent history is *linearizable* if we can pick one moment inside each operation's
[invoke, return] window at which it "took effect", such that replaying the operations in that
order through the reference model gives exactly the answers the real system gave.

This is the Wing & Gong search with memoization (the idea behind Knossos and Porcupine):
  - repeatedly pick an operation that could go next: one that was invoked before every
    still-pending operation returned (otherwise real-time order would be violated),
  - apply it to a copy of the model; if the model's answer matches what the system said, recurse,
  - memoize (operations done, model state) so equivalent orderings aren't explored twice.

Exponential in the worst case, so keep histories small (tens of operations).
"""

import copy
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from flashsale.inventory.domain.stock_pool import SoldOut, StockPool

T0 = datetime(2026, 1, 1, tzinfo=UTC)
LEASE = T0 + timedelta(days=1)  # far away: stress histories don't exercise expiry


@dataclass(frozen=True)
class Op:
    client: int
    name: str  # hold | release | commit | revert
    hold_id: UUID
    qty: int
    invoked_ns: int
    returned_ns: int
    result: object


def _apply(pool: StockPool, op: Op) -> object:
    match op.name:
        case "hold":
            return pool.hold(op.hold_id, op.qty, LEASE, T0)
        case "release":
            return pool.release(op.hold_id)
        case "commit":
            return pool.commit(op.hold_id, T0)
        case "revert":
            return pool.revert(op.hold_id)
    raise ValueError(op.name)


def _same(model_answer: object, real_answer: object) -> bool:
    # "Sold out, N remaining" is informational: N may be read after the decision. Match the kind.
    if isinstance(model_answer, SoldOut):
        return isinstance(real_answer, SoldOut)
    return model_answer == real_answer


def _state_key(pool: StockPool) -> tuple[object, ...]:
    return (
        pool.available,
        pool.held,
        pool.sold,
        tuple(sorted((str(h), s.state) for h, s in pool.holds.items())),
    )


def check(history: list[Op], make_model: Callable[[], StockPool]) -> tuple[bool, list[Op] | None]:
    """Returns (linearizable?, a witness order if it is)."""
    ops = sorted(history, key=lambda o: o.invoked_ns)
    seen: set[tuple[frozenset[int], tuple[object, ...]]] = set()

    def search(done: frozenset[int], model: StockPool, order: list[Op]) -> list[Op] | None:
        if len(done) == len(ops):
            return order
        key = (done, _state_key(model))
        if key in seen:
            return None
        seen.add(key)
        pending = [i for i in range(len(ops)) if i not in done]
        earliest_return = min(ops[i].returned_ns for i in pending)
        for i in pending:
            op = ops[i]
            if op.invoked_ns > earliest_return:
                break  # ops are sorted by invoke time; no later op can go next either
            candidate = copy.deepcopy(model)
            if _same(_apply(candidate, op), op.result):
                found = search(done | {i}, candidate, [*order, op])
                if found is not None:
                    return found
        return None

    witness = search(frozenset(), make_model(), [])
    return witness is not None, witness
