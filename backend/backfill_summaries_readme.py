# Backfill Summaries From README - 用已有 README 重写「无描述」类套话摘要
"""把库存里「仓库无描述、无法确定功能」这类套话摘要，用已存的 README 重新摘要。

为什么会有这类卡片：
摘要链路原先只把 GitHub 的一行描述（title / description / language / topics）交给
模型，README 是摘要之后才抓的。描述为空的仓库，模型只能如实写「无描述、无法确定」。
现在采集顺序已改为「先抓 README 再摘要」，prompt 也会带入 README 摘录；本脚本负责
清理存量：对已有 `raw_content`、但摘要明显是「没素材免责声明」的卡片重跑摘要。

幂等：不会改变 raw_content；只有产出合格中文摘要才写回 Qdrant 与 collection_records。

运行（容器内，数据库与 Qdrant 都在 compose 网络里）：
    docker compose cp backend/backfill_summaries_readme.py api:/app/backfill_summaries_readme.py
    docker compose exec -T api python backfill_summaries_readme.py --dry-run
    docker compose exec -T api python backfill_summaries_readme.py --limit 5
    docker compose exec -T api python backfill_summaries_readme.py
"""

import argparse
import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, List

from sqlalchemy import text

from src.core.db import get_session_factory, is_database_configured
from src.models.collection import CollectionRecord
from src.modules.discovery.summary_spec import is_chinese_text
from src.modules.discovery.tech_knowledge import get_knowledge_base

# 「模型没读到素材」时最常写的免责声明；命中这些才需要重摘要
BAD_SUMMARY_PATTERN = (
    r"无描述|仅标题|无实质|无法确认|无法确定|无可用功能|无任何|没有描述|"
    r"缺少描述|未提供描述|缺乏描述|信息不足"
)


def _load_targets(limit: int, item_id: str = "") -> List[Dict[str, Any]]:
    with get_session_factory()() as session:
        sql = (
            "select item_id, card_payload, raw_content, raw_description "
            "from collection_records "
            "where raw_content is not null and length(raw_content) > 0 "
            "and card_payload is not null "
            "and card_payload->>'summary' ~* :pat "
        )
        params: Dict[str, Any] = {"pat": BAD_SUMMARY_PATTERN}
        if item_id:
            sql += "and item_id = :item_id "
            params["item_id"] = item_id
        sql += "order by collected_at asc"
        if limit > 0:
            sql += " limit :limit"
            params["limit"] = limit
        rows = session.execute(text(sql), params).fetchall()
        return [
            {
                "item_id": r[0],
                "card": dict(r[1] or {}),
                "raw_content": r[2] or "",
                "raw_description": r[3] or "",
            }
            for r in rows
        ]


async def _process(
    targets: List[Dict[str, Any]],
    *,
    dry_run: bool = False,
) -> tuple:
    from src.modules.discovery.github_fetcher import summarize_items
    from src.services.collection_service import _summary_applied

    if dry_run:
        return [], targets

    kb = await asyncio.to_thread(get_knowledge_base)
    fixed, failed = [], []
    now = datetime.now(timezone.utc)

    for target in targets:
        item_id = target["item_id"]
        item = dict(target["card"])
        raw_desc = (target["raw_description"] or item.get("raw_description") or "").strip()
        # 摘要 prompt 的 desc 字段用原始描述（空就留空），别再喂上一轮的套话
        item["summary"] = raw_desc
        item["raw_content"] = target["raw_content"]
        item["raw_description"] = raw_desc

        try:
            await summarize_items([item], kind="repo", batch_size=1)
        except Exception as e:  # noqa: BLE001 - 单张失败不中断回填
            print(f"  ✗ {item_id} | 重摘要异常: {e}")
            failed.append(target)
            continue

        if not _summary_applied(item) or not is_chinese_text(item.get("summary") or ""):
            print(f"  ✗ {item_id} | 仍未产出合格中文摘要，保持原状")
            failed.append(target)
            continue

        # Qdrant payload 不带原文；DB 只回写卡片字段，原始快照与溯源字段不动
        qdrant_item = {k: v for k, v in item.items() if k not in {"raw_content", "content_meta"}}
        try:
            await kb.upsert(qdrant_item)
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {item_id} | 写回知识库失败: {e}")
            failed.append(target)
            continue

        try:
            with get_session_factory()() as session:
                rec = (
                    session.query(CollectionRecord)
                    .filter(CollectionRecord.item_id == item_id)
                    .one_or_none()
                )
                if rec is not None:
                    rec.card_payload = qdrant_item
                    rec.summary_generated_at = now
                    session.commit()
        except Exception as e:  # noqa: BLE001 - Qdrant 已更新，DB 失败下次会重复处理但不丢数据
            print(f"  ✗ {item_id} | 写回数据库失败: {e}")
            failed.append(target)
            continue

        fixed.append(item)
        print(f"  ✓ {item_id} | {item.get('title')}")
        print(f"      {item.get('summary')}")

    return fixed, failed


def main() -> int:
    parser = argparse.ArgumentParser(description="用 README 重写套话类卡片摘要")
    parser.add_argument("--dry-run", action="store_true", help="只列出候选，不调模型不写库")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少张（0 = 不限）")
    parser.add_argument("--item-id", default="", help="只处理指定 item_id（调试用）")
    args = parser.parse_args()

    if not is_database_configured():
        print("✗ 未配置 DATABASE_URL")
        return 1

    targets = _load_targets(args.limit, args.item_id)
    print(f"候选卡片: {len(targets)} 张（有 README 且摘要为无描述类套话）")
    for t in targets[:20]:
        c = t["card"]
        print(f"  - {t['item_id']} | {c.get('title')} | {(c.get('summary') or '')[:50]!r}")

    if args.dry_run or not targets:
        return 0

    fixed, failed = asyncio.run(_process(targets))
    print("-" * 60)
    print(f"已修复: {len(fixed)} | 失败: {len(failed)}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
