# Models - 兴趣画像
"""用户兴趣画像（个性化推送）。

一行一个用户，`vector` 是「最近感兴趣的技术方向」的加权中心向量：

- **为什么存 JSONB 而不是 pgvector 列**：本项目的向量检索在 Qdrant，画像只在应用侧
  算一次余弦，不需要 ANN 索引；为一张表引入 pgvector 扩展与依赖不划算。
- **`embedding_model` 是复合指纹**：`模型指纹|候选集签名`。前半段在更换 embedding
  提供方/模型后变化（语义空间不同，拿新向量比旧画像是错配）；后半段是构建时 top-N
  候选 id 列表的哈希，用户兴趣迁移、候选集变化时随之变化。两段任一不同，画像作废重算。
- **`source_card_count`** 只作诊断记录（构建时用了多少张卡片），**不参与复用判定**：
  候选数受 `interest_profile_max_candidates` 封顶，重度用户恒定在上限，拿它当指纹会
  让画像永久冻结。
"""

import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, updated_at_column


class UserInterestProfile(Base):
    """用户兴趣向量（user_id 即主键，一人一行）"""

    __tablename__ = "user_interest_profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # 加权平均后 L2 归一化的 float 列表（JSONB 存，长度 = 写入时的 VECTOR_SIZE）
    vector: Mapped[list] = mapped_column(JSONB, nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(64), nullable=False)
    source_card_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = updated_at_column()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<UserInterestProfile {self.user_id} cards={self.source_card_count}>"
