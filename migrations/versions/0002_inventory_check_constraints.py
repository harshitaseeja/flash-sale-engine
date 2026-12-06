"""Inventory: CHECK constraints as a second line of defence (M1).

They catch any write that makes the books impossible (negative stock, counters that don't add
up). Note what they CAN'T catch: M0's lost update. Each naive write is self-consistent
(available - 1 and held + 1 from the same stale read), so every row passes every check while
buyers are oversold. Constraints guard each row; only the hold records reveal promises.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POOL_CHECKS = {
    "ck_stock_pools_non_negative": "available >= 0 AND held >= 0 AND sold >= 0",
    "ck_stock_pools_balance": "available + held + sold = total",
}
HOLD_CHECKS = {
    "ck_holds_qty_positive": "qty > 0",
    "ck_holds_state": "state IN ('active', 'released', 'expired', 'committed', 'reverted')",
}


def upgrade() -> None:
    for name, cond in POOL_CHECKS.items():
        op.create_check_constraint(name, "stock_pools", cond, schema="inventory")
    for name, cond in HOLD_CHECKS.items():
        op.create_check_constraint(name, "holds", cond, schema="inventory")


def downgrade() -> None:
    for name in HOLD_CHECKS:
        op.drop_constraint(name, "holds", schema="inventory", type_="check")
    for name in POOL_CHECKS:
        op.drop_constraint(name, "stock_pools", schema="inventory", type_="check")
