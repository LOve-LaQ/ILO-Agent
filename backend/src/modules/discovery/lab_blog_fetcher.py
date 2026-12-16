# LabBlogFetcher - AI 实验室 / 模型公司官方博客与论文抓取器
"""
把全球主要 AI 公司的官方技术博客、研究博客与论文 feed 接入「文章栏」。

数据流:
[官方 RSS / 社区镜像 RSS] -> [LabBlogFetcher] -> [ArticleFetcher]
    -> [通义千问中文摘要] -> [Qdrant 知识库 type=article]

设计取舍:
- 不用 feedparser：本项目在 Python 3.13 上踩过 `cgi` 模块移除导致的兼容坑，
  而这里只需要标题/链接/摘要三个字段，标准库 ElementTree 足够，少一个依赖少一类坑。
- 优先官方 RSS；Anthropic / Meta 等不提供 feed 的公司，用社区维护的镜像
  （Olshansk/rss-feeds，每小时生成一次），避免自己维护 HTML 爬虫。
- 单源失败不影响其他源：沿用 ArticleFetcher 的 gather(return_exceptions=True) 语义。
- 输出字段与 ArticleFetcher 完全一致，因此去重 / 摘要 / 溯源 / 入库全链路零改动。
"""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree as ET

import httpx
from loguru import logger

from src.core.resilience import RETRY_ON_NETWORK, with_retry

# 社区镜像 feed 的根地址。这些公司不出官方 RSS，但这套 feed  hourly 生成，
# 比自己解析它们的 SPA 页面稳定得多（Meta 的页面甚至会对浏览器返回空壳）。
_MIRROR = "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds"
# raw.githubusercontent.com 在部分代理下被拦（502 / 连接重置）；
# ghproxy 是同一批文件的可读镜像，实测 200，内容与原地址逐字节一致。
_PROXY_MIRROR = (
    "https://ghproxy.net/https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds"
)

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class FeedSource:
    """一条 feed 的登记信息。key 同时用作卡片标签和去重前缀的来源。"""

    key: str
    name: str
    url: str
    # blog = 公司/实验室技术博客；paper = 论文聚合（arXiv）
    kind: str = "blog"
    # 官方源 vs 社区镜像，仅用于展示，不影响抓取
    official: bool = True
    # 主源不可达时的备用地址（如国内镜像）。只换 URL，卡片身份仍按 link 算
    fallback_url: Optional[str] = None


