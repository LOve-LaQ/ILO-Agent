"""add readme translations

Revision ID: c4f7a2d9e6b1
Revises: a8c3f1e6b2d7
Create Date: 2026-12-17
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c4f7a2d9e6b1"
down_revision: Union[str, Sequence[str], None] = "a8c3f1e6b2d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "readme_translations",
        sa.Column("item_id", sa.String(length=64), nullable=False),
        sa.Column("source_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("content_zh", sa.Text(), nullable=False),
        sa.Column("engine", sa.String(length=64), nullable=False),
        sa.Column("mode", sa.String(length=32), nullable=False, server_default="body_headings"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="done"),
        sa.Column("source_chars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("translated_source_chars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("zh_chars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("translated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("item_id", name="pk_readme_translations"),
    )


def downgrade() -> None:
    op.drop_table("readme_translations")
