"""Inventory: index for the lease sweeper (M2).

The sweeper asks "which drops have active holds whose lease has ended?" across ALL drops. The
existing (drop_id, state, lease_until) index serves per-drop questions; this partial index
contains only active holds, ordered by lease end, so the global question reads a few entries.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_holds_active_lease",
        "holds",
        ["lease_until", "drop_id"],
        schema="inventory",
        postgresql_where=sa.text("state = 'active'"),
    )


def downgrade() -> None:
    op.drop_index("ix_holds_active_lease", "holds", schema="inventory")
