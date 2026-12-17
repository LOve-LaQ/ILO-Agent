# GitHub Trending - 官方日榜页面抓取与解析（日收藏增长榜）
"""抓 `github.com/trending` 页面，拿到官方算好的 `stars today`。

## 为什么是页面解析而不是 API
GitHub 没有 Trending API；`stars today` 是页面自己算的，Search API 只给 star
总数（见 `github_ranking.py` 的口径说明）。所以这里直接读页面 HTML，**只沿用
GitHub 官方给出的数字，不自己做差分**——口径权威、零计算误差。

## 为什么只归档每日、两个 scope
- 页面实测：未登录时 daily 全语言约 12 条、中文榜约 21 条（数量不固定），
  所以校验阈值只能设低（MIN_ITEMS=6），不能按 25 条卡死；
- 每天 2 个请求（全语言 + 中文），一天一行 JSONB，一年 < 5MB；
- 页面结构变化时宁可**解析失败也不写半截数据**：快照是给用户看的事实陈述，
  缺一半的榜单比「今天还没有数据」更糟。

## 解析策略（多套选择器兜底）
按 `<article>` 切块 → 块内依次取：
- 仓库名：`<h2>` 里第一个 `href="/owner/repo"`（排除 `/login`、`/sponsors/`）
- 描述：第一个 `<p>`，去标签 + 反转义
- 语言：`itemprop="programmingLanguage"` 文本
- 总 star：`href="/owner/repo/stargazers"` 链接文本
- 当日新增：`X stars today` 文本（千分位逗号要处理）
- 赞助位：块内含 `Sponsor @` 的 `aria-label`（保留但打标记）
"""

import html as html_lib
import re
from typing import Any, Dict, List, Optional

import httpx

from src.core.config import settings
from src.core.resilience import is_retryable, raise_if_transient, with_retry

TRENDING_BASE_URL = "https://github.com/trending"

# scope -> 查询串。刻意只暴露这两个值（缓存键 / 存储行都按它分）
TRENDING_SCOPES: Dict[str, str] = {"all": "", "zh": "spoken_language_code=zh"}

SCOPE_LABELS: Dict[str, str] = {"all": "全语言", "zh": "中文社区"}

# 解析规则版本：规则改了要递增，历史快照才能区分是哪个版本抓的
PARSER_VERSION = 1

# 页面条数不固定（实测 daily 全语言 12 条、中文榜 21 条）。低于这个数视为
# 页面结构变了 / 被风控返回了残页，宁可失败也不写库
MIN_ITEMS = 6

_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_ARTICLE_RE = re.compile(r"<article[^>]*>(.*?)</article>", re.S)
_H2_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.S)
_HREF_RE = re.compile(r'href="([^"]+)"')
_DESC_RE = re.compile(r"<p(?:\s[^>]*)?>(.*?)</p>", re.S)
_LANG_RE = re.compile(r'itemprop="programmingLanguage"[^>]*>([^<]+)<')
_STARS_TOTAL_RE = re.compile(
    r'href="(/[^"/]+/[^"/]+)/stargazers"[^>]*>.*?([\d,]+)\s*</a>', re.S
)
_STARS_TODAY_RE = re.compile(r"([\d,]+)\s+stars?\s+today", re.S)
_SPONSORED_RE = re.compile(r'aria-label="Sponsor @', re.S)
_TAG_RE = re.compile(r"<[^>]+>")

# 普通浏览器 UA：GitHub 对无 UA / 明显脚本 UA 的页面可能不给完整列表
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
}


class TrendingUnavailable(Exception):
    """GitHub Trending 页面拿不到（网络 / 非 200 / 风控）"""


class TrendingParseError(Exception):
    """页面拿到了，但解析结果不可信（结构变化 / 条数不足 / 字段非法）"""


def build_url(scope: str) -> str:
    """拼 scope 对应的页面地址（同时是快照里记录的 source_url）"""
    query = TRENDING_SCOPES[scope]
    return f"{TRENDING_BASE_URL}?since=daily&{query}" if query else f"{TRENDING_BASE_URL}?since=daily"


def _to_int(text: str) -> Optional[int]:
    digits = re.sub(r"[^\d]", "", text or "")
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def _clean_text(raw: str) -> str:
    text = _TAG_RE.sub("", raw or "")
    text = html_lib.unescape(text)
    return " ".join(text.split())


