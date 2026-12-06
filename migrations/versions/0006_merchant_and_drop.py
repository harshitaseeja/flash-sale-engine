"""Merchant and Drop contexts, each in its own schema (M3).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS merchant")
    op.create_table(
        "merchants",
        sa.Column("merchant_id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        # SHA-256 of the API key; the key itself is shown once and never stored (D-016).
        sa.Column("api_key_hash", sa.LargeBinary(), nullable=False, unique=True),
        # Dev-grade: plain bytes. Production: envelope-encrypted under KMS (ADR-0008).
        sa.Column("buyer_token_secret", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        schema="merchant",
    )
    op.execute("CREATE SCHEMA IF NOT EXISTS drop")
    op.create_table(
        "drops",
        sa.Column("drop_id", sa.Uuid(), primary_key=True),
        sa.Column("merchant_id", sa.Uuid(), nullable=False),  # no FK: other context's schema
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("total_units", sa.Integer(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_units_per_order", sa.Integer(), nullable=False),
        sa.Column("max_units_per_buyer", sa.Integer(), nullable=False),
        sa.Column("details_minutes", sa.Integer(), nullable=False),
        sa.Column("payment_minutes", sa.Integer(), nullable=False),
        sa.Column("release_rate_per_s", sa.Integer(), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("state IN ('draft', 'scheduled', 'ended')", name="ck_drops_state"),
        sa.CheckConstraint(
            "max_units_per_buyer >= max_units_per_order", name="ck_drops_buyer_limit"
        ),
        schema="drop",
    )
    op.create_index("ix_drops_merchant", "drops", ["merchant_id"], schema="drop")


def downgrade() -> None:
    op.drop_table("drops", schema="drop")
    op.execute("DROP SCHEMA IF EXISTS drop")
    op.drop_table("merchants", schema="merchant")
    op.execute("DROP SCHEMA IF EXISTS merchant")
