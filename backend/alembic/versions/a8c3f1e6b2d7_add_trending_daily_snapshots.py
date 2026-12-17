"""add trending daily snapshots

Revision ID: a8c3f1e6b2d7
Revises: b7e4c2d9a1f5
Create Date: 2026-12-17
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a8c3f1e6b2d7"
down_revision: Union[str, Sequence[str], None] = "b7e4c2d9a1f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "trending_daily_snapshots",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("scope", sa.String(length=8), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("items", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("parser_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("day", "scope", name="pk_trending_daily_snapshots"),
    )


def downgrade() -> None:
    op.drop_table("trending_daily_snapshots")