# 源清单刻意放在代码里而不是配置文件：这是运营数据，改动频率低，
# 放代码里能进 git diff、能 review，也省掉一层配置解析。
LAB_FEEDS: tuple[FeedSource, ...] = (
    # ---- 一线模型公司 / 实验室：官方 RSS ----
    FeedSource("openai", "OpenAI", "https://openai.com/news/rss.xml"),
    FeedSource("deepmind", "Google DeepMind", "https://deepmind.google/blog/rss.xml"),
    FeedSource("google_research", "Google Research", "https://research.google/blog/rss/"),
    # hf-mirror 是国内可达的镜像：主站在部分网络下 502，备用地址实测 200
    FeedSource(
        "huggingface",
        "Hugging Face",
        "https://huggingface.co/blog/feed.xml",
        fallback_url="https://hf-mirror.com/blog/feed.xml",
    ),
    FeedSource("mistral", "Mistral AI", "https://mistral.ai/news/rss"),
    FeedSource(
        "microsoft_research",
        "Microsoft Research",
        "https://www.microsoft.com/en-us/research/feed/",
    ),
    FeedSource("nvidia", "NVIDIA", "https://blogs.nvidia.com/feed/"),
    FeedSource("aws_ml", "AWS Machine Learning", "https://aws.amazon.com/blogs/machine-learning/feed/"),
    FeedSource("bair", "BAIR", "https://bair.berkeley.edu/blog/feed.xml"),
    # ---- 无官方 feed 的一线公司：社区镜像 ----
    FeedSource(
        "anthropic", "Anthropic", f"{_PROXY_MIRROR}/feed_anthropic_news.xml", official=False,
        fallback_url=f"{_MIRROR}/feed_anthropic_news.xml",
    ),
    FeedSource(
        "anthropic_research",
        "Anthropic Research",
        f"{_PROXY_MIRROR}/feed_anthropic_research.xml",
        official=False,
        fallback_url=f"{_MIRROR}/feed_anthropic_research.xml",
    ),
    FeedSource(
        "anthropic_eng",
        "Anthropic Engineering",
        f"{_PROXY_MIRROR}/feed_anthropic_engineering.xml",
        official=False,
        fallback_url=f"{_MIRROR}/feed_anthropic_engineering.xml",
    ),
    FeedSource(
        "meta_ai", "Meta AI", f"{_PROXY_MIRROR}/feed_meta_ai.xml", official=False,
        fallback_url=f"{_MIRROR}/feed_meta_ai.xml",
    ),
    FeedSource(
        "cohere", "Cohere", f"{_PROXY_MIRROR}/feed_cohere.xml", official=False,
        fallback_url=f"{_MIRROR}/feed_cohere.xml",
    ),
    FeedSource(
        "ollama", "Ollama", f"{_PROXY_MIRROR}/feed_ollama.xml", official=False,
        fallback_url=f"{_MIRROR}/feed_ollama.xml",
    ),
    FeedSource(
        "cursor", "Cursor", f"{_PROXY_MIRROR}/feed_cursor.xml", official=False,
        fallback_url=f"{_MIRROR}/feed_cursor.xml",
    ),
    FeedSource(
        "xai", "xAI (Grok)", f"{_PROXY_MIRROR}/feed_xainews.xml", official=False,
        fallback_url=f"{_MIRROR}/feed_xainews.xml",
    ),
    # ---- 论文 feed ----
    FeedSource("arxiv_ai", "arXiv cs.AI", "https://rss.arxiv.org/rss/cs.AI", "paper"),
    FeedSource("arxiv_lg", "arXiv cs.LG", "https://rss.arxiv.org/rss/cs.LG", "paper"),
    FeedSource("arxiv_cl", "arXiv cs.CL", "https://rss.arxiv.org/rss/cs.CL", "paper"),
)


def _local(tag: str) -> str:
    """去掉 XML 命名空间前缀：RSS / Atom / RDF 混着来，按本地名找节点最省事。"""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _clean(text: Optional[str], limit: int = 500) -> str:
    """剥掉 HTML 标签并压平空白。

    RSS 的 description 经常是整段 HTML（Hugging Face / arXiv 尤其常见），
    直接塞进摘要 prompt 会把标签当正文学；这里只保留纯文本。
    """
    if not text:
        return ""
    plain = _TAG_RE.sub(" ", html.unescape(text))
    return _SPACE_RE.sub(" ", plain).strip()[:limit]


def _child(node: ET.Element, name: str) -> Optional[ET.Element]:
    for child in node:
        if _local(child.tag) == name:
            return child
    return None


def _child_text(node: ET.Element, name: str) -> str:
    child = _child(node, name)
    if child is None:
        return ""
    return "".join(child.itertext()).strip()


def _link(node: ET.Element) -> str:
    """RSS 用 <link>text</link>，Atom 用 <link href="..."/>，两种都吃。"""
    direct = _child_text(node, "link")
    if direct:
        return direct
    for child in node:
        if _local(child.tag) != "link":
            continue
        href = child.get("href")
        if href and child.get("rel", "alternate") == "alternate":
            return href
    return ""


def _published(node: ET.Element) -> Optional[str]:
    raw = _child_text(node, "pubDate") or _child_text(node, "published") or _child_text(node, "updated")
    if not raw:
        return None
    # RSS 用 RFC 2822（带星期/时区），Atom 用 ISO 8601
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _item_id(link: str) -> str:
    """用链接做稳定 id：标题会被编辑，guid 在不同源里格式混乱，链接不会变。"""
    return "lab-" + hashlib.sha1(link.encode("utf-8")).hexdigest()[:16]


