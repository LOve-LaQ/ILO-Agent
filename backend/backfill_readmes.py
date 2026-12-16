# Backfill Readmes - 存量仓库卡补 README 原文快照
"""为 `collection_records` 里「有卡片、没有原文」的 GitHub 仓库补抓 README。

## 两种模式

- 默认：只处理 `raw_content` 为空的记录，补抓 README（中文优先，没有则英文）。
- `--prefer-zh`：处理**已有快照但还没检查过中文版**的记录（`content_meta.lang`
  为空的历史快照）。探测到中文 README 就**覆盖替换**快照（meta.lang=zh），
  没有就把 `lang=en` 写回 meta，下次运行自动跳过。存量卡片一次补齐用这个模式。

## 为什么会有这批空缺

阶段 3 之前进知识库的卡片是直接写 Qdrant 的，从未走过 `collect_items`，自然也没有
README 富化（enrich 钩子只在采集时跑）。`backfill_provenance.py` 后来只补了溯源字段
（`source_url` / `raw_description`），`raw_content` 依旧是空 —— 于是抽屉里只剩一句简介。

另外，容器出网代理端口在代理软件重启后失效时，**连按需补抓也会静默失败**
（`fetch_readme` 吞异常返回 None）。跑本脚本前先确认容器能连 GitHub，否则会把
「网络不通」全部记成「这个仓库没有 README」。

## 与线上路径同源

写回复用 `collection_service._write_content_snapshot`：默认带 `raw_content IS NULL`
条件，和用户点开卡片触发的那次补抓是同一段代码。因此默认模式幂等、可重复执行，
也不会覆盖已有快照 —— 回填永远抢不过真实采集。`--prefer-zh` 用 `overwrite=True`
替换英文快照，是唯一允许改写已定稿快照的场景。

## 运行（在容器内跑，数据库与 Qdrant 都在 compose 网络里）

    docker compose cp backend/backfill_readmes.py api:/app/backfill_readmes.py
    docker compose exec -T api python backfill_readmes.py --dry-run          # 只看多少条待补
    docker compose exec -T api python backfill_readmes.py --prefer-zh --dry-run
    docker compose exec -T api python backfill_readmes.py --prefer-zh --limit 20
    docker compose exec -T api python backfill_readmes.py --prefer-zh        # 存量补中文版
"""

import argparse
import asyncio
import time
from typing import Any, Dict, List, Tuple

from loguru import logger
from sqlalchemy import text

from src.core.db import get_session_factory, is_database_configured
from src.modules.discovery.github_fetcher import (
    _finalize_readme,
    chinese_readme_links,
    fetch_chinese_readme,
    fetch_readme,
    github_headers,
    repo_full_name,
)
from src.services.collection_service import _write_content_snapshot

import httpx


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="存量仓库卡 README 原文快照回填")
    parser.add_argument("--dry-run", action="store_true", help="只统计待补数量，不发请求")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 条（默认全部）")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="并发数（默认 4，GitHub secondary rate limit 下别调大）",
    )
    parser.add_argument(
        "--include-no-url",
        action="store_true",
        help="把 source_url 解析不出 owner/repo 的记录也列出来（默认静默跳过）",
    )
    parser.add_argument(
        "--prefer-zh",
        action="store_true",
        help="存量为已有英文快照的卡片探测中文 README；命中则覆盖快照，未命中标记 lang=en",
    )
    return parser.parse_args()


def _load_targets(limit: int) -> List[Tuple[str, str]]:
    """列出待回填的 (item_id, source_url)。

    只认 `https://github.com/` 开头的地址：`source_platform` 是回填脚本推断出来的，
    历史数据里并不总是可靠；URL 才是能直接拿去请求 README 的那个字段。
    """
    sql = """
        select item_id, source_url
        from collection_records
        where raw_content is null
          and source_url like 'https://github.com/%'
        order by collected_at
    """
    if limit > 0:
        sql += f" limit {int(limit)}"
    with get_session_factory()() as session:
        rows = session.execute(text(sql)).all()
    return [(str(r[0]), str(r[1])) for r in rows]


