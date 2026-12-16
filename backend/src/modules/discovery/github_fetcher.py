# GitHubFetcher - GitHub 热门仓库抓取器
"""
从 GitHub 官方 Search API 抓取近期热门仓库，并用 LLM 批量提炼中文摘要。

数据流:
[GitHub Search API] -> [GitHubFetcher] -> [LLM 中文摘要] -> [Redis news:feed]
"""

import asyncio
import base64
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote, urlparse

import httpx
from loguru import logger

from src.core import circuit_breaker
from src.core.config import settings
from src.core.resilience import (
    log_downstream_failure,
    RETRY_ON_NETWORK,
    is_retryable,
    raise_if_transient,
    with_retry,
)

GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
GITHUB_README_URL = "https://api.github.com/repos/{full_name}/readme"
GITHUB_RAW_README_URL = "https://raw.githubusercontent.com/{full_name}/HEAD/{path}"

# README 快照的字符上限：部分项目的 README 上万行，既拖慢渲染也撑大快照。
# 截断后由前端给「查看完整原文」外链 —— 完整版永远能在 GitHub 上看到。
MAX_README_CHARS = 60000

# raw CDN 兜底时的候选文件名（按常见程度排序）
README_FILENAMES = ("README.md", "readme.md", "README.rst", "README.txt", "README.MD")

# 中文 README 候选文件名（按常见程度排序）。
# 中文优先策略：抓到中文版就把中文存为原文快照，英文只作为「没有中文版」时的兜底。
# 这些名字在仓库间并不统一（实测同名仓库有 README_CN.md / README.zh-CN.md / README.zh.md），
# 所以必须先按候选名探测；raw CDN 的 404 不计入 GitHub API 配额，适合逐名试探。
CHINESE_README_FILENAMES = (
    "README_CN.md",
    "README.zh-CN.md",
    "README_zh-CN.md",
    "README.zh.md",
    "README_zh.md",
    "README-cn.md",
    "README.zh-Hans.md",
    "README_ZH.md",
)

