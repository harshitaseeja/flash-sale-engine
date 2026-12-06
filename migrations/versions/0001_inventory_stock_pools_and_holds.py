"""Inventory: stock pools and holds (M0, no CHECK constraints on purpose).

Revision ID: 0001
Revises:
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS inventory")
    op.create_table(
        "stock_pools",
        sa.Column("drop_id", sa.Uuid(), primary_key=True),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("available", sa.Integer(), nullable=False),
        sa.Column("held", sa.Integer(), nullable=False),
        sa.Column("sold", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        schema="inventory",
    )
    op.create_table(
        "holds",
        sa.Column("hold_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "drop_id", sa.Uuid(), sa.ForeignKey("inventory.stock_pools.drop_id"), nullable=False
        ),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        schema="inventory",
    )
    op.create_index(
        "ix_holds_drop_state_lease",
        "holds",
        ["drop_id", "state", "lease_until"],
        schema="inventory",
    )


def downgrade() -> None:
    op.drop_table("holds", schema="inventory")
    op.drop_table("stock_pools", schema="inventory")
    op.execute("DROP SCHEMA IF EXISTS inventory")
