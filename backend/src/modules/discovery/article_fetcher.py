# ArticleFetcher - 技术文章抓取器
"""
从全球几大活跃技术社区抓取热门技术文章：
- Hacker News（Y Combinator）
- Lobsters
- dev.to
- Stack Overflow
- AI 实验室 / 模型公司官方博客与论文（OpenAI、Anthropic、DeepMind、arXiv 等）

数据流:
[多平台 API + 官方 RSS] -> [ArticleFetcher] -> [通义千问中文摘要] -> [Qdrant 知识库 type=article]
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Any

import httpx

from src.core.config import settings
from src.core.resilience import RETRY_ON_NETWORK, with_retry

HN_URL = "https://hn.algolia.com/api/v1"
LOBSTERS_URL = "https://lobste.rs/hottest.json"
DEVTO_URL = "https://dev.to/api/articles"
SO_URL = "https://api.stackexchange.com/2.3/questions"

# time_range 到各平台参数的映射
DEVTO_TOP = {"day": 1, "week": 7, "month": 30}
SO_SORT = {"day": "hot", "week": "week", "month": "month"}


def _provenance(platform: str, url: str, raw_description: str) -> Dict[str, Any]:
    """构造溯源字段（阶段 3 内容溯源）

    必须在摘要生成前调用并塞进卡片，否则 LLM 改写 `summary` 之后原文就找不回来了。
    """
    return {
        "source_platform": platform,
        "source_url": url,
        "raw_description": raw_description,
        "collected_at": datetime.now(timezone.utc).isoformat(),
    }


class ArticleFetcher:
    """多平台技术文章抓取器（单个平台失败不影响其他）"""

    def __init__(self):
        self.client = httpx.AsyncClient(
            timeout=settings.fetch_timeout,
            headers={"User-Agent": "ilo-agent-demo/1.0"},
        )

    async def _get(self, url: str, params: dict | None = None) -> httpx.Response:
        """带重试的 GET。

        外网抓取抖动最常见（DNS 抖动、连接被重置、读超时），一次失败就判定该平台
        不可用过于激进。只重试网络层瞬时故障；HTTP 4xx/5xx 仍由调用方的
        raise_for_status() 处理，保持「单个平台失败不影响其他平台」的既有语义。
        """
        return await with_retry(
            lambda: self.client.get(url, params=params),
            attempts=2,
            base_delay=1.0,
            retry_on=RETRY_ON_NETWORK,
            label="article_fetch",
        )

    async def fetch_articles(
        self,
        per_platform: int = 10,
        time_range: str = "day",
        lab_per_feed: int = 3,
        hf_papers: int = 5,
    ) -> List[Dict[str, Any]]:
        """并发抓取各平台热门文章，time_range: day/week/month

        lab_per_feed 控制每个官方 feed 取几条；传 0 可关闭实验室源
        （省 LLM 摘要开销），定时任务与手动抓取都走这个默认值。
        hf_papers 控制 Hugging Face 每日论文取几条；传 0 可关闭。
        """
        # 惰性 import：lab_blog_fetcher / hf_papers_fetcher 与本模块共用同一套
        # 溯源字段契约，放在函数内可避免模块互相 import。
        from src.modules.discovery.hf_papers_fetcher import HFPaperFetcher
        from src.modules.discovery.lab_blog_fetcher import LabBlogFetcher

        tasks = [
            self._hn(per_platform, time_range),
            self._lobsters(per_platform),
            self._devto(per_platform, time_range),
            self._stackoverflow(per_platform, time_range),
        ]
        if lab_per_feed > 0:
            tasks.append(
                LabBlogFetcher(self.client, per_feed=lab_per_feed).fetch()
            )
        if hf_papers > 0:
            tasks.append(HFPaperFetcher(self.client, per_day=hf_papers).fetch())
        results = await asyncio.gather(*tasks, return_exceptions=True)
        items = []
        for r in results:
            if isinstance(r, list):
                items.extend(r)
            else:
                print(f"[WARN] 某平台抓取失败: {r}")
        return items

    async def _hn(self, n: int, time_range: str) -> List[Dict[str, Any]]:
        now = datetime.now(timezone.utc)
        if time_range == "day":
            url = f"{HN_URL}/search"
            params = {"tags": "front_page", "hitsPerPage": n}
        else:
            days = 7 if time_range == "week" else 30
            ts = int((now - timedelta(days=days)).timestamp())
            url = f"{HN_URL}/search_by_date"
            params = {"query": "", "tags": "story", "hitsPerPage": n, "numericFilters": f"created_at_i>{ts}"}
        resp = await self._get(url, params=params)
        resp.raise_for_status()
        items = []
        for h in resp.json().get("hits", []):
            title = h.get("title") or h.get("story_title") or ""
            if not title:
                continue
            link = h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"
            raw = (h.get("story_text") or "").strip()[:500]
            items.append({
                "id": f"hn-{h['objectID']}",
                "type": "article",
                "title": title,
                "summary": raw,
                "link": link,
                "source": "Hacker News",
                "score": h.get("points") or 0,
                "comments": h.get("num_comments") or 0,
                "published_at": h.get("created_at"),
                "tags": [],
                "core_concepts": [],
                **_provenance("hackernews", link, raw),
            })
        return items

    async def _lobsters(self, n: int) -> List[Dict[str, Any]]:
        resp = await self._get(LOBSTERS_URL)
        resp.raise_for_status()
        items = []
        for a in resp.json()[:n]:
            link = a.get("url", "")
            raw = a.get("description") or ""
            items.append({
                "id": f"lob-{a.get('short_id')}",
                "type": "article",
                "title": a.get("title", ""),
                "summary": raw,
                "link": link,
                "source": "Lobsters",
                "score": a.get("score") or 0,
                "comments": a.get("comment_count") or 0,
                "published_at": a.get("created_at"),
                "tags": (a.get("tags") or [])[:4],
                "core_concepts": [],
                **_provenance("lobsters", link, raw),
            })
        return items

    async def _devto(self, n: int, time_range: str) -> List[Dict[str, Any]]:
        top = DEVTO_TOP.get(time_range, 7)
        resp = await self._get(DEVTO_URL, params={"top": top, "per_page": n})
        resp.raise_for_status()
        items = []
        for a in resp.json():
            link = a.get("url", "")
            raw = a.get("description") or ""
            items.append({
                "id": f"dev-{a['id']}",
                "type": "article",
                "title": a.get("title", ""),
                "summary": raw,
                "link": link,
                "source": "dev.to",
                "score": a.get("positive_reactions_count") or 0,
                "comments": a.get("comments_count") or 0,
                "published_at": a.get("published_at"),
                "tags": (a.get("tag_list") or [])[:4],
                "core_concepts": [],
                **_provenance("devto", link, raw),
            })
        return items

    async def _stackoverflow(self, n: int, time_range: str) -> List[Dict[str, Any]]:
        sort = SO_SORT.get(time_range, "hot")
        resp = await self._get(SO_URL, params={
            "order": "desc", "sort": sort, "site": "stackoverflow", "pagesize": n,
        })
        resp.raise_for_status()
        items = []
        for q in resp.json().get("items", []):
            link = q.get("link", "")
            items.append({
                "id": f"so-{q['question_id']}",
                "type": "article",
                "title": q.get("title", ""),
                "summary": "",
                "link": link,
                "source": "Stack Overflow",
                "score": q.get("score") or 0,
                "comments": q.get("answer_count") or 0,
                "published_at": datetime.fromtimestamp(q.get("creation_date", 0), tz=timezone.utc).isoformat(),
                "tags": (q.get("tags") or [])[:4],
                "core_concepts": [],
                # Stack Exchange 的 question 接口不返回正文，原文只能留空（不编造）
                **_provenance("stackoverflow", link, ""),
            })
        return items

    async def close(self):
        await self.client.aclose()