def parse_feed(payload: bytes, source: FeedSource, per_feed: int, collected_at: str) -> List[Dict[str, Any]]:
    """解析一份 RSS/Atom 字节流。解析失败向上抛，由调用方按「单源失败」处理。"""
    root = ET.fromstring(payload)
    # Atom 的 entry 与 RSS 的 item 都按本地名找，天然兼容 RDF
    nodes = [n for n in root.iter() if _local(n.tag) in ("item", "entry")]
    items: List[Dict[str, Any]] = []
    for node in nodes:
        title = _clean(_child_text(node, "title"), 300)
        link = _link(node).strip()
        if not title or not link:
            continue
        # description / summary / content:encoded 按优先级取第一个非空值
        raw = (
            _child_text(node, "description")
            or _child_text(node, "summary")
            or _child_text(node, "encoded")
            or ""
        )
        # 官方源里 DeepMind 的 description 全空，只有标题 —— 不编造正文，
        # 只把标题留给摘要环节，并在溯源里如实留空。
        description = _clean(raw)
        summary_seed = description or title
        items.append(
            {
                "id": _item_id(link),
                "type": "article",
                "title": title,
                "summary": summary_seed,
                "link": link,
                "source": source.name,
                "score": 0,
                "comments": 0,
                "published_at": _published(node),
                "tags": ["ai_labs", source.key],
                "core_concepts": [],
                # 下游筛选/展示用，不参与摘要
                "feed_kind": source.kind,
                "official_source": source.official,
                # 与 article_fetcher._provenance 同契约：摘要生成前留下原文
                "source_platform": f"lab_{source.key}",
                "source_url": link,
                "raw_description": description,
                "collected_at": collected_at,
            }
        )
        if len(items) >= per_feed:
            break
    return items


class LabBlogFetcher:
    """AI 实验室 feed 抓取器。复用 ArticleFetcher 的 httpx 客户端，不自己管生命周期。"""

    def __init__(self, client: httpx.AsyncClient, per_feed: int = 3):
        self.client = client
        self.per_feed = max(1, per_feed)

    async def _fetch_one(self, source: FeedSource, collected_at: str) -> List[Dict[str, Any]]:
        # 主源重试耗尽后再切备用源；两者都失败才把异常交给 gather 记为「单源失败」。
        urls = [source.url]
        if source.fallback_url:
            urls.append(source.fallback_url)
        last_exc: Optional[BaseException] = None
        for url in urls:
            try:
                resp = await with_retry(
                    lambda u=url: self.client.get(u),
                    attempts=2,
                    base_delay=1.0,
                    retry_on=RETRY_ON_NETWORK,
                    label=f"lab_feed_{source.key}",
                )
                resp.raise_for_status()
                return parse_feed(resp.content, source, self.per_feed, collected_at)
            except Exception as exc:  # noqa: BLE001 - 换下一个地址继续试
                last_exc = exc
        raise last_exc or RuntimeError(f"no feed URL for {source.key}")

    async def fetch(self, sources: Optional[List[FeedSource]] = None) -> List[Dict[str, Any]]:
        """并发抓所有 feed；单源失败只记日志，不影响其他源。

        同一篇论文常同时出现在 cs.AI / cs.LG / cs.CL 三个类目里（链接相同），
        这里按 id 去重一次，避免同一批里重复摘要付费。
        """
        import asyncio

        targets = list(sources or LAB_FEEDS)
        collected_at = datetime.now(timezone.utc).isoformat()
        results = await asyncio.gather(
            *(
                self._fetch_one(source, collected_at)
                for source in targets
            ),
            return_exceptions=True,
        )

        items: List[Dict[str, Any]] = []
        seen: set[str] = set()
        failed = 0
        for source, result in zip(targets, results):
            if isinstance(result, BaseException):
                failed += 1
                logger.warning(
                    f"[WARN] AI 实验室 feed 抓取失败 {source.key}: "
                    f"{type(result).__name__}: {result}"
                )
                continue
            for item in result:
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                items.append(item)

        if failed:
            logger.info(f"AI 实验室 feed：{len(items)} 条可用，{failed}/{len(targets)} 个源不可用")
        return items