def _parse_block(block: str) -> Optional[Dict[str, Any]]:
    """解析单个 `<article>` 块；任一分不清必填项就返回 None（跳过这一条）"""
    h2_match = _H2_RE.search(block)
    if not h2_match:
        return None
    full_name = None
    for href in _HREF_RE.findall(h2_match.group(1)):
        candidate = href.strip("/")
        if candidate.startswith(("login", "sponsors/", "orgs/", "features/", "topics/")):
            continue
        if _REPO_NAME_RE.match(candidate):
            full_name = candidate
            break
    if not full_name:
        return None

    desc_match = _DESC_RE.search(block)
    description = _clean_text(desc_match.group(1)) if desc_match else ""

    lang_match = _LANG_RE.search(block)
    language = _clean_text(lang_match.group(1)) if lang_match else None

    stars_total = 0
    total_match = _STARS_TOTAL_RE.search(block)
    if total_match:
        parsed = _to_int(total_match.group(2))
        if parsed is not None:
            stars_total = parsed

    today_match = _STARS_TODAY_RE.search(block)
    if not today_match:
        # 没有「今日新增」的条目对「日涨星榜」没有意义（广告位/残页），跳过
        return None
    stars_today = _to_int(today_match.group(1))
    if stars_today is None:
        return None

    return {
        "full_name": full_name,
        "url": f"https://github.com/{full_name}",
        "description": description or None,
        "language": language or None,
        "stars_total": stars_total,
        "stars_today": stars_today,
        "sponsored": bool(_SPONSORED_RE.search(block)),
    }


def parse_trending_html(html: str) -> List[Dict[str, Any]]:
    """从 Trending 页面 HTML 解析榜单行（已按页面顺序编号并校验）

    Raises:
        TrendingParseError: 条数不足 / 无有效条目 / 页面像错误页
    """
    if not html or len(html) < 5000:
        raise TrendingParseError("页面内容过短，可能是错误页或风控页")

    blocks = _ARTICLE_RE.findall(html)
    if not blocks:
        raise TrendingParseError("页面里没有找到榜单条目（结构可能已变化）")

    items: List[Dict[str, Any]] = []
    seen: set = set()
    for block in blocks:
        parsed = _parse_block(block)
        if parsed is None:
            continue
        key = parsed["full_name"].lower()
        if key in seen:
            continue
        seen.add(key)
        parsed["rank"] = len(items) + 1
        items.append(parsed)

    if len(items) < MIN_ITEMS:
        raise TrendingParseError(
            f"有效条目仅 {len(items)} 条（至少需要 {MIN_ITEMS} 条），拒绝写入不完整快照"
        )
    return items


async def fetch_trending(scope: str = "all") -> List[Dict[str, Any]]:
    """抓一次官方日榜页面并解析（一次请求，失败重试 1 次）

    Raises:
        TrendingUnavailable: 网络异常 / 非 200 / 重试耗尽
        TrendingParseError: 解析结果不可信（由 parse_trending_html 抛出）
    """
    if scope not in TRENDING_SCOPES:
        raise ValueError(f"未知 scope: {scope}")
    url = build_url(scope)

    async with httpx.AsyncClient(
        timeout=settings.fetch_timeout,
        headers=_BROWSER_HEADERS,
        follow_redirects=True,
    ) as client:

        async def _get() -> httpx.Response:
            resp = await client.get(url)
            raise_if_transient(resp)
            return resp

        try:
            resp = await with_retry(
                _get,
                attempts=2,
                base_delay=1.5,
                should_retry=is_retryable,
                label="github_trending",
            )
        except Exception as exc:  # noqa: BLE001 - 网络层统一收敛为「拿不到」
            raise TrendingUnavailable(
                f"GitHub Trending 请求失败: {type(exc).__name__}"
            ) from exc

    if resp.status_code != 200:
        raise TrendingUnavailable(f"GitHub Trending 返回 {resp.status_code}")
    content_type = resp.headers.get("content-type", "")
    if "html" not in content_type.lower():
        raise TrendingUnavailable(f"GitHub Trending 返回了非 HTML 内容: {content_type}")

    return parse_trending_html(resp.text)


__all__ = [
    "MIN_ITEMS",
    "PARSER_VERSION",
    "SCOPE_LABELS",
    "TRENDING_BASE_URL",
    "TRENDING_SCOPES",
    "TrendingParseError",
    "TrendingUnavailable",
    "build_url",
    "fetch_trending",
    "parse_trending_html",
]
