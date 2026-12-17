# Models - README 逐段中文译文
"""把英文 README 主体**逐段翻译**成中文，存成独立表。

【与 `collection_records.content_digest_zh` 的区别 —— 必须分开看】
- `content_digest_zh`：模型生成的「AI 中文导读」（概要，不是原文），落在卡片真相源表上，
  UI 上标为「AI 中文导读」；
- `readme_translations.content_zh`：对 README 原文的**逐段译文**（保结构、保链接、保代码块），
  默认作为「中文阅读视图」展示，UI 上标为「中文译文」，并可一键切回英文原文。
两者来源、生成方式、信任级别都不同，因此**不共用字段、不共用表**，展示层也必须用不同标签。

【为什么不覆盖 `collection_records.raw_content`】
原文快照是采集时刻的定稿事实，译文一旦覆盖就再也切不回英文原文，也无法核对翻译质量。
所以这里只存译文，`raw_content` 保持原样，前端默认渲染中文、可切换英文。

【为什么不存全文而是「主体 + 标题结构」】
README 后半段多为贡献指南、许可证、贡献者名单，翻译价值低但体量占比高。
任务包在 `meta` 里记录预算（budget）、停在哪（stopped_at：budget / appendix / None）、
哪些附录章节被跳过（appendix_skipped），便于回溯「这篇译文覆盖到哪里」。
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base

# 译文来源（受控词表）：由谁产出的译文，必须可区分
# - workbuddy-assistant：助手直接逐段翻译（脚本只负责切分/校验/落库，不调任何翻译 API）
TRANSLATION_ENGINES = ("workbuddy-assistant",)

# 译文覆盖模式（受控词表）：
# - body_headings：翻译 README 主体（正文字符预算内）+ 标题结构；附录/贡献/许可不翻
TRANSLATION_MODES = ("body_headings",)

# 译文状态（受控词表）：当前只落「done」；预留后续 replace / failed 等状态
TRANSLATION_STATUSES = ("done",)


class ReadmeTranslation(Base):
    """一张卡片的 README 逐段中文译文（item_id 唯一，幂等键 = item_id + source_fingerprint）"""

    __tablename__ = "readme_translations"

    # 与 collection_records.item_id 一致（gh-123 ...）
    item_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 绑定「这份译文译的是哪一版原文」：sha 优先，raw CDN 无 sha 时退回内容 md5
    # （与 collection_service._content_fingerprint 同口径）。原文一变指纹就变，
    # 导入时按 (item_id, source_fingerprint) 判断是否已译过，实现幂等。
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    # 译文 Markdown（保持原文标题层级 / 列表 / 表格 / 代码块结构）
    content_zh: Mapped[str] = mapped_column(Text, nullable=False)

    # 译文来源与状态（可追踪三件套）
    engine: Mapped[str] = mapped_column(String(64), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False, default="body_headings")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="done")

    # 体量记录：原文总字符数 / 被翻译部分的原文字符数 / 译文字符数
    source_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    translated_source_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    zh_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # 过程元信息：batch / budget / translated_units / total_units / stopped_at /
    # appendix_skipped / engine_version / previous_fingerprint ...
    meta: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    translated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<ReadmeTranslation {self.item_id} {self.engine} {self.status}>"
