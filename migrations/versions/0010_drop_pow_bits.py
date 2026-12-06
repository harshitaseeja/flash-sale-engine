"""Drop: proof-of-work difficulty for joining the queue (ADR-0017). 0 = off.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "drops",
        sa.Column("pow_bits", sa.Integer(), nullable=False, server_default="18"),
        schema="drop",
    )


def downgrade() -> None:
    op.drop_column("drops", "pow_bits", schema="drop")
