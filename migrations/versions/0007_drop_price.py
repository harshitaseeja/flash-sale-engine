"""Drop: the product price snapshot (ADR-0008, ADR-0015 section 5). Minor units, never floats.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "drops",
        sa.Column("unit_price_minor", sa.BigInteger(), nullable=False, server_default="0"),
        schema="drop",
    )
    op.add_column(
        "drops",
        sa.Column("currency", sa.Text(), nullable=False, server_default="INR"),
        schema="drop",
    )


def downgrade() -> None:
    op.drop_column("drops", "currency", schema="drop")
    op.drop_column("drops", "unit_price_minor", schema="drop")