async def _fill(
    targets: List[Tuple[str, str]], concurrency: int
) -> Dict[str, Any]:
    """逐条抓 README 并写回；返回计数与「抓不到」的明细。

    三类结果必须分开记，否则「没有 README」和「网络挂了」会混成同一个数字，
    下一次回填时又从头再猜一遍：
      - filled   本次抓到并写回
      - no_readme 仓库确实没有 README（API 404 / raw CDN 也 404）
      - no_url   地址解析不出 owner/repo（数据问题，不是网络问题）
    """
    semaphore = asyncio.Semaphore(max(1, concurrency))
    stats: Dict[str, Any] = {
        "filled": 0,
        "no_readme": [],
        "no_url": [],
        "chars": 0,
    }
    done = 0
    total = len(targets)
    started = time.monotonic()

    async with httpx.AsyncClient(
        timeout=30, headers=github_headers(), follow_redirects=True
    ) as client:

        async def _one(item_id: str, source_url: str) -> None:
            nonlocal done
            full_name = repo_full_name(source_url)
            if not full_name:
                stats["no_url"].append(item_id)
                return
            async with semaphore:
                result = await fetch_readme(full_name, client)
            if not result:
                stats["no_readme"].append(f"{item_id} ({full_name})")
                return
            # 复用线上写回逻辑：条件更新 + 失败只告警，与按需补抓完全同源
            _write_content_snapshot(item_id, result["content"], result["meta"])
            stats["filled"] += 1
            stats["chars"] += len(result["content"])
            done += 1
            if done % 50 == 0:
                elapsed = time.monotonic() - started
                logger.info(
                    f"进度 {done}/{total} · 已写入 {stats['filled']} 篇 · "
                    f"平均 {stats['chars'] / max(1, stats['filled']):.0f} 字 · {elapsed:.0f}s"
                )

        await asyncio.gather(*(_one(i, u) for i, u in targets), return_exceptions=True)

    stats["elapsed"] = time.monotonic() - started
    return stats


def _load_zh_targets(limit: int) -> List[Tuple[str, str, str]]:
    """列出「已有快照、但还没检查过中文版」的记录 (item_id, source_url, raw_content)

    新采集的快照 meta 一定带 lang（zh/en）；没有 lang 的都是中文优先策略上线前的
    历史快照。检查过但没有中文版的记录会被写回 lang=en，下次运行自动跳过。
    """
    sql = """
        select item_id, source_url, raw_content
        from collection_records
        where raw_content is not null
          and source_url like 'https://github.com/%'
          and content_meta->>'lang' is null
        order by collected_at
    """
    if limit > 0:
        sql += f" limit {int(limit)}"
    with get_session_factory()() as session:
        rows = session.execute(text(sql)).all()
    return [(str(r[0]), str(r[1]), str(r[2] or "")) for r in rows]


def _mark_lang_checked(item_id: str, lang: str) -> None:
    """给已有 content_meta 打上 lang 标记（没有中文版时标 en，避免下次重复探测）"""
    try:
        with get_session_factory()() as session:
            session.execute(
                text(
                    "update collection_records "
                    "set content_meta = coalesce(content_meta, '{}'::jsonb) "
                    "                  || jsonb_build_object('lang', :lang) "
                    "where item_id = :item_id"
                ),
                {"item_id": item_id, "lang": lang},
            )
            session.commit()
    except Exception as exc:  # noqa: BLE001 - 标记失败只影响下次重复探测
        logger.warning(f"[WARN] 写 lang 标记失败: {item_id} - {exc}")


