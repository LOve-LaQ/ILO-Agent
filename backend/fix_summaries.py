# Fix Summaries - 按全量审计结果批量修复/补充卡片摘要
"""对审计报告里所有可修复卡片重跑摘要，写回 Qdrant 与 database。

与 `backfill_summaries_readme.py` 的区别：
- 目标不再是「README 里带无描述套话」这一种，而是 `summary_audit` 判定出的所有
  可修复问题：占位/免责声明、过短、截断、缺 one_liner、偏短、字段超长等；
- 仓库缺 README 快照时会先按需补抓并落库；
- 文章类卡片会抓取原网页正文摘录（meta description + 段落文本）作为摘要素材，
  不再只拿一行标题硬编；
- 写回前用同一套审计规则验收，产出仍不合格就保持原样，不会把坏摘要覆盖上去。

用法（容器内，数据库与 Qdrant 都在 compose 网络里）：
    docker cp backend/fix_summaries.py ilo-agent-api:/app/fix_summaries.py
    docker exec -i ilo-agent-api python /app/fix_summaries.py --dry-run
    docker exec -i ilo-agent-api python /app/fix_summaries.py --limit 10
    docker exec -i ilo-agent-api python /app/fix_summaries.py            # 全部可修复
    docker exec -i ilo-agent-api python /app/fix_summaries.py --only-errors
"""

from __future__ import annotations

import argparse
import asyncio
import html as html_lib
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy import text

from src.core.db import get_session_factory, is_database_configured
from src.models.collection import CollectionRecord
from src.modules.discovery.summary_audit import (
    ERROR_CODES,
    FIXABLE_CODES,
    audit_card,
    audit_cards,
)
from src.modules.discovery.summary_spec import is_chinese_text, looks_like_placeholder
from src.modules.discovery.tech_knowledge import get_knowledge_base

# 摘要成功后写入卡片的字段（其余字段保持原值，例如 feed_kind / official_source 等）
_SUMMARY_FIELDS = (
    "category",
    "summary",
    "one_liner",
    "problem",
    "tech_stack",
    "highlights",
    "use_cases",
    "tags",
    "core_concepts",
)


# ==================== 素材准备 ====================


def _extract_page_excerpt(page_html: str, max_chars: int = 2000) -> str:
    """从文章 HTML 里粗提「描述 + 正文段落」，够摘要模型理解主题即可。

    不引入 BeautifulSoup/lxml（项目依赖里刻意移除了 HTML 解析库）：正则去
    script/style、提 meta description/og:description、再拼前若干段落文本。
    """
    text = re.sub(
        r"(?is)<(script|style|noscript|svg|template)\b[^>]*>.*?</\1>", " ", page_html or ""
    )
    meta_parts: List[str] = []
    for tag in re.findall(r"(?is)<meta\b[^>]*>", text):
        attrs: Dict[str, str] = {}
        for m in re.finditer(
            r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag
        ):
            attrs[m.group(1).lower()] = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        key = (attrs.get("name") or attrs.get("property") or "").lower()
        content = (attrs.get("content") or "").strip()
        if content and key in (
            "description",
            "og:description",
            "twitter:description",
            "og:title",
            "twitter:title",
        ):
            meta_parts.append(content)

    def _plain(fragment: str) -> str:
        fragment = re.sub(r"(?is)<[^>]+>", " ", fragment)
        fragment = html_lib.unescape(fragment)
        return re.sub(r"\s+", " ", fragment).strip()

    paras = [
        _plain(p)
        for p in re.findall(
            r"(?is)<(?:p|li|h[1-3]|blockquote)\b[^>]*>(.*?)</(?:p|li|h[1-3]|blockquote)>",
            text,
        )
    ]
    body = " ".join(p for p in paras if len(p) >= 12)
    combined = " ".join([*meta_parts, body]).strip()
    # 去掉重复片段（meta description 常与首段重复）
    seen: set[str] = set()
    chunks: List[str] = []
    for chunk in re.split(r"(?<=[。.!?！？])\s+|\s{2,}", combined):
        chunk = chunk.strip()
        if len(chunk) < 8 or chunk in seen:
            continue
        seen.add(chunk)
        chunks.append(chunk)
        if sum(len(c) for c in chunks) >= max_chars:
            break
    return " ".join(chunks)[:max_chars]


