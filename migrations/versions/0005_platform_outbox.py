"""Platform: the transactional outbox (M3, decision log D-015).

A context writes its state change and an outbox row in ONE transaction; the relay delivers the
row to handlers afterwards (at least once) and deletes it.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS platform")
    op.create_table(
        "outbox",
        sa.Column("event_id", sa.Uuid(), primary_key=True),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        # When it may next be claimed: now if new, later if leased or backing off.
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        schema="platform",
    )
    op.create_index("ix_outbox_due", "outbox", ["available_at", "created_at"], schema="platform")


def downgrade() -> None:
    op.drop_table("outbox", schema="platform")
    op.execute("DROP SCHEMA IF EXISTS platform")
