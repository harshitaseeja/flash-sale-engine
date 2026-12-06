"""Checkout: the Reservation aggregate, one row per reservation (ADR-0015).

Attempts and obligations are part of the aggregate, so they're stored with it (JSONB, text[]):
the aggregate is loaded and saved as a unit, with an optimistic `version`.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIVE = "state IN ('held', 'payment_pending', 'capturing')"


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS checkout")
    op.create_table(
        "reservations",
        sa.Column("reservation_id", sa.Uuid(), primary_key=True),
        sa.Column("drop_id", sa.Uuid(), nullable=False),
        sa.Column("buyer_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("hold_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("unit_price_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("release_reason", sa.Text(), nullable=True),
        sa.Column("details", JSONB(), nullable=True),
        sa.Column("attempts", JSONB(), nullable=False, server_default="[]"),
        sa.Column("committed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("obligations", ARRAY(sa.Text()), nullable=False, server_default="{}"),
        sa.Column("details_deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payment_window_s", sa.Integer(), nullable=False),
        sa.Column("payment_deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "state IN ('held','payment_pending','capturing','confirmed','released','failed')",
            name="ck_reservations_state",
        ),
        sa.CheckConstraint("qty > 0", name="ck_reservations_qty"),
        sa.UniqueConstraint("buyer_id", "idempotency_key", name="uq_reservations_request"),
        schema="checkout",
    )
    # One active reservation per buyer per drop (ADR-0003): the database is the referee.
    op.create_index(
        "uq_reservations_one_active",
        "reservations",
        ["drop_id", "buyer_id"],
        unique=True,
        schema="checkout",
        postgresql_where=sa.text(ACTIVE),
    )
    op.create_index(
        "ix_reservations_due",
        "reservations",
        ["due_at"],
        schema="checkout",
        postgresql_where=sa.text("due_at IS NOT NULL"),
    )
    op.create_index(
        "ix_reservations_buyer", "reservations", ["drop_id", "buyer_id"], schema="checkout"
    )


def downgrade() -> None:
    op.drop_table("reservations", schema="checkout")
    op.execute("DROP SCHEMA IF EXISTS checkout")
