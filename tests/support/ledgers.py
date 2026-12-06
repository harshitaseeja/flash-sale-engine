"""Every Postgres StockLedger under test, by name. Tests parametrize over these."""

from collections.abc import Callable

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from flashsale.inventory.adapters.postgres_guarded import GuardedPostgresLedger
from flashsale.inventory.adapters.postgres_read_decide_write import Control, ReadDecideWriteLedger
from flashsale.inventory.adapters.postgres_sharded import ShardedPostgresLedger
from flashsale.inventory.adapters.postgres_units import UnitPoolPostgresLedger
from flashsale.inventory.application.ports import StockLedger
from flashsale.shared.clock import Clock

type LedgerFactory = Callable[[AsyncEngine, Clock | None], StockLedger]

FACTORIES: dict[str, LedgerFactory] = {
    "guarded": lambda e, c: GuardedPostgresLedger(e, c),
    # 3 shards: small enough that multi-unit holds hit the fragmentation fallback in tests.
    "sharded": lambda e, c: ShardedPostgresLedger(e, c, shards=3),
    "units": lambda e, c: UnitPoolPostgresLedger(e, c),
    **{
        control.value: (lambda e, c, control=control: ReadDecideWriteLedger(e, control, c))
        for control in Control
    },
}

NAIVE_OVERSELLS = pytest.mark.xfail(
    strict=True, reason="M0's naive read-decide-write adapter loses updates under concurrency"
)


def correct_adapters_and_naive(naive_mark: pytest.MarkDecorator = NAIVE_OVERSELLS) -> list[object]:
    """All adapter names; the naive one carries `naive_mark` (expected to fail concurrency)."""
    return [
        pytest.param(name, marks=naive_mark) if name == Control.NONE else name for name in FACTORIES
    ]
