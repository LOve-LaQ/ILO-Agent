# Models - GitHub Trending 官方日榜快照
"""每天归档一次 github.com/trending 页面，作为「日收藏增长榜」的真相源。

- 粒度：`(day, scope)` 一天一条，`items` 是 25 条左右的 JSONB 数组
- 体量：约 8~15KB/天，一年 < 5MB —— 所以这里存的是「官方已产出的一小份榜单」，
  不是全库仓库的 star 快照
- 口径：`stars_today` 是 GitHub 页面自己算好的当日增星数，直接沿用、不重算
- `day` 统一用 UTC 日期（GitHub 换榜时间对齐 UTC），避免北京时间跨天对不上
"""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Integer, PrimaryKeyConstraint, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base

# 受控词表：all=全语言榜，zh=中文社区榜（spoken_language_code=zh）
TRENDING_SCOPES = ("all", "zh")


class TrendingSnapshot(Base):
    """某天某个 scope 的 GitHub Trending 页面快照"""

    __tablename__ = "trending_daily_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("day", "scope", name="pk_trending_daily_snapshots"),
    )

    day: Mapped[date] = mapped_column(Date, nullable=False)
    scope: Mapped[str] = mapped_column(String(8), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    items: Mapped[list] = mapped_column(JSONB, nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 解析规则变更时递增，便于事后区分不同版本抓到的快照
    parser_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
