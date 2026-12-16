"""add user interest topics and onboarding timestamp

Revision ID: b7e4c2d9a1f5
Revises: f3b8d1c2a4e6
Create Date: 2026-12-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7e4c2d9a1f5"
down_revision: Union[str, Sequence[str], None] = "f3b8d1c2a4e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "interest_topics",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "users",
        sa.Column("onboarded_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 存量账号（含管理员 / 演示号）视为已完成引导：只有迁移之后新注册的账号
    # 才会进 onboarding 页，避免老用户一登录就被弹去选兴趣。
    op.execute(
        "UPDATE users SET onboarded_at = COALESCE(created_at, now()) "
        "WHERE onboarded_at IS NULL"
    )


def downgrade() -> None:
    op.drop_column("users", "onboarded_at")
    op.drop_column("users", "interest_topics")