async def _fetch_article_excerpt(url: str) -> str:
    """抓文章网页正文摘录；失败/非 HTML 返回空串（不阻断修复流程）"""
    if not url or not url.lower().startswith(("http://", "https://")):
        return ""
    try:
        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; ILO-Agent/1.0)"},
        ) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return ""
        content_type = (resp.headers.get("content-type") or "").lower()
        if content_type and "html" not in content_type and "xml" not in content_type:
            return ""
        return _extract_page_excerpt(resp.text)
    except Exception as e:  # noqa: BLE001 - 抓不到正文就退化为标题/描述素材
        print(f"  ! 文章正文抓取失败 {url}: {type(e).__name__}")
        return ""


def _load_records(item_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    if not item_ids:
        return {}
    with get_session_factory()() as session:
        rows = session.execute(
            text(
                "select item_id, raw_content, raw_description "
                "from collection_records where item_id = any(:ids)"
            ),
            {"ids": item_ids},
        ).all()
    return {
        str(r[0]): {"raw_content": r[1] or "", "raw_description": r[2] or ""}
        for r in rows
    }


async def _prepare_target(
    row: dict,
    card: dict,
    record: dict,
    sem_net: asyncio.Semaphore,
) -> dict:
    """为一张目标卡片准备摘要输入（必要时补抓 README / 网页正文）"""
    from src.modules.discovery.github_fetcher import fetch_readme_standalone, repo_full_name
    from src.services.collection_service import _write_content_snapshot

    item_id = row["item_id"]
    kind = card.get("type") or "repo"
    raw_desc = (record.get("raw_description") or card.get("raw_description") or "").strip()
    # 老数据里失败摘要曾被写进 raw_description（例如「仓库无描述…无法确定」），
    # 直接喂回模型会被它当素材复读，必须先清掉。
    if looks_like_placeholder(raw_desc) or raw_desc == (card.get("summary") or "").strip():
        raw_desc = ""
    raw_content = (record.get("raw_content") or "").strip()
    source_note = "已有快照" if raw_content else "无快照"

    if kind == "repo":
        if not raw_content:
            full_name = repo_full_name(card.get("source_url") or card.get("link") or "")
            if full_name:
                async with sem_net:
                    fetched = await fetch_readme_standalone(full_name)
                if fetched:
                    raw_content = fetched["content"]
                    source_note = "补抓 README"
                    try:
                        await asyncio.to_thread(
                            _write_content_snapshot,
                            item_id,
                            fetched["content"],
                            fetched["meta"],
                        )
                    except Exception as e:  # noqa: BLE001
                        print(f"  ! 回写 README 快照失败 {item_id}: {e}")
            else:
                source_note = "无法解析仓库名"
    else:
        async with sem_net:
            excerpt = await _fetch_article_excerpt(card.get("source_url") or card.get("link") or "")
        if excerpt:
            raw_content = excerpt
            source_note = "抓取正文摘录"
        else:
            source_note = "正文不可用"

    # 没有任何可依据的素材时绝不能调模型：只拿仓库名硬编会产出看似合理、
    # 实则完全虚构的摘要（实测「lunel」被猜成农历日历库）。宁可跳过留给人工。
    has_material = bool(raw_content.strip()) or bool(
        raw_desc.strip() and raw_desc.strip() != (card.get("title") or "").strip()
    )

    work_item = {
        "title": card.get("title") or "",
        "summary": raw_desc,
        "language": card.get("language") or "",
        "core_concepts": card.get("core_concepts") or card.get("tech_stack") or [],
        "raw_content": raw_content,
        "raw_description": raw_desc,
        # 保留这些原字段给 _apply_summary 做中间状态
        "source_platform": card.get("source_platform") or "",
        "type": kind,
    }
    return {
        "item_id": item_id,
        "kind": kind,
        "base": card,
        "old_codes": set(row["codes"]),
        "work": work_item,
        "source_note": source_note,
        "raw_content_len": len(raw_content),
        "has_material": has_material,
    }


# ==================== 验收与写回 ====================


def _accept(base: dict, work: dict, old_codes: set[str]) -> tuple[Optional[dict], str]:
    """验收模型输出：返回 (新卡片 or None, 拒绝原因)"""
    from src.services.collection_service import _summary_applied

    # _apply_summary 成功时一定会写入 category；缺失说明模型调用失败/输出被丢弃
    if not work.get("category") or not work.get("summary"):
        return None, "模型未产出可用摘要"

    candidate = dict(base)
    for field in _SUMMARY_FIELDS:
        if field in work:
            candidate[field] = work[field]

    if not _summary_applied(candidate):
        return None, "摘要未通过入库闸门（缺 category 或非中文）"
    if not is_chinese_text(candidate.get("summary") or ""):
        return None, "摘要非中文"

    new_issues = audit_card(candidate)
    new_codes = {i["code"] for i in new_issues}
    new_errors = new_codes & ERROR_CODES
    if new_errors:
        return None, f"新摘要仍有 error: {', '.join(sorted(new_errors))}"

    old_err = old_codes & ERROR_CODES
    strip = lambda codes: {c for c in codes if c != "summary_duplicate"}
    if old_err:
        # 原卡有硬伤：只要新结果无 error 即接受
        return candidate, ""
    # 原卡只有 warning：必须确实减少问题（或显著加长摘要）才接受，避免无意义改写
    old_penalty = len(strip(old_codes))
    new_penalty = len(strip(new_codes))
    old_cjk = len(re.findall(r"[\u4e00-\u9fff]", base.get("summary") or ""))
    new_cjk = len(re.findall(r"[\u4e00-\u9fff]", candidate.get("summary") or ""))
    if new_penalty < old_penalty or (
        new_penalty <= old_penalty and new_cjk >= old_cjk + 5
    ):
        return candidate, ""
    return None, f"未改善（old={sorted(strip(old_codes))} new={sorted(strip(new_codes))}）"


async def _persist(kb, updated: dict) -> None:
    item_id = str(updated.get("id") or "")
    clean = {k: v for k, v in updated.items() if k not in {"raw_content", "content_meta"}}
    await kb.upsert(clean)

    def _db_write() -> None:
        with get_session_factory()() as session:
            rec = (
                session.query(CollectionRecord)
                .filter(CollectionRecord.item_id == item_id)
                .one_or_none()
            )
            if rec is not None:
                rec.card_payload = clean
                rec.summary_generated_at = datetime.now(timezone.utc)
                session.commit()

    await asyncio.to_thread(_db_write)


async def run_fix(
    *,
    only_errors: bool = False,
    include_warnings: bool = True,
    limit: int = 0,
    item_id: str = "",
    dry_run: bool = False,
    batch_size: int = 5,
    concurrency: int = 2,
    net_concurrency: int = 6,
) -> dict:
    from src.modules.discovery.github_fetcher import summarize_items

    kb = await asyncio.to_thread(get_knowledge_base)
    cards = await asyncio.to_thread(kb.all_cards)
    card_map = {str(c.get("id")): c for c in cards}

    item_ids = [str(c.get("id")) for c in cards if c.get("id")]
    records = await asyncio.to_thread(_load_records, item_ids)
    raw_map = {i: bool((records.get(i) or {}).get("raw_content")) for i in item_ids}
    report = audit_cards(cards, raw_content_map=raw_map)

    allowed_codes = (ERROR_CODES if only_errors else FIXABLE_CODES)
    targets = [
        r
        for r in report["cards"]
        if (set(r["codes"]) & allowed_codes) and (not item_id or r["item_id"] == item_id)
    ]
    # 原卡完全没有可修复问题的不动
    if not include_warnings:
        targets = [r for r in targets if set(r["errors"]) & allowed_codes]
    if limit > 0:
        targets = targets[:limit]

    print(f"可修复目标: {len(targets)} 张（scope={'errors' if only_errors else 'all-fixable'}）")
    if dry_run:
        for r in targets[:50]:
            print(f"  - {r['item_id']} | {r['type']} | {r['title'][:42]} | {','.join(r['codes'])}")
        if len(targets) > 50:
            print(f"  ... 其余 {len(targets) - 50} 张见审计报告")
        return {"targets": len(targets), "dry_run": True}

    if not targets:
        return {"targets": 0, "fixed": 0, "rejected": 0, "failed": 0}

    # ---------- 阶段 1：准备素材（README / 文章正文） ----------
    sem_net = asyncio.Semaphore(max(1, net_concurrency))
    prepared: List[dict] = []
    prep_fail = 0

    async def _prep_one(row: dict) -> Optional[dict]:
        card = card_map.get(row["item_id"])
        if card is None:
            return None
        try:
            return await _prepare_target(row, card, records.get(row["item_id"], {}), sem_net)
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ 准备素材失败 {row['item_id']}: {type(e).__name__}: {e}")
            return None

    results = await asyncio.gather(*(_prep_one(r) for r in targets), return_exceptions=True)
    for r in results:
        if isinstance(r, dict):
            prepared.append(r)
        else:
            prep_fail += 1

    with_raw = sum(1 for p in prepared if p["raw_content_len"] > 0)
    no_source = [p for p in prepared if not p["has_material"]]
    prepared = [p for p in prepared if p["has_material"]]
    print(
        f"素材准备完成: {len(prepared) + len(no_source)}/{len(targets)} 张"
        f"（有 README/正文素材 {with_raw} 张，无可依据素材跳过 {len(no_source)} 张，"
        f"失败 {prep_fail} 张）"
    )
    for p in no_source:
        print(
            f"  - 跳过 {p['item_id']} | 缺少素材（{p['source_note']}） | "
            f"{p['base'].get('title', '')[:40]}"
        )

    # ---------- 阶段 2：分组批量摘要 ----------
    fixed = 0
    rejected: List[dict] = []
    failed: List[dict] = []
    now = datetime.now(timezone.utc)

    by_kind: Dict[str, List[dict]] = {}
    for p in prepared:
        by_kind.setdefault(p["kind"], []).append(p)

    batches: List[tuple[str, List[dict]]] = []
    for kind, group in by_kind.items():
        for i in range(0, len(group), max(1, batch_size)):
            batches.append((kind, group[i : i + batch_size]))

    sem_llm = asyncio.Semaphore(max(1, concurrency))
    done_count = 0

    async def _run_batch(kind: str, batch: List[dict]) -> None:
        nonlocal fixed, done_count
        async with sem_llm:
            work_items = [p["work"] for p in batch]
            try:
                await summarize_items(work_items, kind=kind, batch_size=len(work_items))
            except Exception as e:  # noqa: BLE001
                print(f"  ✗ 摘要批次异常({kind}, {len(batch)}): {type(e).__name__}: {e}")
                for p in batch:
                    failed.append({"item_id": p["item_id"], "reason": f"LLM 调用异常: {e}"})
                return

            for p in batch:
                done_count += 1
                updated, reason = _accept(p["base"], p["work"], p["old_codes"])
                if updated is None:
                    rejected.append(
                        {
                            "item_id": p["item_id"],
                            "title": p["base"].get("title") or "",
                            "reason": reason,
                            "old_codes": sorted(p["old_codes"]),
                            "source": p["source_note"],
                        }
                    )
                    print(f"  - 跳过 {p['item_id']} | {reason} | {p['base'].get('title', '')[:40]}")
                    continue
                try:
                    await _persist(kb, updated)
                except Exception as e:  # noqa: BLE001
                    failed.append({"item_id": p["item_id"], "title": p["base"].get("title") or "", "reason": f"写回失败: {e}"})
                    print(f"  ✗ 写回失败 {p['item_id']}: {type(e).__name__}: {e}")
                    continue
                fixed += 1
                old_codes = ",".join(sorted(p["old_codes"]))
                print(
                    f"  ✓ [{done_count}/{len(prepared)}] {p['item_id']} | "
                    f"{p['base'].get('title', '')[:38]} | {old_codes} -> ok | "
                    f"{updated.get('summary')}"
                )

    await asyncio.gather(*(_run_batch(kind, batch) for kind, batch in batches))

    summary = {
        "targets": len(targets),
        "prepared": len(prepared),
        "with_source_material": with_raw,
        "skipped_no_source": len(no_source),
        "fixed": fixed,
        "rejected": len(rejected),
        "failed": len(failed),
        "rejected_items": rejected,
        "failed_items": failed,
        "finished_at": now.isoformat(),
    }
    print("-" * 60)
    print(
        f"完成: 修复 {fixed} | 未通过验收 {len(rejected)} | 失败 {len(failed)} "
        f"（目标 {len(targets)}）"
    )
    if rejected:
        print("未通过验收的原因分布：")
        from collections import Counter

        for reason, count in Counter(r["reason"] for r in rejected).most_common(10):
            print(f"  {count:>3} × {reason}")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="修复/补充卡片摘要（全量审计驱动）")
    parser.add_argument("--dry-run", action="store_true", help="只列出目标，不抓取不调用模型")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少张（0=不限）")
    parser.add_argument("--item-id", default="", help="只处理指定 item_id")
    parser.add_argument("--only-errors", action="store_true", help="只修 error 级问题，不处理 warning")
    parser.add_argument("--no-warnings", action="store_true", help="同 --only-errors（保留别名）")
    parser.add_argument("--batch-size", type=int, default=5, help="每次 LLM 调用包含的卡片数")
    parser.add_argument("--concurrency", type=int, default=2, help="并发 LLM 批次数")
    parser.add_argument("--net-concurrency", type=int, default=6, help="并发抓取素材数")
    args = parser.parse_args()

    if not is_database_configured():
        print("✗ 未配置 DATABASE_URL")
        return 1

    result = asyncio.run(
        run_fix(
            only_errors=args.only_errors or args.no_warnings,
            limit=args.limit,
            item_id=args.item_id,
            dry_run=args.dry_run,
            batch_size=args.batch_size,
            concurrency=args.concurrency,
            net_concurrency=args.net_concurrency,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
