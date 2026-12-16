# HFPapersFetcher - Hugging Face Daily Papers 抓取器
"""抓取 Hugging Face 每日论文（社区投票筛选的热门 AI 论文）。

与 `lab_blog_fetcher` 的 arXiv RSS 不同，这里拿的是**社区热度榜**：
每天由 HF 编辑挑选 + 社区点赞（upvotes）排序，噪声比按类目拉最新论文低得多。
接口直接返回 JSON（标题、摘要、关键词、点赞数），不需要解析 RSS / HTML。

产物字段与 ArticleFetcher / LabBlogFetcher 完全一致，因此去重 / 摘要 / 溯源 /
向量入库 / 来源筛选全链路零改动。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from loguru import logger

from src.core.resilience import RETRY_ON_NETWORK, with_retry

HF_PAPERS_API = "https://huggingface.co/api/daily_papers"
HF_PAPER_PAGE = "https://huggingface.co/papers"
SOURCE_NAME = "Hugging Face Papers"
SOURCE_PLATFORM = "hf_papers"


def _clean(text: Optional[str], limit: int = 500) -> str:
    return " ".join(str(text or "").split())[:limit]


def parse_daily_papers(
    payload: Any,
    per_day: int = 5,
    collected_at: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """把 HF 每日论文接口的 JSON 映射成卡片原始条目（纯函数，便于离线单测）"""
    if not isinstance(payload, list):
        return []
    collected_at = collected_at or datetime.now(timezone.utc).isoformat()
    items: List[Dict[str, Any]] = []
    seen: set[str] = set()

    for entry in payload:
        if not isinstance(entry, dict):
            continue
        paper = entry.get("paper") if isinstance(entry.get("paper"), dict) else {}
        paper_id = str(paper.get("id") or entry.get("id") or "").strip()
        title = _clean(paper.get("title") or entry.get("title"), 300)
        if not paper_id or not title:
            continue
        item_id = f"hfpaper-{paper_id}"
        if item_id in seen:
            continue
        seen.add(item_id)

        link = f"{HF_PAPER_PAGE}/{paper_id}"
        description = _clean(paper.get("summary") or entry.get("summary"))
        raw = description or title
        keywords = paper.get("ai_keywords") or []
        tags = [str(k) for k in keywords[:4]] if isinstance(keywords, list) else []
        items.append(
            {
                "id": item_id,
                "type": "article",
                "title": title,
                "summary": raw,
                "link": link,
                "source": SOURCE_NAME,
                "score": int(paper.get("upvotes") or entry.get("upvotes") or 0),
                "comments": int(entry.get("numComments") or 0),
                "published_at": paper.get("publishedAt") or entry.get("publishedAt"),
                "tags": tags or ["ai_labs", "hf_papers"],
                "core_concepts": [],
                "feed_kind": "paper",
                "official_source": True,
                "source_platform": SOURCE_PLATFORM,
                "source_url": link,
                "raw_description": description,
                "collected_at": collected_at,
            }
        )
        if len(items) >= max(1, per_day):
            break
    return items


class HFPaperFetcher:
    """HF Daily Papers 抓取器：复用 ArticleFetcher 的 httpx 客户端"""

    def __init__(self, client: httpx.AsyncClient, per_day: int = 5):
        self.client = client
        self.per_day = max(1, per_day)

    async def fetch(self) -> List[Dict[str, Any]]:
        try:
            resp = await with_retry(
                lambda: self.client.get(HF_PAPERS_API, params={"limit": self.per_day}),
                attempts=2,
                base_delay=1.0,
                retry_on=RETRY_ON_NETWORK,
                label="hf_daily_papers",
            )
            resp.raise_for_status()
            return parse_daily_papers(resp.json(), per_day=self.per_day)
        except Exception as exc:  # noqa: BLE001 - 单源失败不影响其他平台
            logger.warning(f"[WARN] Hugging Face Daily Papers 抓取失败: {exc}")
            return []
