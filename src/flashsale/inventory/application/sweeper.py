"""The lease backstop (ADR-0010): return every expired hold's units to stock.

`sweep_once` is a plain use case, so tests drive it directly with a fake clock. The `sweeper`
process role (entrypoints/sweeper.py) just calls it on a timer.

Why a sweeper we control and not Redis key expiry or a DB trigger: expiry events can fire late or
be dropped, and a trigger can't fire on "time passed". (ADR-0002 rule 6, case studies.)
"""

from dataclasses import dataclass

from flashsale.inventory.application.facade import InventoryFacade


@dataclass(frozen=True)
class SweepReport:
    drops: int
    holds_expired: int


async def sweep_once(inventory: InventoryFacade, batch: int = 100) -> SweepReport:
    drops = await inventory.drops_with_expired_leases(batch)
    expired = 0
    for drop_id in drops:
        expired += await inventory.expire_leases(drop_id)
    return SweepReport(len(drops), expired)
