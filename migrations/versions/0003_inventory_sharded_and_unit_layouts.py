"""Inventory: two more storage layouts for M2 (sharded counter rows, and row-per-unit).

A pool's `layout` says where its live counters are:
  - single:  the counters on stock_pools itself (M1, ADR-0011)
  - sharded: N rows in stock_shards; stock_pools is only the header (total)
  - units:   one row per unit in stock_units; counts are derived, there is no counter row at all
For non-single layouts the header's counters stay 0, so the balance check applies only to 'single'.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "stock_pools",
        sa.Column("layout", sa.Text(), nullable=False, server_default="single"),
        schema="inventory",
    )
    op.create_check_constraint(
        "ck_stock_pools_layout",
        "stock_pools",
        "layout IN ('single', 'sharded', 'units')",
        schema="inventory",
    )
    op.drop_constraint("ck_stock_pools_balance", "stock_pools", schema="inventory", type_="check")
    op.create_check_constraint(
        "ck_stock_pools_balance",
        "stock_pools",
        "layout <> 'single' OR available + held + sold = total",
        schema="inventory",
    )

    op.create_table(
        "stock_shards",
        sa.Column("drop_id", sa.Uuid(), nullable=False),
        sa.Column("shard", sa.Integer(), nullable=False),
        sa.Column("available", sa.Integer(), nullable=False),
        sa.Column("held", sa.Integer(), nullable=False),
        sa.Column("sold", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("drop_id", "shard"),
        sa.ForeignKeyConstraint(["drop_id"], ["inventory.stock_pools.drop_id"]),
        sa.CheckConstraint(
            "available >= 0 AND held >= 0 AND sold >= 0", name="ck_stock_shards_non_negative"
        ),
        schema="inventory",
    )
    op.create_table(
        "hold_allocations",
        sa.Column("hold_id", sa.Uuid(), nullable=False),
        sa.Column("shard", sa.Integer(), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("hold_id", "shard"),
        sa.ForeignKeyConstraint(["hold_id"], ["inventory.holds.hold_id"]),
        sa.CheckConstraint("qty > 0", name="ck_hold_allocations_qty_positive"),
        schema="inventory",
    )
    op.create_table(
        "stock_units",
        sa.Column("drop_id", sa.Uuid(), nullable=False),
        sa.Column("unit_no", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("hold_id", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("drop_id", "unit_no"),
        sa.ForeignKeyConstraint(["drop_id"], ["inventory.stock_pools.drop_id"]),
        sa.CheckConstraint(
            "(state = 'available' AND hold_id IS NULL)"
            " OR (state IN ('held', 'sold') AND hold_id IS NOT NULL)",
            name="ck_stock_units_state",
        ),
        schema="inventory",
    )
    # The free list: only available units are indexed, so finding one stays cheap at any stock.
    op.create_index(
        "ix_stock_units_free",
        "stock_units",
        ["drop_id", "unit_no"],
        schema="inventory",
        postgresql_where=sa.text("state = 'available'"),
    )
    op.create_index("ix_stock_units_hold", "stock_units", ["hold_id"], schema="inventory")


def downgrade() -> None:
    op.drop_table("stock_units", schema="inventory")
    op.drop_table("hold_allocations", schema="inventory")
    op.drop_table("stock_shards", schema="inventory")
    op.drop_constraint("ck_stock_pools_balance", "stock_pools", schema="inventory", type_="check")
    op.create_check_constraint(
        "ck_stock_pools_balance",
        "stock_pools",
        "available + held + sold = total",
        schema="inventory",
    )
    op.drop_constraint("ck_stock_pools_layout", "stock_pools", schema="inventory", type_="check")
    op.drop_column("stock_pools", "layout", schema="inventory")
