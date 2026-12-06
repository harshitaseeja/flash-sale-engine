"""Inventory's tables, in its own Postgres schema (ADR-0005 rule 1: schema per context).

Migration 0002 (M1) adds CHECK constraints: counters non-negative and adding up to `total`,
`qty > 0`, and a known `state`. They live in the migrations, not here, because this module only
describes columns for queries.
"""

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, MetaData, Table, Text, Uuid
from sqlalchemy.sql import func

SCHEMA = "inventory"
metadata = MetaData(schema=SCHEMA)

stock_pools = Table(
    "stock_pools",
    metadata,
    Column("drop_id", Uuid, primary_key=True),
    Column("total", Integer, nullable=False),
    Column("available", Integer, nullable=False),
    Column("held", Integer, nullable=False),
    Column("sold", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

holds = Table(
    "holds",
    metadata,
    Column("hold_id", Uuid, primary_key=True),
    Column("drop_id", Uuid, ForeignKey(stock_pools.c.drop_id), nullable=False),
    Column("qty", Integer, nullable=False),
    Column("state", Text, nullable=False),
    Column("lease_until", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("ix_holds_drop_state_lease", "drop_id", "state", "lease_until"),
)
