"""add collection_batches.stats

一次采集的「细分统计」需要独立落库：`status` 只能表达 succeeded / partial / failed，
但富化（补 README 原文快照）的失败被刻意设计成**不影响采集**，所以无论 50 张全抓到
还是 0 张抓到，批次都是 succeeded。

这正是「README 消失了半年没人发现」的结构性原因：系统知道发生了什么，却没有任何
一处把它记下来。加一列 `stats`，让每次采集都留下 `{"readme_target": 50,
"readme_filled": 47}`，失败率就能被界面直接展示，不需要任何人手动去点一次检测。

两列都可空、不回填存量：历史批次本来就没有这项观测，编一个 0 进去等于制造假数据。

Revision ID: e4b8c2d6a1f3
Revises: c9f1a4d7e2b8
Create Date: 2026-11-23

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e4b8c2d6a1f3"
down_revision: Union[str, Sequence[str], None] = "c9f1a4d7e2b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "collection_batches",
        sa.Column("stats", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("collection_batches", "stats")
