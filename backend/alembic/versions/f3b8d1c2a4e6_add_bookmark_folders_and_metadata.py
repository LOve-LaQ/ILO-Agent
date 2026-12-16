"""add bookmark folders and bookmark metadata

收藏整理能力（单分类 + 备注 + 待看/已读）：

- 新表 `bookmark_folders`：用户自定义分类，`(user_id, name)` 唯一；
- `user_bookmarks` 增加 `folder_id`（可空 = 未分类；删除分类时 SET NULL）、
  `note`（收藏备注）、`status`（unread 待看 / read 已读，默认 unread）。

存量收藏不需要回填：新列默认就是「未分类 + 无备注 + 待看」，语义正确。

Revision ID: f3b8d1c2a4e6
Revises: e4b8c2d6a1f3
Create Date: 2026-12-16

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "f3b8d1c2a4e6"
down_revision: Union[str, Sequence[str], None] = "e4b8c2d6a1f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "bookmark_folders",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_bookmark_folders_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_bookmark_folders")),
        sa.UniqueConstraint(
            "user_id", "name", name="uq_bookmark_folders_user_id_name"
        ),
    )
    op.create_index(
        op.f("ix_bookmark_folders_user_id"), "bookmark_folders", ["user_id"], unique=False
    )

    op.add_column("user_bookmarks", sa.Column("folder_id", sa.UUID(), nullable=True))
    op.add_column("user_bookmarks", sa.Column("note", sa.Text(), nullable=True))
    op.add_column(
        "user_bookmarks",
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="unread",
            nullable=False,
        ),
    )
    op.create_foreign_key(
        op.f("fk_user_bookmarks_folder_id_bookmark_folders"),
        "user_bookmarks",
        "bookmark_folders",
        ["folder_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        op.f("ix_user_bookmarks_folder_id"), "user_bookmarks", ["folder_id"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_user_bookmarks_folder_id"), table_name="user_bookmarks")
    op.drop_constraint(
        op.f("fk_user_bookmarks_folder_id_bookmark_folders"),
        "user_bookmarks",
        type_="foreignkey",
    )
    op.drop_column("user_bookmarks", "status")
    op.drop_column("user_bookmarks", "note")
    op.drop_column("user_bookmarks", "folder_id")
    op.drop_index(op.f("ix_bookmark_folders_user_id"), table_name="bookmark_folders")
    op.drop_table("bookmark_folders")