# 从英文 README 的链接/HTML href 里找中文版文件名（覆盖非常见命名，如 docs/README_zh.md）
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+?\.md)(?:#[^)\s>]*)?\s*>?(?:\s+[\"'][^\"']*[\"'])?\s*\)", re.I)
_HTML_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+?\.md)(?:#[^"']*)?["']""", re.I)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _is_chinese_readme_path(path: str) -> bool:
    """判断一个相对路径是不是中文 README（只看文件名，不认外部 URL）"""
    name = path.rsplit("/", 1)[-1].lower()
    if "readme" not in name or not name.endswith(".md"):
        return False
    stem = name[:-3]
    if any(token in stem for token in ("zh", "cn", "chinese")):
        return True
    return bool(_CJK_RE.search(stem))


def chinese_readme_links(content: str) -> List[str]:
    """从英文 README 文本中提取指向中文 README 的相对路径（按出现顺序去重）

    英文 README 顶部常有 `[简体中文](README_CN.md)` 这类语言切换链接，里面写的
    文件名就是仓库真实使用的那个 —— 比我们的候选名单更准。只收相对路径，
    外部链接、锚点和英文 README 自身都跳过。
    """
    found: List[str] = []
    text = content or ""
    for pattern in (_MD_LINK_RE, _HTML_HREF_RE):
        for match in pattern.finditer(text):
            raw = match.group(1).strip().strip("<>")
            if not raw or raw.startswith(("#", "//", "http://", "https://", "mailto:")):
                continue
            if raw.startswith("./"):
                raw = raw[2:]
            if not _is_chinese_readme_path(raw) or raw in found:
                continue
            found.append(raw)
    return found


def github_headers() -> Dict[str, str]:
    """构造 GitHub 请求头。

    配置了 GITHUB_TOKEN 时带上 Authorization：匿名调用只有 60 次/小时，
    预取 README 会把这点额度迅速耗尽。该头只在此处产生，绝不写进日志或异常信息。
    """
    headers = {
        "User-Agent": "ilo-agent-demo",
        "Accept": "application/vnd.github+json",
    }
    token = (settings.github_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


# GitHub 保留的一级路径：它们后面跟的不是仓库名。
# 不排除的话 `github.com/topics/ai` 会被解析成 `topics/ai`，然后去请求
# `/repos/topics/ai/readme` 换一个 404 —— 既浪费配额，又让富化的失败率
# 永远不归零。一个常亮的指标等于没有指标。
_RESERVED_OWNERS = frozenset(
    {
        "topics", "orgs", "settings", "marketplace", "sponsors", "features",
        "about", "pricing", "login", "join", "explore", "trending",
        "collections", "search", "notifications", "new", "apps", "codespaces",
        "dashboard", "site", "security", "enterprise", "readme", "stars",
    }
)


def repo_full_name(url: Optional[str]) -> Optional[str]:
    """从 GitHub 仓库链接解析出 owner/repo，用于拼 README 接口路径"""
    if not url:
        return None
    parsed = urlparse(url)
    if (parsed.netloc or "").lower() not in {"github.com", "www.github.com"}:
        return None
    parts = [segment for segment in (parsed.path or "").split("/") if segment]
    if len(parts) < 2:
        return None
    if parts[0].lower() in _RESERVED_OWNERS:
        return None
    return f"{parts[0]}/{parts[1]}"


class GitHubFetcher:
    """GitHub 热门仓库抓取器"""

    def __init__(self):
        # follow_redirects 必须开：仓库改名 / 转 owner 之后，/repos/{old}/readme
        # 会先回 301。默认不跟随会把「仓库还在，只是改了名」判成抓取失败 ——
        # 回填时实测 120 条「无 README」里有相当一部分正是 301。
        self.httpx_client = httpx.AsyncClient(
            timeout=settings.fetch_timeout,
            headers=github_headers(),
            follow_redirects=True,
        )

    async def fetch_trending_repos(self, limit: int = 50, since_days: int = 7) -> List[Dict[str, Any]]:
        """抓取近 N 天创建、按 star 排序的热门仓库（自动翻页，per_page 上限 100）"""
        since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%Y-%m-%d")
        # 溯源时间统一取本次采集时刻（整批一次抓取，不逐条取 now）
        collected_at = datetime.now(timezone.utc).isoformat()
        items = []
        page = 1
        while len(items) < limit and page <= 10:
            params = {
                "q": f"created:>{since}",
                "sort": "stars",
                "order": "desc",
                "per_page": 100,
                "page": page,
            }
            async def _fetch_page(_params=params):
                r = await self.httpx_client.get(GITHUB_SEARCH_URL, params=_params)
                # 这里是「非 200 就 break」而不是 raise_for_status：不显式把 429/5xx
                # 转成异常的话，重试层永远看不到它们，「HTTP 5xx 可重试」会静默失效。
                raise_if_transient(r)
                return r

            try:
                resp = await with_retry(
                    _fetch_page,
                    attempts=2,
                    base_delay=1.0,
                    should_retry=is_retryable,
                    label="github_search",
                )
            except Exception as exc:  # noqa: BLE001 - 重试耗尽后保持原有「停止翻页」语义
                print(f"[WARN] GitHub Search API 重试后仍失败({type(exc).__name__})，停止翻页")
                break
            if resp.status_code != 200:
                print(f"[WARN] GitHub Search API 返回 {resp.status_code}，停止翻页")
                break
            data = resp.json()
            batch = data.get("items", [])
            if not batch:
                break
            for repo in batch:
                description = repo.get("description") or ""
                items.append({
                    "id": f"gh-{repo['id']}",
                    "repo_id": repo["id"],
                    "type": "repo",
                    "title": repo.get("full_name", ""),
                    "summary": description,
                    "link": repo.get("html_url", ""),
                    "source": "GitHub Trending",
                    "tags": [repo["language"]] if repo.get("language") else [],
                    "core_concepts": (repo.get("topics") or [])[:3],
                    "stars": repo.get("stargazers_count", 0),
                    "language": repo.get("language"),
                    "created_at": repo.get("created_at"),
                    "updated_at": repo.get("updated_at"),
                    # 溯源字段：摘要生成前必须先留下原文，否则 LLM 改写后就再也回不去了
                    "source_platform": "github",
                    "source_url": repo.get("html_url", ""),
                    "raw_description": description,
                    "collected_at": collected_at,
                })
            page += 1
        return items[:limit]

    async def close(self):
        await self.httpx_client.aclose()


def _truncate_readme(text: str) -> tuple:
    """按字符上限截断 README，返回 (文本, 是否被截断)"""
    if len(text) <= MAX_README_CHARS:
        return text, False
    return text[:MAX_README_CHARS], True


async def _readme_via_api(full_name: str, client: httpx.AsyncClient) -> Optional[Dict[str, Any]]:
    """官方 API：能拿到权威的 path 与 blob sha（溯源强度最高）"""
    # README 走官方 API，最容易撞上限流与 5xx。失败本来就会降级到 raw CDN，
    # 但先重试一次能省掉一次不必要的降级（降级会丢掉 blob sha）。
    resp = await with_retry(
        lambda: client.get(
            GITHUB_README_URL.format(full_name=full_name), headers=github_headers()
        ),
        attempts=2,
        base_delay=1.0,
        retry_on=RETRY_ON_NETWORK,
        label="github_readme",
    )
    # 仓库改名 / 转到别的 owner 后，旧路径回 301，location 指向
    # `https://api.github.com/repositories/<id>/readme`（终态，不会再跳）。
    # 这里手动跟一次而不是只依赖 client 的 follow_redirects：调用方有四类
    # （GitHubFetcher / fetch_readme_standalone / attach_readmes / 回填脚本），
    # 少配一处的表现就是「仓库明明在、README 也有，却判成没有」——
    # 回填时就真的漏配过一次，120 条被误报。
    if resp.status_code in (301, 302, 307, 308):
        location = resp.headers.get("location")
        if not location:
            return None
        resp = await client.get(location, headers=github_headers())
    if resp.status_code != 200:
        return None
    data = resp.json()
    encoded = data.get("content") or ""
    if not encoded:
        # 超过 1MB 的文件 API 不返回内联内容，交给 raw CDN 兜底
        return None
    content = base64.b64decode(encoded).decode("utf-8", errors="replace")
    return {
        "content": content,
        "meta": {
            "path": data.get("path"),
            "sha": data.get("sha"),
            "size": data.get("size"),
            "source": "github-api",
        },
    }


async def _readme_via_raw(full_name: str, client: httpx.AsyncClient) -> Optional[Dict[str, Any]]:
    """raw CDN 兜底：不占 API 配额，但拿不到 sha（只知文件名）

    【为什么网络异常要 return 而不是 continue】候选文件名（README.md / readme.md /
    README.rst …）在**同一台主机**上，连不上 raw CDN 时换个名字照样连不上。原先的
    `continue` 会把一次网络故障乘以候选文件数：实测容器出不了 raw.githubusercontent.com
    时，一条记录的兜底要空转 5 × 25s = 125s，一批一千条的回填直接卡死，采集阶段的
    富化也会被拖到超时。404 才代表「这个文件名不存在」，那才是该换名字继续试的场景。
    """
    for filename in README_FILENAMES:
        url = GITHUB_RAW_README_URL.format(full_name=full_name, path=filename)
        try:
            resp = await client.get(url)
        except Exception as exc:  # noqa: BLE001 - 主机级故障，换文件名没有意义
            logger.debug(
                f"raw CDN 不可达（{type(exc).__name__}），放弃兜底: {full_name}"
            )
            return None
        if resp.status_code != 200:
            continue
        content = resp.text
        if not content.strip():
            continue
        return {
            "content": content,
            "meta": {
                "path": filename,
                "sha": None,
                "size": len(resp.content),
                "source": "raw-cdn",
            },
        }
    return None


def _finalize_readme(result: Dict[str, Any]) -> Dict[str, Any]:
    """截断 + 补 meta：所有抓取路径（中文/英文、API/raw）共用同一套收尾"""
    content, truncated = _truncate_readme(result["content"])
    result["content"] = content
    result["meta"]["truncated"] = truncated
    result["meta"]["fetched_at"] = datetime.now(timezone.utc).isoformat()
    result["meta"].setdefault("lang", "en")
    return result


async def fetch_chinese_readme(
    full_name: str,
    client: httpx.AsyncClient,
    hints: Optional[List[str]] = None,
    include_defaults: bool = True,
) -> Optional[Dict[str, Any]]:
    """尝试抓仓库的中文 README，返回 {content, meta}；没有就返回 None。

    探测顺序：先试调用方给的 hints（从英文 README 链接里解析出的真实文件名），
    再试常见候选名。raw CDN 的 404 不计 API 配额，所以逐名 GET 即可。

    网络异常（连不上 raw CDN）立刻放弃，不再换名重试 —— 同一台主机上的候选文件名
    共享同一个网络故障，继续重试只会把超时乘以候选数（与 `_readme_via_raw` 同理）。
    """
    candidates: List[str] = []
    probe_paths = list(hints or ()) + list(
        CHINESE_README_FILENAMES if include_defaults else ()
    )
    for path in probe_paths:
        if path not in candidates:
            candidates.append(path)

    for path in candidates:
        url = GITHUB_RAW_README_URL.format(
            full_name=full_name, path=quote(path, safe="/")
        )
        try:
            resp = await client.get(url)
        except Exception as exc:  # noqa: BLE001 - 主机级故障，放弃中文探测
            logger.debug(
                f"中文 README 探测中止（{type(exc).__name__}），跳过: {full_name}"
            )
            return None
        if resp.status_code != 200:
            continue
        # 防御：代理/网关的 HTML 错误页也可能回 200，不能当 README 存进快照。
        # raw.githubusercontent.com 对 Markdown 返回 text/plain; charset=utf-8。
        content_type = (resp.headers.get("content-type") or "").lower()
        if content_type and not any(
            token in content_type for token in ("text/plain", "text/markdown")
        ):
            continue
        content = resp.text
        if not content.strip():
            continue
        return {
            "content": content,
            "meta": {
                "path": path,
                "sha": None,
                "size": len(resp.content),
                "source": "raw-cdn",
                "lang": "zh",
            },
        }
    return None


async def fetch_readme(full_name: str, client: httpx.AsyncClient) -> Optional[Dict[str, Any]]:
    """拉取仓库 README 快照，返回 {content, meta}；失败返回 None。

    中文优先策略：
    1. 先用 raw CDN 探测中文 README，命中就直接返回（meta.lang=zh，path 为实际文件名）；
    2. 没有中文版时走原有英文链路：官方 API（带 blob sha）→ raw CDN 兜底；
    3. 英文 README 里若链到了候选名单之外的中文文件名，按链接再试一次。

    只吞异常不抛：「先读原文」是锦上添花，绝不能连累卡片本身入库。
    """
    zh = await fetch_chinese_readme(full_name, client)
    if zh is not None:
        return _finalize_readme(zh)

    for strategy in (_readme_via_api, _readme_via_raw):
        try:
            result = await strategy(full_name, client)
        except Exception as exc:  # noqa: BLE001 - 降级到下一个策略
            print(f"[WARN] README 抓取失败({strategy.__name__}): {type(exc).__name__}")
            continue
        if not result:
            continue
        # 英文 README 顶部的语言切换链接可能指向非常见命名的中文版（如 docs/README_zh.md）
        hints = chinese_readme_links(result["content"])
        if hints:
            zh = await fetch_chinese_readme(
                full_name, client, hints=hints, include_defaults=False
            )
            if zh is not None:
                return _finalize_readme(zh)
        return _finalize_readme(result)
    return None


async def fetch_readme_standalone(full_name: str) -> Optional[Dict[str, Any]]:
    """自建客户端的 README 抓取：按需补抓路径不需要持有 GitHubFetcher 实例"""
    async with httpx.AsyncClient(
        timeout=settings.fetch_timeout,
        headers=github_headers(),
        follow_redirects=True,
    ) as client:
        return await fetch_readme(full_name, client)


async def attach_readmes(items: List[Dict[str, Any]], concurrency: int = 4) -> List[Dict[str, Any]]:
    """为仓库卡补 README 原文快照。

    调用点在去重之后（collect_items 的 enrich 钩子），因此只为真正入库的新卡付费，
    已采集过的卡片不会重复抓。

    并发用信号量压住：GitHub 对突发请求有 secondary rate limit，一次并发几十个
    请求会被判定为滥用并封禁一段时间。
    """
    targets = [
        item
        for item in items
        if item.get("type", "repo") == "repo"
        and repo_full_name(item.get("source_url") or item.get("link"))
    ]
    if not targets:
        return items

    # 私有标记：告诉 collect_items「这张卡确实尝试过抓 README」，让它按这个算分母。
    # 不加标记就只能按 `type == repo` 反推，而解析不出 owner/repo 的卡片（比如
    # 指向 github.com/topics/... 的链接）会被算成「抓失败了」，把统计值搞脏。
    # collect_items 统计完会立刻 pop，既不会进 collection_records，也不会进 Qdrant payload。
    for item in targets:
        item["_readme_target"] = True

    semaphore = asyncio.Semaphore(max(1, concurrency))
    filled = 0

    async with httpx.AsyncClient(
        timeout=settings.fetch_timeout,
        headers=github_headers(),
        follow_redirects=True,
    ) as client:

        async def _enrich(item: Dict[str, Any]) -> None:
            nonlocal filled
            full_name = repo_full_name(item.get("source_url") or item.get("link"))
            if not full_name:
                return
            async with semaphore:
                result = await fetch_readme(full_name, client)
            if not result:
                return
            # 私有字段：Qdrant payload 会显式排除（见 tech_knowledge），只进 PostgreSQL
            item["raw_content"] = result["content"]
            item["content_meta"] = result["meta"]
            filled += 1

        await asyncio.gather(*(_enrich(item) for item in targets), return_exceptions=True)

    # 【为什么必须打这一行】富化是「锦上添花」，它的失败被刻意设计成不影响采集 ——
    # `fetch_readme` 吞掉所有异常返回 None，gather 又带 return_exceptions。
    # 不汇总的话，「50 张新卡一张 README 都没抓到」和「50 张全抓到了」在日志与批次
    # 状态里长得一模一样（都是 succeeded），直到用户点开卡片看见「展示采集时的原始简介」。
    # 全部失败几乎只有两种原因：容器出不了网（代理端口变了）或 token 额度耗尽，
    # 所以这里必须是 ERROR 且把排查方向直接写出来。
    if filled == 0:
        logger.error(
            f"❌ README 富化全部失败（0/{len(targets)}）：检查容器出网代理 "
            f"（项目根 .env 的 ILO_HTTP_PROXY）与 GITHUB_TOKEN 是否有效"
        )
    else:
        logger.info(f"README 富化完成：{filled}/{len(targets)} 张卡片已抓取原文快照")

    return items


def _extract_json(text: str):
    """从 LLM 输出中稳健提取 JSON：优先找数组，其次找单个对象；
    先严格 json.loads，失败再用 json_repair 自动修复"""
    blob = None
    s = text.find("[")
    e = text.rfind("]")
    if s != -1 and e != -1 and e > s:
        blob = text[s:e + 1]
    else:
        s = text.find("{")
        e = text.rfind("}")
        if s != -1 and e != -1 and e > s:
            blob = text[s:e + 1]
    if blob is None:
        return None
    try:
        parsed = json.loads(blob)
        if isinstance(parsed, list):
            return parsed
        return [parsed]  # 单对象也包成数组，方便统一按索引取
    except Exception:
        pass
    try:
        from json_repair import loads as repair_loads
        repaired = repair_loads(blob)
        if isinstance(repaired, list):
            return repaired
        return [repaired]
    except Exception:
        return None


async def _summarize_batch(batch: List[Dict[str, Any]], kind: str) -> List[Dict[str, Any]]:
    """对单个批次调用 LLM 并解析，成功返回解析后的列表，失败返回空列表"""
    try:
        from src.modules.agent.state_machine import summary_llm
    except Exception:
        summary_llm = None
    if summary_llm is None:
        return []

    from src.modules.discovery.summary_spec import build_summary_prompt

    prompt = build_summary_prompt(batch, kind=kind)

    # 熔断打开：下游已连续失败，这一批直接放弃，不再去撞一次
    if circuit_breaker.is_open(circuit_breaker.LLM_SUMMARY):
        logger.warning(
            "event=circuit_open downstream=llm_summary action=skip "
            "scope=github_summary"
        )
        return []

    _started = time.monotonic()
    try:
        # timeout 按次传入：客户端默认值只作兜底。批量摘要一批 20 条、输出结构化
        # JSON，天然偏长，所以走 summary 档位而不是 chat 档位。
        #
        # 【惰性 import 的理由同 summary_llm】`src.services` 包会连带拉起源码服务层，
        # 而 discovery 模块只依赖 core。放在函数内，避免模块导入期形成反向依赖。
        from src.services.llm_usage import tracked_invoke

        result = await tracked_invoke(
            summary_llm,
            prompt,
            purpose="summary",
            timeout=settings.llm_summary_timeout,
        )
    except Exception as exc:
        circuit_breaker.record_failure(circuit_breaker.LLM_SUMMARY)
        log_downstream_failure(
            downstream="llm_summary",
            exc=exc,
            elapsed_ms=(time.monotonic() - _started) * 1000,
            timeout_s=settings.llm_summary_timeout,
            scope="github_summary",
        )
        return []
    circuit_breaker.record_success(circuit_breaker.LLM_SUMMARY)
    parsed = _extract_json(result.content)
    if not parsed:
        logger.warning(
            "event=downstream_fallback downstream=llm_summary "
            "reason=unparsable_output scope=github_summary head={!r}",
            (result.content or "")[:120],
        )
        return []
    return parsed


async def summarize_items(
    items: List[Dict[str, Any]],
    kind: str = "repo",
    batch_size: int = 20,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> List[Dict[str, Any]]:
    """用通义千问批量生成结构化中文技术卡片。

    分批调用，单批失败会自动降级为逐条重试（每条最多重试 1 次），
    避免一整批数据因个别输出格式问题而丢失摘要。

    Args:
        on_progress: `(done, total)` 进度回调，**每批结束后**调用一次。
            这是全链路里最长的一段（每批 20 条一次 LLM 调用），前端轮询的
            进度条主要靠它推进；异常被吞掉，进度上报失败不影响摘要本身。
    """
    if not items:
        return items

    # 大批量摘要是全程静默的：1000 条约 45 次 LLM 调用，跑十几分钟。
    # 没有进度日志时，运维分不清「在跑」和「卡死」，只能靠猜。
    started_at = time.monotonic()
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        logger.info(
            f"摘要进度 {start}/{len(items)}（本批 {len(batch)} 条，"
            f"已耗时 {time.monotonic() - started_at:.0f}s）"
        )
        # try/finally 而不是在批尾补一行：整批成功分支有 `continue` 提前跳出，
        # 补在批尾就会漏报「成功的那一批」——恰好在最常见路径上不推进进度。
        try:
            parsed = await _summarize_batch(batch, kind=kind)
            if parsed and len(parsed) >= len(batch):
                for i, item in enumerate(batch):
                    if isinstance(parsed[i], dict):
                        _apply_summary(item, parsed[i])
                continue
            # 整批失败或返回不完整：先应用能用的，再对缺失项逐条重试 1 次
            applied = set()
            if parsed:
                for i, item in enumerate(batch):
                    if i < len(parsed) and isinstance(parsed[i], dict):
                        _apply_summary(item, parsed[i])
                        applied.add(i)
            for i, it in enumerate(batch):
                if i in applied:
                    continue
                one = await _summarize_batch([it], kind=kind)
                if one and isinstance(one[0], dict):
                    _apply_summary(it, one[0])
        finally:
            if on_progress is not None:
                try:
                    on_progress(min(start + len(batch), len(items)), len(items))
                except Exception as e:  # noqa: BLE001 - 进度不能反过来打断摘要
                    logger.warning(f"[WARN] 摘要进度回调失败（不影响摘要）: {e}")

    applied = sum(1 for it in items if it.get("summary"))
    logger.info(
        f"摘要完成：{applied}/{len(items)} 条拿到中文摘要，"
        f"总耗时 {time.monotonic() - started_at:.0f}s"
    )
    return items


def _apply_summary(item: Dict[str, Any], parsed: Dict[str, Any]):
    """把 LLM 结构化结果映射到卡片字段（同时兼容旧字段）

    中文化闸门：LLM 偶尔会照抄英文原文（尤其是输入本身就是英文描述时）。一旦放过，
    卡片介绍就直接变成英文，而且因为已经写进知识库，只有下一轮采集再次遇到同一个
    仓库才有机会覆盖 —— 绝大多数情况就是永久英文。所以这里先校验中文，不合格的
    一律丢弃，并**摘掉 item 上残留的英文原描述**，让它保持「未完成」状态被标
    failed 等待重试（collect_items 会据此拒绝入库）。
    """
    from src.modules.discovery.summary_spec import CATEGORIES, is_chinese_text

    one_liner = (parsed.get("one_liner") or "").strip()
    problem = (parsed.get("problem") or "").strip()
    intro = (parsed.get("summary") or "").strip()

    # 中文闸门：卡片主文案与一句话定位都必须含足量汉字
    if not is_chinese_text(intro):
        if intro:
            print(f"[WARN] 摘要非中文，丢弃: {intro[:60]!r}")
        intro = ""
    if not is_chinese_text(one_liner):
        one_liner = ""

    if not intro and not one_liner:
        # 一个可用的中文字段都没有 → 本次摘要视为失败：摘掉英文原描述并清掉 category，
        # 让 collect_items 判为「未完成」（不入库、也拿不到去重标记，下次会重试）。
        # 清之前先把原描述落到 raw_description，保证溯源字段不因这次失败而丢内容。
        if not item.get("raw_description"):
            item["raw_description"] = item.get("summary")
        item.pop("category", None)
        item.pop("summary", None)
        print(f"[WARN] 摘要未产出中文内容，将重试: {item.get('title')}")
        return

    category = parsed.get("category")
    if category not in CATEGORIES:
        category = "other"
    tech_stack = parsed.get("tech_stack") or []
    highlights = parsed.get("highlights") or []
    use_cases = parsed.get("use_cases") or []

    item["category"] = category
    item["one_liner"] = one_liner
    item["problem"] = problem
    item["tech_stack"] = tech_stack
    item["highlights"] = highlights
    item["use_cases"] = use_cases

    # summary：优先用 LLM 生成的完整中文简介（40~90 字），缺失时兼容拼接 one_liner + problem
    if intro:
        # 兜底：模型偶尔超长时安全截断（按“句号 > 分号/逗号 > 词边界”逐级回退，避免断词断句）
        if len(intro) > 90:
            cut = intro.rfind("。", 40, 91)
            if cut == -1:
                for sep in ("；", "，", ",", "、"):
                    cut = intro.rfind(sep, 60, 91)
                    if cut != -1:
                        cut += 1  # 保留分隔符后截断位置
                        break
            if cut != -1:
                intro = intro[:cut].rstrip("，,；;、") + "。"
            else:
                # 极少数整段无标点：硬截后去掉可能残缺的尾字
                hard = intro[:88].rstrip("，,；;、 \u201c\u201d\u2018\u2019\"'").rstrip("的了是在与和及为就都而并或但很又")
                intro = hard if hard else intro[:88]
        item["summary"] = intro
    elif one_liner:
        item["summary"] = one_liner + (f"，{problem}" if problem else "")

    # tags：分类 + 语言 + 技术栈（供前端 #标签）
    tags = [category]
    if item.get("language"):
        tags.append(item["language"])
    for t in tech_stack:
        if t not in tags:
            tags.append(t)
    item["tags"] = tags[:6]

    # core_concepts：技术栈（供对话上下文）
    if tech_stack:
        item["core_concepts"] = tech_stack[:5]


if __name__ == "__main__":
    async def _test():
        fetcher = GitHubFetcher()
        print("抓取 GitHub 热门仓库...")
        items = await fetcher.fetch_trending_repos(limit=5)
        print(f"抓到 {len(items)} 条")
        items = await summarize_items(items)
        for i, it in enumerate(items, 1):
            print(f"{i}. {it['title']} ⭐{it.get('stars')} | {it['summary'][:50]}")
        await fetcher.close()

    asyncio.run(_test())
