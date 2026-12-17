# Translate Readmes - README 逐段中文翻译的导出/导入 CLI
"""把现有卡片里**英文** README 的主体逐段翻译成中文（跳过原本就是中文的）。

翻译本身**不调用任何翻译 API / 大模型 API**：
  1. `export` 选卡片、切成可翻译单元（代码/徽章/链接/HTML 用占位符保护）、写任务包 JSON；
  2. 由助手（workbuddy-assistant）直接产出每个单元的译文，写成结果 JSON；
  3. `import` 校验（单元齐全、占位符一致、确实翻成中文、长度比例正常）→ 重建 Markdown
     → 按 `item_id + source_fingerprint` 幂等写入 `readme_translations`。

用法（在 backend 目录下）：
    ./ilo/Scripts/python.exe translate_readmes.py status
    ./ilo/Scripts/python.exe translate_readmes.py export --limit 20 --order stars --batch pilot20
    ./ilo/Scripts/python.exe translate_readmes.py import --file logs/readme_translate/results-pilot20.json

幂等：同一 item_id 且 source_fingerprint 相同的译文已存在时直接跳过；原文变了
（指纹不同）才会覆盖并记 previous_fingerprint。`raw_content` 原文永不改动。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from src.core.db import get_session_factory, is_database_configured
from src.models.translation import ReadmeTranslation
from src.modules.discovery.github_fetcher import repo_full_name
from src.modules.discovery.readme_translate import (
    DEFAULT_BUDGET,
    chinese_ratio,
    content_fingerprint,
    is_chinese_readme,
    plan_blocks,
    validate_and_rebuild,
)

BACKEND_ROOT = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = BACKEND_ROOT / "logs" / "readme_translate"

# 译文来源标识：助手逐段翻译（不是模型自动生成的「AI 中文导读」，两者在库里分开存、UI 上分开标）
ENGINE = "workbuddy-assistant"
ENGINE_VERSION = "translate-v1"
MODE = "body_headings"
STATUS_DONE = "done"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _load_records() -> List[Dict[str, Any]]:
    """读出所有带原文快照的卡片（体量 ~14MB，一次性读入内存足够）"""
    from sqlalchemy import text

    with get_session_factory()() as session:
        rows = session.execute(
            text(
                "select item_id, source_url, raw_content, content_meta, card_payload, "
                "(card_payload->>'stars')::int as stars, collected_at "
                "from collection_records where raw_content is not null and length(raw_content) > 0"
            )
        ).mappings()
        return [dict(r) for r in rows]


def _load_translations() -> Dict[str, ReadmeTranslation]:
    with get_session_factory()() as session:
        rows = session.execute(select(ReadmeTranslation)).scalars().all()
        return {r.item_id: r for r in rows}


def _title_of(rec: Dict[str, Any]) -> str:
    payload = rec.get("card_payload") or {}
    return str(payload.get("title") or repo_full_name(rec.get("source_url") or "") or rec["item_id"])


def _classify(rec: Dict[str, Any], translations: Dict[str, ReadmeTranslation]) -> str:
    """卡片状态：chinese / translated / stale / pending"""
    raw = rec.get("raw_content") or ""
    meta = rec.get("content_meta") or {}
    if is_chinese_readme(meta.get("lang"), raw):
        return "chinese"
    fp = content_fingerprint(meta, raw)
    tr = translations.get(rec["item_id"])
    if tr is not None:
        if tr.source_fingerprint == fp and tr.status == STATUS_DONE:
            return "translated"
        return "stale"
    return "pending"


# ==================== status ====================


def cmd_status(args: argparse.Namespace) -> int:
    records = _load_records()
    translations = _load_translations()
    counts = {"with_readme": len(records), "chinese": 0, "translated": 0, "stale": 0, "pending": 0}
    for rec in records:
        counts[_classify(rec, translations)] += 1
    summary = {
        "counts": counts,
        "translations_total": len(translations),
        "engines": sorted({t.engine for t in translations.values()}),
        "modes": sorted({t.mode for t in translations.values()}),
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    c = counts
    print(f"带 README 卡片: {c['with_readme']}")
    print(f"  原本中文（跳过）: {c['chinese']}")
    print(f"  已翻译（当前版本）: {c['translated']}")
    print(f"  译文已过期（原文更新）: {c['stale']}")
    print(f"  待翻译: {c['pending']}")
    print(f"readme_translations 总行数: {summary['translations_total']}")
    return 0


# ==================== export ====================


def cmd_export(args: argparse.Namespace) -> int:
    records = _load_records()
    translations = _load_translations()

    if args.order == "recent":
        records.sort(key=lambda r: r.get("collected_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    else:
        # stars 降序，无 star 的排最后
        records.sort(key=lambda r: (-(r.get("stars") or 0), r["item_id"]))

    cards: List[Dict[str, Any]] = []
    skipped: Dict[str, int] = {"chinese": 0, "translated": 0, "too_short": 0, "no_units": 0}

    for rec in records:
        if len(cards) >= args.limit:
            break
        item_id = rec["item_id"]
        raw = rec.get("raw_content") or ""
        meta = rec.get("content_meta") or {}
        state = _classify(rec, translations)
        if state == "chinese":
            skipped["chinese"] += 1
            continue
        if state == "translated" and not args.include_translated:
            skipped["translated"] += 1
            continue
        # 只导出「译文已过期（原文更新）」的卡片：用于增量重翻（配合 import 的旧译文复用）
        if args.stale_only and state != "stale":
            continue
        if len(raw) < args.min_chars:
            skipped["too_short"] += 1
            continue
        plan = plan_blocks(raw, args.budget)
        if not plan.units:
            skipped["no_units"] += 1
            continue
        fp = content_fingerprint(meta, raw)
        cards.append(
            {
                "item_id": item_id,
                "title": _title_of(rec),
                "full_name": repo_full_name(rec.get("source_url") or "") or "",
                "stars": rec.get("stars") or 0,
                "source_url": rec.get("source_url"),
                "source_fingerprint": fp,
                "source_chars": len(raw),
                "source_truncated": bool(meta.get("truncated")),
                "budget": args.budget,
                "stopped_at": plan.stopped_at,
                "appendix_skipped": plan.appendix_skipped,
                "translated_source_chars": plan.translated_source_chars,
                "units": plan.as_units_payload(),
            }
        )

    payload = {
        "batch": args.batch,
        "engine": ENGINE,
        "engine_version": ENGINE_VERSION,
        "budget": args.budget,
        "generated_at": _utcnow().isoformat(),
        "stats": {"exported": len(cards), "skipped": skipped},
        "cards": cards,
    }
    out = Path(args.out) if args.out else DEFAULT_OUT_DIR / f"tasks-{args.batch}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    total_units = sum(len(c["units"]) for c in cards)
    total_chars = sum(c["translated_source_chars"] for c in cards)
    print(f"任务包: {out}")
    print(f"导出 {len(cards)} 篇 / {total_units} 个单元 / {total_chars} 原文字符")
    for c in cards:
        print(
            f"  {c['item_id']:16} ★{c['stars']:<6} {c['title'][:40]:<40} "
            f"units={len(c['units']):<3} chars={c['translated_source_chars']:<5} stop={c['stopped_at']}"
        )
    print("跳过统计:", skipped)
    return 0


# ==================== import ====================


def _reuse_missing_units(plan, units_zh: Dict[str, str], old_units: List[Dict[str, Any]]) -> int:
    """增量复用：原文更新后，按「去占位符后的文本完全一致」把旧译文搬到新单元上。

    很多 README 更新只是加了一节/改了几行，绝大多数段落原封不动；重翻整篇既浪费
    又会让同一个句子在不同版本里出现两种译法。匹配用 masked src 精确相等：占位符
    编号必须完全一致，这样旧译文里的 ⟨n⟩ 照抄过去也指向同一个链接/代码。
    只在调用方没提供该单元译文时补位，不覆盖新译文。
    """
    by_src: Dict[str, str] = {}
    for u in old_units or []:
        src = u.get("src") if isinstance(u, dict) else None
        zh = u.get("zh") if isinstance(u, dict) else None
        if src and zh:
            by_src[src] = zh
    reused = 0
    for unit in plan.units:
        if unit.id not in units_zh and unit.masked in by_src:
            units_zh[unit.id] = by_src[unit.masked]
            reused += 1
    return reused


def cmd_import(args: argparse.Namespace) -> int:
    path = Path(args.file)
    doc = json.loads(path.read_text(encoding="utf-8"))
    results = doc.get("results") or []
    batch = doc.get("batch") or path.stem
    budget = int(doc.get("budget") or DEFAULT_BUDGET)

    imported, skipped_existing, reused_total, failed = 0, 0, 0, []
    warnings_all: List[str] = []

    from sqlalchemy import text

    with get_session_factory()() as session:
        for res in results:
            item_id = res.get("item_id")
            row = session.execute(
                text(
                    "select item_id, source_url, raw_content, content_meta, card_payload "
                    "from collection_records where item_id = :iid"
                ),
                {"iid": item_id},
            ).mappings().first()
            if row is None or not row["raw_content"]:
                failed.append({"item_id": item_id, "error": "找不到卡片原文快照"})
                continue
            raw = row["raw_content"]
            meta = row["content_meta"] or {}
            fp = content_fingerprint(meta, raw)
            if res.get("source_fingerprint") != fp:
                failed.append(
                    {
                        "item_id": item_id,
                        "error": "source_fingerprint 不匹配（原文或指纹已变，需重新导出）",
                    }
                )
                continue
            plan = plan_blocks(raw, budget)

            existing = session.get(ReadmeTranslation, item_id)
            if (
                existing is not None
                and existing.source_fingerprint == fp
                and existing.status == STATUS_DONE
            ):
                skipped_existing += 1
                continue

            # units 支持两种写法：按 plan.units 顺序的数组，或 {unit_id: 译文} 字典。
            # 字典允许**只给新增/改动的单元**（数组对应位置可留 null），原文没变的部分
            # 会自动从旧译文复用（见 _reuse_missing_units），这样 README 小改不必全篇重翻。
            units_raw = res.get("units")
            units_zh: Dict[str, str] = {}
            if units_raw is None:
                units_raw = {}
            if isinstance(units_raw, list):
                if len(units_raw) != len(plan.units):
                    failed.append(
                        {
                            "item_id": item_id,
                            "error": f"units 数组长度 {len(units_raw)} 与单元数 {len(plan.units)} 不符",
                        }
                    )
                    continue
                units_zh = {
                    u.id: v
                    for u, v in zip(plan.units, units_raw)
                    if isinstance(v, str) and v.strip()
                }
            elif isinstance(units_raw, dict):
                units_zh = {
                    str(k): v for k, v in units_raw.items() if isinstance(v, str) and v.strip()
                }
            else:
                failed.append({"item_id": item_id, "error": "units 格式不支持"})
                continue

            reused = 0
            if existing is not None:
                reused = _reuse_missing_units(
                    plan, units_zh, (existing.meta or {}).get("units") or []
                )
            reused_total += reused

            missing = [u.id for u in plan.units if u.id not in units_zh]
            if missing:
                failed.append(
                    {
                        "item_id": item_id,
                        "error": (
                            f"缺少 {len(missing)} 个单元且无法从旧译文复用: "
                            f"{', '.join(missing[:8])}"
                        ),
                    }
                )
                continue

            content_zh, errors, warnings = validate_and_rebuild(raw, plan, units_zh)
            if errors or content_zh is None:
                failed.append({"item_id": item_id, "error": "; ".join(errors[:5])})
                continue
            warnings_all.extend(f"{item_id} {w}" for w in warnings)

            if args.dry_run:
                imported += 1
                continue

            tr_meta = {
                "batch": batch,
                "engine_version": ENGINE_VERSION,
                "budget": budget,
                "units_total": len(plan.units),
                "units_translated": len(plan.units),
                "reused_units": reused,
                "translated_source_chars": plan.translated_source_chars,
                "stopped_at": plan.stopped_at,
                "appendix_skipped": plan.appendix_skipped,
                "notes": res.get("notes"),
                "warnings": warnings,
                # 逐单元留档：下次原文更新时按 src 精确匹配复用旧译文
                "units": [
                    {"src": u.masked, "zh": units_zh.get(u.id)} for u in plan.units
                ],
            }
            if existing is not None:
                tr_meta["previous_fingerprint"] = existing.source_fingerprint
                existing.source_fingerprint = fp
                existing.content_zh = content_zh
                existing.engine = ENGINE
                existing.mode = MODE
                existing.status = STATUS_DONE
                existing.source_chars = len(raw)
                existing.translated_source_chars = plan.translated_source_chars
                existing.zh_chars = len(content_zh)
                existing.meta = tr_meta
                existing.translated_at = _utcnow()
            else:
                session.add(
                    ReadmeTranslation(
                        item_id=item_id,
                        source_fingerprint=fp,
                        content_zh=content_zh,
                        engine=ENGINE,
                        mode=MODE,
                        status=STATUS_DONE,
                        source_chars=len(raw),
                        translated_source_chars=plan.translated_source_chars,
                        zh_chars=len(content_zh),
                        meta=tr_meta,
                        translated_at=_utcnow(),
                    )
                )
            session.commit()
            imported += 1

    summary = {
        "batch": batch,
        "imported": imported,
        "skipped_existing": skipped_existing,
        "reused_units": reused_total,
        "failed_count": len(failed),
        "failed": failed,
        "warnings_count": len(warnings_all),
        "warnings": warnings_all[:30],
        "dry_run": bool(args.dry_run),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not failed else 1


# ==================== preview ====================


def cmd_preview(args: argparse.Namespace) -> int:
    """把某批次已入库的译文与原文导出成预览数据（供 docs/translation-preview 渲染）。"""
    from sqlalchemy import text

    tasks_path = Path(args.tasks) if args.tasks else DEFAULT_OUT_DIR / f"tasks-{args.batch}.json"
    tasks_doc = json.loads(tasks_path.read_text(encoding="utf-8"))
    ids = [c["item_id"] for c in tasks_doc.get("cards") or []]

    cards: List[Dict[str, Any]] = []
    with get_session_factory()() as session:
        for item_id in ids:
            rec = session.execute(
                text(
                    "select item_id, source_url, raw_content, content_meta, card_payload, "
                    "content_digest_zh, content_digest_meta "
                    "from collection_records where item_id = :iid"
                ),
                {"iid": item_id},
            ).mappings().first()
            if rec is None or not rec["raw_content"]:
                continue
            tr = session.get(ReadmeTranslation, item_id)
            if tr is None:
                continue
            raw = rec["raw_content"]
            meta = rec.get("content_meta") or {}
            fp = content_fingerprint(meta, raw)
            payload = rec.get("card_payload") or {}
            cards.append(
                {
                    "item_id": item_id,
                    "title": _title_of(dict(rec)),
                    "full_name": repo_full_name(rec.get("source_url") or "") or "",
                    "source_url": rec.get("source_url"),
                    "stars": payload.get("stars") or 0,
                    "source_platform": rec.get("source_platform") or payload.get("source_platform"),
                    "source_fingerprint": fp,
                    "source_truncated": bool(meta.get("truncated")),
                    "raw_content": raw,
                    "content_zh": tr.content_zh,
                    "fingerprint_match": tr.source_fingerprint == fp,
                    "translation": {
                        "source_fingerprint": tr.source_fingerprint,
                        "engine": tr.engine,
                        "mode": tr.mode,
                        "status": tr.status,
                        "translated_at": tr.translated_at.isoformat() if tr.translated_at else None,
                        "source_chars": tr.source_chars,
                        "translated_source_chars": tr.translated_source_chars,
                        "zh_chars": tr.zh_chars,
                        "meta": tr.meta or {},
                    },
                    "digest": {
                        "content_digest_zh": rec.get("content_digest_zh"),
                        "content_digest_meta": rec.get("content_digest_meta"),
                    },
                }
            )

    payload = {
        "batch": args.batch,
        "generated_at": _utcnow().isoformat(),
        "engine": ENGINE,
        "engine_version": ENGINE_VERSION,
        "cards": cards,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(1 for c in cards if c["fingerprint_match"])
    print(f"预览数据: {out}")
    print(f"导出 {len(cards)} 篇，指纹一致 {ok} 篇")
    return 0


# ==================== main ====================


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="README 逐段中文翻译导出/导入工具（不调翻译 API）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("status", help="统计待译/已译/跳过数量")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    e = sub.add_parser("export", help="导出待翻译任务包 JSON")
    e.add_argument("--limit", type=int, default=20)
    e.add_argument("--order", choices=["stars", "recent"], default="stars")
    e.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="正文原文字符预算")
    e.add_argument("--min-chars", type=int, default=300, help="原文短于该值不纳入")
    e.add_argument("--batch", default="batch")
    e.add_argument("--out", default="")
    e.add_argument("--include-translated", action="store_true")
    e.add_argument("--stale-only", action="store_true", help="只导出译文已过期的卡片")
    e.set_defaults(func=cmd_export)

    i = sub.add_parser("import", help="导入译文结果 JSON 并校验落库")
    i.add_argument("--file", required=True)
    i.add_argument("--dry-run", action="store_true")
    i.set_defaults(func=cmd_import)

    pv = sub.add_parser("preview", help="导出某批次已入库译文的预览数据 JSON")
    pv.add_argument("--batch", default="pilot20")
    pv.add_argument("--tasks", default="", help="任务包路径（默认按 --batch 推导）")
    pv.add_argument(
        "--out",
        default=str(BACKEND_ROOT.parent / "docs" / "translation-preview" / "preview-data.json"),
    )
    pv.set_defaults(func=cmd_preview)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    if not is_database_configured():
        print("未配置 DATABASE_URL（backend/.env），无法运行", file=sys.stderr)
        return 2
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