async def _fill_zh(targets: List[Tuple[str, str, str]], concurrency: int) -> Dict[str, Any]:
    """为已有英文快照的卡片探测中文 README；命中就覆盖快照。

    hints 取自库里现存的英文 README 正文（顶部语言切换链接），省掉一轮盲目探测。
    """
    semaphore = asyncio.Semaphore(max(1, concurrency))
    stats: Dict[str, Any] = {
        "zh_filled": [],
        "no_zh": 0,
        "no_url": [],
        "chars": 0,
    }
    done = 0
    total = len(targets)
    started = time.monotonic()

    async with httpx.AsyncClient(
        timeout=30, headers=github_headers(), follow_redirects=True
    ) as client:

        async def _one(item_id: str, source_url: str, raw_content: str) -> None:
            nonlocal done
            full_name = repo_full_name(source_url)
            if not full_name:
                stats["no_url"].append(item_id)
                return
            hints = chinese_readme_links(raw_content)
            async with semaphore:
                result = await fetch_chinese_readme(full_name, client, hints=hints)
            if result:
                # 与线上 fetch_readme 同款收尾：截断 + fetched_at + lang
                result = _finalize_readme(result)
                # overwrite=True：存量英文快照换成中文版，这是唯一允许覆盖的场景
                _write_content_snapshot(
                    item_id, result["content"], result["meta"], overwrite=True
                )
                stats["zh_filled"].append(
                    f"{item_id} ({full_name}) -> {result['meta']['path']}"
                )
                stats["chars"] += len(result["content"])
            else:
                _mark_lang_checked(item_id, "en")
                stats["no_zh"] += 1
            done += 1
            if done % 50 == 0:
                elapsed = time.monotonic() - started
                logger.info(
                    f"[prefer-zh] 进度 {done}/{total} · 中文命中 {len(stats['zh_filled'])} 篇 · {elapsed:.0f}s"
                )

        await asyncio.gather(
            *(_one(i, u, c) for i, u, c in targets), return_exceptions=True
        )

    stats["elapsed"] = time.monotonic() - started
    return stats


def main() -> int:
    args = _parse_args()

    print("=" * 60)
    print("Backfill Readmes - 存量仓库卡 README 回填")
    print("=" * 60)

    if not is_database_configured():
        print("✗ 未配置 DATABASE_URL，无法回填。")
        return 1

    if args.prefer_zh:
        try:
            zh_targets = _load_zh_targets(args.limit)
        except Exception as e:  # noqa: BLE001 - 顶层失败要给非零退出码
            print(f"✗ 查询待探测清单失败: {e}")
            return 1
        print(
            f"待探测中文 README: {len(zh_targets)} 条（已有快照、content_meta.lang 为空）"
        )
        if args.dry_run:
            print("模式: dry-run（不会发请求、不会写库）")
            return 0
        if not zh_targets:
            print("没有需要探测的记录。")
            return 0
        stats = asyncio.run(_fill_zh(zh_targets, args.concurrency))
        print("-" * 60)
        print(f"命中中文并替换快照 : {len(stats['zh_filled'])}")
        if stats["zh_filled"]:
            print(f"平均正文字符       : {stats['chars'] // len(stats['zh_filled'])}")
        print(f"确认无中文（标 en）: {stats['no_zh']}")
        print(f"地址不可解析       : {len(stats['no_url'])}")
        print(f"耗时               : {stats['elapsed']:.1f}s")
        if stats["zh_filled"]:
            print("\n命中中文 README 的仓库（前 30 条）:")
            for line in stats["zh_filled"][:30]:
                print(f"  - {line}")
            if len(stats["zh_filled"]) > 30:
                print(f"  … 其余 {len(stats['zh_filled']) - 30} 条略")
        print("\n完成。")
        return 0

    try:
        targets = _load_targets(args.limit)
    except Exception as e:  # noqa: BLE001 - 顶层失败要给非零退出码
        print(f"✗ 查询待补清单失败: {e}")
        return 1

    print(f"待补记录: {len(targets)} 条（raw_content 为空且 source_url 指向 GitHub）")
    if args.dry_run:
        print("模式: dry-run（不会发请求、不会写库）")
        return 0
    if not targets:
        print("没有需要回填的记录。")
        return 0

    stats = asyncio.run(_fill(targets, args.concurrency))

    print("-" * 60)
    print(f"成功写入      : {stats['filled']}")
    if stats["filled"]:
        print(f"平均正文字符  : {stats['chars'] // stats['filled']}")
    print(f"仓库无 README : {len(stats['no_readme'])}")
    print(f"地址不可解析  : {len(stats['no_url'])}")
    print(f"耗时          : {stats['elapsed']:.1f}s")

    if stats["no_readme"]:
        print("\n以下仓库确实没有 README（不是抓取失败，重跑也不会变）:")
        for line in stats["no_readme"][:30]:
            print(f"  - {line}")
        if len(stats["no_readme"]) > 30:
            print(f"  … 其余 {len(stats['no_readme']) - 30} 条略")

    if args.include_no_url and stats["no_url"]:
        print("\nsource_url 解析不出 owner/repo:")
        for item_id in stats["no_url"][:30]:
            print(f"  - {item_id}")

    print("\n完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
