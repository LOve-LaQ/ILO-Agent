# Services - 采集溯源
"""采集链路统一入口（阶段 3 内容溯源）。

把「抓取 → 去重 → 摘要 → 入库 → 记录」收敛到一个编排里，让手动刷新与定时任务
共用同一条可追溯路径：

    start_batch()   -> collection_batches 落一条 running 批次
    collect_items() -> 去重 -> 摘要 -> store() -> collection_records 落记录
    finish_batch()  -> 回填计数与终态

去重的**真相源**是 `collection_records.item_id`（唯一约束），Redis 的
`crawled:item_ids` 降级为加速缓存并保持双写；未配置数据库时自动退化为
「只用 Redis」，保证无库环境下 demo 仍可用。
"""

import asyncio
import hashlib
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Union

from loguru import logger
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core import circuit_breaker
from src.core.config import settings
from src.core.db import get_session_factory, is_database_configured
from src.core.resilience import log_downstream_failure
from src.models.collection import CollectionBatch, CollectionRecord

BATCH_TRIGGER_MANUAL = "manual"
BATCH_TRIGGER_SCHEDULED = "scheduled"
# 脚本一次性灌库（如 backfill_repos_30d.py）。与前两者的区别是「谁触发的」——
# 事后查批次表时要能分清「用户点的 / 定时跑的 / 有人跑脚本灌的」。
BATCH_TRIGGER_SCRIPT = "script"

UserId = Union[uuid.UUID, str, None]

# 进度回调：`(stage, processed, total)`。同步函数而非协程 —— 它由采集链路在
# 关键节点直接调用，用 await 会把调用点污染成异步级联，而写入内存任务状态
# 本来就不需要等待任何东西。
ProgressCallback = Callable[[str, int, int], None]

# 卡片 `source`（展示名）-> 溯源用的平台标识。
# 仅用于没有显式 `source_platform` 的历史卡片；新采集由 fetcher 直接给出。
PLATFORM_BY_SOURCE: Dict[str, str] = {
    "GitHub Trending": "github",
    "Hacker News": "hackernews",
    "Lobsters": "lobsters",
    "dev.to": "devto",
    "Stack Overflow": "stackoverflow",
}

_redis_client = None


def get_redis_client():
    """采集侧 Redis 连接（与 tech_knowledge 共用同一个已抓取集合）"""
    global _redis_client
    if _redis_client is None:
        import redis as redis_lib

        _redis_client = redis_lib.Redis.from_url(
            os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
            decode_responses=True,
        )
    return _redis_client


# ==================== Redis（加速缓存，双写） ====================


def _crawled_set() -> str:
    """集合名以 tech_knowledge 为唯一来源，避免两处常量漂移"""
    from src.modules.discovery.tech_knowledge import CRAWLED_SET

    return CRAWLED_SET


# 与 collection_records.item_id 的列宽（String(64)）严格对齐：
# 超长 id 写不进真相源，就**绝不能**进 Redis 去重集合 —— 否则下一轮抓取会把它
# 当成「已采集」跳过，而真相源里根本没有它的记录，这张卡片就被永久跳过了。
# 「已采集」与「无记录」并存是静默数据丢失，且从表面上完全看不出来。
MAX_ITEM_ID_LENGTH = 64


def _is_recordable_item_id(item_id: str) -> bool:
    """item_id 是否是真相源存得下的 id（唯一口径，读写两侧共用）"""
    return bool(item_id) and len(item_id) <= MAX_ITEM_ID_LENGTH


def _redis_mark(item_ids: Sequence[str]) -> None:
    """把已采集的 id 镜像进 Redis（失败只告警：DB 才是真相源）

    只写 `_is_recordable_item_id` 认可的 id：与 `record_item` 用**同一个**判定，
    避免「DB 跳过、Redis 收下」这种两边口径不一致造成的永久漏采。
    """
    ids = [str(i) for i in item_ids if _is_recordable_item_id(str(i or ""))]
    if not ids:
        return
    try:
        get_redis_client().sadd(_crawled_set(), *ids)
    except Exception as e:  # noqa: BLE001 - 缓存失败不影响采集
        logger.warning(f"[WARN] Redis 标记已采集失败（不影响主流程）: {e}")


def _redis_collected(item_ids: Sequence[str]) -> Set[str]:
    """从 Redis 反查已采集的 id（逐条 sismember，量级为单次抓取条数）"""
    hits: Set[str] = set()
    try:
        client = get_redis_client()
        name = _crawled_set()
        for item_id in item_ids:
            if client.sismember(name, str(item_id)):
                hits.add(str(item_id))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[WARN] 读取 Redis 去重集合失败: {e}")
    return hits


# ==================== PostgreSQL（真相源） ====================


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_user_id(value: UserId) -> Optional[uuid.UUID]:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _sid(value: Optional[uuid.UUID]) -> Optional[str]:
    return str(value) if value is not None else None


def start_batch(
    kind: str,
    *,
    trigger: str = BATCH_TRIGGER_MANUAL,
    operator_user_id: UserId = None,
    params: Optional[Dict[str, Any]] = None,
    batch_id: Optional[uuid.UUID] = None,
) -> Optional[uuid.UUID]:
    """开一条 running 批次；未配置数据库时返回 None（调用方按「无溯源」继续）

    `batch_id` 允许调用方预生成：异步任务路径需要让「任务号」与「批次号」是
    同一个 id，前端只记一个标识，进程重启后也能用它回查批次终态。
    """
    if not is_database_configured():
        logger.warning("[WARN] 未配置数据库，本次采集不落溯源批次")
        return None
    try:
        with get_session_factory()() as session:
            batch = CollectionBatch(
                id=batch_id or uuid.uuid4(),
                kind=kind,
                trigger=trigger,
                operator_user_id=_coerce_user_id(operator_user_id),
                params=params,
                status="running",
            )
            session.add(batch)
            session.commit()
            return batch.id
    except Exception as e:  # noqa: BLE001 - 溯源失败不该阻断采集
        logger.warning(f"[WARN] 创建采集批次失败（继续采集）: {e}")
        return None


def finish_batch(
    batch_id: Optional[uuid.UUID],
    *,
    status: str,
    fetched_count: int = 0,
    new_count: int = 0,
    skipped_count: int = 0,
    failed_count: int = 0,
    stats: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
) -> None:
    """回填批次终态与计数

    stats 是「结果长什么样」的细分统计（如 README 富化的 target/filled）。
    传 None 时保持库里原值不动吗？不 —— 直接写 None：批次只收尾一次，
    收尾时不知道该写什么，就是这项观测本次不可得，留空比留旧值诚实。
    """
    if batch_id is None or not is_database_configured():
        return
    try:
        with get_session_factory()() as session:
            batch = session.get(CollectionBatch, batch_id)
            if batch is None:
                return
            batch.status = status
            batch.fetched_count = fetched_count
            batch.new_count = new_count
            batch.skipped_count = skipped_count
            batch.failed_count = failed_count
            batch.stats = stats
            batch.error = error
            batch.finished_at = _now()
            session.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[WARN] 回填采集批次失败: {e}")


# 孤儿批次判定阈值：单次抓取最长几分钟，超过这个时长还 running 就一定是进程没了
ORPHAN_THRESHOLD_MINUTES = 30


def get_batch(batch_id: Union[uuid.UUID, str]) -> Optional[Dict[str, Any]]:
    """读一条批次的终态（异步任务内存进度丢失后的兜底查询）

    异步接口把批次号当作任务号，所以进程重启后前端手里那个 id 仍然有效 ——
    过程看不到，但「跑完了没有、新增几条、为什么失败」都还在库里。
    """
    if not is_database_configured():
        return None
    try:
        parsed = batch_id if isinstance(batch_id, uuid.UUID) else uuid.UUID(str(batch_id))
    except (TypeError, ValueError):
        return None

    try:
        with get_session_factory()() as session:
            batch = session.get(CollectionBatch, parsed)
            if batch is None:
                return None
            # 耗时从库里算：内存进度丢了不代表「跑了多久」也丢了
            elapsed_ms = 0
            if batch.started_at and batch.finished_at:
                elapsed_ms = max(
                    0,
                    int((batch.finished_at - batch.started_at).total_seconds() * 1000),
                )
            return {
                "batch_id": str(batch.id),
                "kind": batch.kind,
                "trigger": batch.trigger,
                "status": batch.status,
                "fetched_count": batch.fetched_count,
                "new_count": batch.new_count,
                "skipped_count": batch.skipped_count,
                "failed_count": batch.failed_count,
                "stats": batch.stats,
                "error": batch.error,
                "elapsed_ms": elapsed_ms,
                "started_at": batch.started_at.isoformat() if batch.started_at else None,
                "finished_at": batch.finished_at.isoformat() if batch.finished_at else None,
            }
    except Exception as e:  # noqa: BLE001 - 查询失败按「查不到」处理
        logger.warning(f"[WARN] 读取采集批次失败: {batch_id} - {e}")
        return None


def recover_orphan_batches(*, older_than_minutes: int = ORPHAN_THRESHOLD_MINUTES) -> int:
    """把因进程重启而永远停在 running 的批次收尾为 failed，返回处理条数。

    **为什么必须在启动时做**：进程被 kill（热重载、崩溃、容器重启）时，正在跑的
    采集任务没有机会执行 `finish_batch`，批次就永远停在 running。此后运维看到一条
    「进行中」的记录，对应的任务却早已不存在；更糟的是它会让「最近一次采集到底
    成没成」这个最基本的运维问题无法回答。

    只处理超过阈值的老记录：正常任务本来就会在几分钟内结束，把阈值定得太小会
    误伤「正在另一台 worker 上跑」的批次。
    """
    if not is_database_configured():
        return 0
    try:
        cutoff = _now() - timedelta(minutes=older_than_minutes)
        with get_session_factory()() as session:
            result = session.execute(
                update(CollectionBatch)
                .where(
                    CollectionBatch.status == "running",
                    CollectionBatch.started_at < cutoff,
                )
                .values(
                    status="failed",
                    error="任务被进程重启中断（启动时自动收尾）",
                    finished_at=_now(),
                )
            )
            session.commit()
            count = int(result.rowcount or 0)
        if count:
            logger.warning(f"[WARN] 启动自检：{count} 条中断的采集批次已标记为 failed")
        return count
    except Exception as e:  # noqa: BLE001 - 启动自检失败不该阻断服务启动
        logger.warning(f"[WARN] 收尾孤儿批次失败（不影响启动）: {e}")
        return 0


def get_collected_ids(item_ids: Sequence[str]) -> Set[str]:
    """批量查「已带摘要进过知识库」的 item_id

    只认 `status='summarized'` 的记录：`failed` 表示摘要没成（或没进成知识库），
    下次抓取必须重试 —— 否则一次 LLM 抖动就会让卡片永久停在没摘要的状态。

    DB 与 Redis 取**并集**：Redis 是镜像，但历史回填尚未跑完时它可能比 DB 更全，
    此时若只信 DB 会把老卡片当新卡片重抓重摘要（白花 LLM 成本）。
    """
    wanted = {str(i) for i in item_ids if i}
    if not wanted:
        return set()

    collected: Set[str] = set()
    if is_database_configured():
        try:
            with get_session_factory()() as session:
                rows = (
                    session.execute(
                        select(CollectionRecord.item_id).where(
                            CollectionRecord.item_id.in_(wanted),
                            CollectionRecord.status == "summarized",
                        )
                    )
                    .scalars()
                    .all()
                )
            collected |= set(rows)
        except Exception as e:  # noqa: BLE001 - 查库失败退化为 Redis 去重
            logger.warning(f"[WARN] 查询采集记录失败，退化为 Redis 去重: {e}")

    return collected | _redis_collected(wanted)


def is_collected(item_id: str) -> bool:
    """单个条目是否已采集过"""
    return bool(get_collected_ids([item_id]))


def get_provenance(item_id: str) -> Optional[Dict[str, Any]]:
    """取一张卡片的完整内容溯源（记录 + 所属批次），供 /discover/cards/{id}/provenance 用。

    返回 None 表示数据库里没有这张卡片的采集记录 —— 可能是历史卡片（待回填）
    或内置示例数据，由路由层决定怎么表述，服务层不做「假装有」的兜底。
    """
    if not is_database_configured() or not item_id:
        return None
    try:
        with get_session_factory()() as session:
            record = session.execute(
                select(CollectionRecord).where(CollectionRecord.item_id == item_id)
            ).scalar_one_or_none()
            if record is None:
                return None

            batch = None
            if record.batch_id is not None:
                row = session.get(CollectionBatch, record.batch_id)
                if row is not None:
                    batch = {
                        "id": str(row.id),
                        "kind": row.kind,
                        "trigger": row.trigger,
                        "status": row.status,
                        "params": row.params,
                        "fetched_count": row.fetched_count,
                        "new_count": row.new_count,
                        "skipped_count": row.skipped_count,
                        "failed_count": row.failed_count,
                        "error": row.error,
                        "started_at": row.started_at,
                        "finished_at": row.finished_at,
                    }

            return {
                "item_id": record.item_id,
                "source_platform": record.source_platform,
                "source_url": record.source_url,
                "raw_description": record.raw_description,
                "collected_at": record.collected_at,
                "summary_generated_at": record.summary_generated_at,
                "status": record.status,
                "backfilled": record.backfilled,
                "card_payload": record.card_payload,
                "batch": batch,
            }
    except Exception as e:  # noqa: BLE001 - 溯源查询失败不该让页面炸掉
        logger.warning(f"[WARN] 读取卡片溯源失败: {item_id} - {e}")
        return None


def build_provenance(item: Dict[str, Any], *, status: str = "summarized") -> Dict[str, Any]:
    """从卡片抽出溯源字段（兼容没有显式 source_platform 的历史卡片）"""
    platform = item.get("source_platform")
    if not platform:
        source = item.get("source") or ""
        platform = PLATFORM_BY_SOURCE.get(source, source or None)
    return {
        "source_platform": platform,
        "source_url": item.get("source_url") or item.get("link"),
        # raw_description 缺失时退回 summary：对老卡片是近似值，由 backfilled 标记诚实标注
        "raw_description": item.get("raw_description") or item.get("summary"),
        # 原文快照由 attach_readmes 挂在卡片上；没抓到就是 None，不编造
        "raw_content": item.get("raw_content"),
        "content_meta": item.get("content_meta"),
        "status": status,
    }


def record_item(
    batch_id: Optional[uuid.UUID],
    item: Dict[str, Any],
    *,
    status: str = "summarized",
    backfilled: bool = False,
) -> None:
    """写入/更新一条采集记录

    `item_id` 唯一，因此 force 重摘要走 ON CONFLICT 覆盖：
    - `collected_at` 保留首次采集时间（不改），`summary_generated_at` 刷新；
    - `raw_description` 只在原值为空时补齐，避免被 LLM 改写后的 summary 污染；
    - `raw_content` 同 `raw_description`：快照一旦落定就不再改写，保证可回溯。
    """
    if not is_database_configured():
        return
    item_id = str(item.get("id") or "").strip()
    if not item_id:
        return
    # 长度判定与 Redis 侧共用同一个口径（见 _is_recordable_item_id）：
    # 放不进列宽的 id 一律不落溯源，也不进去重集合，两边必须一致
    if not _is_recordable_item_id(item_id):
        logger.warning(f"[WARN] item_id 过长，跳过溯源记录: {item_id[:80]}")
        return

    prov = build_provenance(item, status=status)

    try:
        with get_session_factory()() as session:
            stmt = pg_insert(CollectionRecord).values(
                id=uuid.uuid4(),
                item_id=item_id,
                batch_id=batch_id,
                source_platform=prov["source_platform"],
                source_url=prov["source_url"],
                raw_description=prov["raw_description"],
                raw_content=prov["raw_content"],
                content_meta=prov["content_meta"],
                collected_at=_now(),
                summary_generated_at=_now() if status == "summarized" else None,
                card_payload=item,
                status=prov["status"],
                backfilled=backfilled,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["item_id"],
                set_={
                    "batch_id": stmt.excluded.batch_id,
                    "source_platform": stmt.excluded.source_platform,
                    "source_url": stmt.excluded.source_url,
                    "raw_description": func.coalesce(
                        CollectionRecord.raw_description, stmt.excluded.raw_description
                    ),
                    # 原文快照同样「首次写入即定稿」：force 重摘要不会改写已有的
                    # README 快照，保证「采集时刻的原文」始终可回溯
                    "raw_content": func.coalesce(
                        CollectionRecord.raw_content, stmt.excluded.raw_content
                    ),
                    "content_meta": func.coalesce(
                        CollectionRecord.content_meta, stmt.excluded.content_meta
                    ),
                    "summary_generated_at": stmt.excluded.summary_generated_at,
                    "card_payload": stmt.excluded.card_payload,
                    "status": stmt.excluded.status,
                },
            )
            session.execute(stmt)
            session.commit()
    except Exception as e:  # noqa: BLE001 - 溯源失败不该阻断采集
        logger.warning(f"[WARN] 写入采集记录失败（不影响主流程）: {item_id} - {e}")


def _approx_collected_at(item: Dict[str, Any]) -> datetime:
    """历史卡片没有真实采集时间，退而取内容发布时间（近似）。

    `collected_at` 是非空列，而各平台的日期格式并不统一：解析失败时宁可留
    「当前时间」这个近似值，也不要让整批回填中途失败 —— 这批数据的
    `backfilled=True` 已经明确标注了「时间是近似值」。
    """
    raw = item.get("published_at") or item.get("created_at")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return _now()


def backfill_records(
    items: Sequence[Dict[str, Any]], *, dry_run: bool = False
) -> Dict[str, int]:
    """为历史卡片补写溯源记录（阶段 3 之前采集的卡片在库里没有记录）。

    不直接复用 `record_item`，因为回填的语义有三点不同：
    - **不覆盖**已有记录：真实采集信息永远比回填的近似值可信；
    - `collected_at` 取内容发布时间，而不是「回填那一刻」—— 否则整批历史卡片
      会被标成同一天采集，时间线一眼假；
    - `batch_id=None` 且 `backfilled=True`：没有真实批次就不编造批次。

    幂等：重复执行只会累加 skipped。返回 {scanned, backfilled, skipped, oversized}。
    """
    if not is_database_configured():
        raise RuntimeError(
            "未配置 DATABASE_URL，无法回填溯源记录。请在 backend/.env 中设置（格式见 .env.example）。"
        )

    seen: Dict[str, Dict[str, Any]] = {}
    oversized = 0
    for item in items:
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            continue
        if len(item_id) > 64:  # 与 collection_records.item_id 的列宽一致
            oversized += 1
            continue
        seen.setdefault(item_id, item)

    stats = {"scanned": len(seen), "backfilled": 0, "skipped": 0, "oversized": oversized}
    if not seen:
        return stats

    with get_session_factory()() as session:
        existing = set(
            session.execute(
                select(CollectionRecord.item_id).where(
                    CollectionRecord.item_id.in_(list(seen))
                )
            )
            .scalars()
            .all()
        )
        stats["skipped"] = len(existing)

        pending = [(item_id, item) for item_id, item in seen.items() if item_id not in existing]
        if dry_run or not pending:
            return stats

        rows: List[Dict[str, Any]] = []
        for item_id, item in pending:
            prov = build_provenance(item, status="summarized")
            rows.append(
                {
                    "id": uuid.uuid4(),
                    "item_id": item_id,
                    "batch_id": None,
                    "source_platform": prov["source_platform"],
                    "source_url": prov["source_url"],
                    "raw_description": prov["raw_description"],
                    "collected_at": _approx_collected_at(item),
                    # 未知就是未知：不假装知道自己什么时候生成的摘要
                    "summary_generated_at": None,
                    "card_payload": item,
                    "status": prov["status"],
                    "backfilled": True,
                }
            )
        session.execute(
            pg_insert(CollectionRecord)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["item_id"])
        )
        session.commit()
        stats["backfilled"] = len(rows)
        return stats


# ==================== 原文快照（「先读原文」） ====================


def _content_payload(record: Optional[CollectionRecord], item_id: str) -> Dict[str, Any]:
    """把采集记录转成原文响应（origin 由调用方判定）"""
    meta = (record.content_meta or {}) if record is not None else {}
    return {
        "card_id": item_id,
        "source_url": record.source_url if record is not None else None,
        "source_platform": record.source_platform if record is not None else None,
        "fallback_description": record.raw_description if record is not None else None,
        "content": record.raw_content if record is not None else None,
        # 逐段中文译文与原文分开返回；默认空，由调用方按指纹是否一致填入
        "content_zh": None,
        "translation": None,
        "truncated": bool(meta.get("truncated")),
        "meta": meta or None,
        "origin": "unavailable",
    }


def _write_content_snapshot(
    item_id: str, content: str, meta: Dict[str, Any], *, overwrite: bool = False
) -> None:
    """把按需补抓的结果回写成快照。

    默认条件带 `raw_content IS NULL`：并发打开同一张卡片时会各抓一次，但只有第一个
    写入生效 —— 后到的不会把先落定的快照冲掉。

    `overwrite=True` 只给「中文 README 回填」用：存量快照是英文版，探到中文版后需要
    覆盖替换（这是唯一允许改写已定稿快照的场景）。
    """
    try:
        with get_session_factory()() as session:
            stmt = update(CollectionRecord).where(CollectionRecord.item_id == item_id)
            if not overwrite:
                stmt = stmt.where(CollectionRecord.raw_content.is_(None))
            session.execute(stmt.values(raw_content=content, content_meta=meta))
            session.commit()
    except Exception as e:  # noqa: BLE001 - 回写失败不影响本次返回
        logger.warning(f"[WARN] 回写原文快照失败: {item_id} - {e}")


def _translation_payload(item_id: str, content: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    """取逐段中文译文（readme_translations），返回 content_zh + translation 元信息。

    - 单独成表、单独查询：raw_content 永不改写，译文与「AI 中文导读」是两个来源
    - 只有指纹与当前原文一致（is_fresh）时才返回 content_zh：原文更新后旧译文宁可不用，
      也不能让用户对着新原文读旧译文
    - 读取失败一律吞掉：译文是增强，不该让读原文这条主链路报错
    """
    empty: Dict[str, Any] = {"content_zh": None, "translation": None}
    if not is_database_configured():
        return empty
    try:
        from src.models.translation import ReadmeTranslation

        with get_session_factory()() as session:
            tr = session.get(ReadmeTranslation, item_id)
            if tr is None:
                return empty
            fp = _content_fingerprint(meta, content)
            fresh = tr.status == "done" and tr.source_fingerprint == fp
            tr_meta = tr.meta or {}
            translation = {
                "engine": tr.engine,
                "mode": tr.mode,
                "status": tr.status,
                "translated_at": tr.translated_at.isoformat() if tr.translated_at else None,
                "source_fingerprint": tr.source_fingerprint,
                "source_chars": tr.source_chars,
                "translated_source_chars": tr.translated_source_chars,
                "zh_chars": tr.zh_chars,
                "units_total": tr_meta.get("units_total"),
                "units_translated": tr_meta.get("units_translated"),
                "stopped_at": tr_meta.get("stopped_at"),
                "appendix_skipped": tr_meta.get("appendix_skipped") or [],
                "is_fresh": fresh,
            }
            return {"content_zh": tr.content_zh if fresh else None, "translation": translation}
    except Exception as e:  # noqa: BLE001 - 译文读取失败不影响读原文
        logger.warning(f"[WARN] 读取逐段译文失败: {item_id} - {e}")
        return empty


async def get_or_fetch_card_content(item_id: str) -> Dict[str, Any]:
    """读一张卡片的原文（README）快照，缺失时按需补抓一次。

    三种来源，用 `origin` 区分，前端据此决定展示方式：
    - `snapshot`    本地已有快照（refresh 时预取的成果）→ 零网络开销直接返回
    - `on_demand`   存量卡片没有快照 → 实时抓一次并回写，再打开就走 snapshot
    - `unavailable` 抓不到（非 GitHub 仓库 / 无 README / 网络失败）→ 退回 raw_description

    读取路径全部吞异常：原文是锦上添花，不该让卡片详情页炸掉。
    """
    if not is_database_configured():
        return _content_payload(None, item_id)

    from src.modules.discovery.github_fetcher import fetch_readme_standalone, repo_full_name

    try:
        with get_session_factory()() as session:
            record = session.execute(
                select(CollectionRecord).where(CollectionRecord.item_id == item_id)
            ).scalar_one_or_none()
    except Exception as e:  # noqa: BLE001 - 读原文失败不该让页面炸掉
        logger.warning(f"[WARN] 读取卡片原文失败: {item_id} - {e}")
        return _content_payload(None, item_id)

    payload = _content_payload(record, item_id)
    if record is None:
        return payload
    if record.raw_content:
        tr = _translation_payload(item_id, record.raw_content, record.content_meta or {})
        return {**payload, **tr, "origin": "snapshot"}

    full_name = repo_full_name(record.source_url)
    if not full_name:
        return payload

    fetched = await fetch_readme_standalone(full_name)
    if not fetched:
        return payload

    _write_content_snapshot(item_id, fetched["content"], fetched["meta"])
    tr = _translation_payload(item_id, fetched["content"], fetched["meta"] or {})
    return {
        **payload,
        "content": fetched["content"],
        **tr,
        "meta": fetched["meta"],
        "truncated": bool(fetched["meta"].get("truncated")),
        "origin": "on_demand",
    }


# ==================== 中文导读（无中文 README 的兜底） ====================


def _digest_payload(item_id: str) -> Dict[str, Any]:
    """中文导读响应的空骨架（origin / reason 由调用方按实际情况填）"""
    return {
        "card_id": item_id,
        "digest": None,
        "source_fingerprint": None,
        "generated_at": None,
        "fallback_description": None,
        "origin": "unavailable",
        "reason": None,
    }


def _content_fingerprint(meta: Dict[str, Any], content: str) -> str:
    """原文指纹：绑定「这份导读是针对哪一版原文生成的」。

    优先用 git blob sha（权威且廉价）；raw CDN 兜底路径拿不到 sha 时退回内容摘要 ——
    不能因为拿不到 sha 就退化成「永不过期」，那样 README 更新后导读会一直对不上原文，
    而用户看到的中文和英文原文说的不是一回事，是最难排查的一类错配。
    """
    sha = (meta or {}).get("sha")
    if sha:
        return str(sha)
    return hashlib.md5((content or "").encode("utf-8")).hexdigest()


def _write_content_digest(item_id: str, digest: str, meta: Dict[str, Any]) -> None:
    """回写中文导读。

    与原文快照的「只写一次」不同，这里**允许覆盖**：原文更新后正是靠覆盖来刷新导读，
    所以不能带 `IS NULL` 条件（那样旧导读会永远钉在库里）。
    """
    try:
        with get_session_factory()() as session:
            session.execute(
                update(CollectionRecord)
                .where(CollectionRecord.item_id == item_id)
                .values(content_digest_zh=digest, content_digest_meta=meta)
            )
            session.commit()
    except Exception as e:  # noqa: BLE001 - 回写失败不影响本次返回
        logger.warning(f"[WARN] 回写中文导读失败: {item_id} - {e}")


async def _generate_digest(record: CollectionRecord, item_id: str, content: str) -> Optional[str]:
    """调用 LLM 生成中文导读；模型不可用或输出不合格时返回 None（调用方据此降级）"""
    from src.modules.discovery.summary_spec import build_digest_prompt, is_chinese_text

    try:
        from src.modules.agent.state_machine import summary_llm
    except Exception as e:  # noqa: BLE001 - 模型载入失败要如实降级，不能连带端点报错
        logger.warning(f"[WARN] 载入摘要模型失败，无法生成中文导读: {e}")
        return None
    if summary_llm is None:
        logger.warning("[WARN] 摘要模型不可用，无法生成中文导读")
        return None

    # 标题优先取入库快照，其次从 source_url 反推 owner/repo
    from src.modules.discovery.github_fetcher import repo_full_name

    title = (
        (record.card_payload or {}).get("title")
        or repo_full_name(record.source_url)
        or item_id
    )

    prompt = build_digest_prompt(
        title=title,
        raw_description=record.raw_description or "",
        readme=content,
    )
    # 熔断打开：摘要下游已连续失败，这次导读直接判为「生成不了」，
    # 由调用方按既有的 unavailable 分支优雅降级。
    if circuit_breaker.is_open(circuit_breaker.LLM_SUMMARY):
        logger.warning(
            "event=circuit_open downstream=llm_summary action=skip scope=card_digest"
        )
        return None

    _started = time.monotonic()
    try:
        # timeout 按次传入：客户端默认值只作兜底；导读与批量摘要同档位。
        #
        # 【为什么用 tracked_invoke】导读是「按卡片计费」的接口，成本必须落到账本上，
        # 否则管理页只能看到对话的成本，而实际最贵的往往是这一条。包装后异常行为不变。
        from src.services.llm_usage import tracked_invoke

        result = await tracked_invoke(
            summary_llm,
            prompt,
            purpose="digest",
            timeout=settings.llm_summary_timeout,
        )
    except Exception as e:  # noqa: BLE001 - 生成失败降级，不让端点 500
        circuit_breaker.record_failure(circuit_breaker.LLM_SUMMARY)
        log_downstream_failure(
            downstream="llm_summary",
            exc=e,
            elapsed_ms=(time.monotonic() - _started) * 1000,
            timeout_s=settings.llm_summary_timeout,
            scope=f"card_digest:{item_id}",
        )
        return None
    circuit_breaker.record_success(circuit_breaker.LLM_SUMMARY)

    digest = (getattr(result, "content", "") or "").strip()
    # 与卡片摘要同一道中文化闸门：模型偶尔会用英文作答，放行就等于白花一次钱
    if not is_chinese_text(digest):
        logger.warning(f"[WARN] 中文导读输出非中文，丢弃: {item_id} - {digest[:60]!r}")
        return None
    return digest


async def get_or_generate_content_digest(item_id: str) -> Dict[str, Any]:
    """取一张卡片的中文导读；没有就按需生成一次并长期复用。

    `origin` 语义（前端据此决定展示方式）：
    - `cache`       命中本地导读且原文版本未变 → 零成本直接返回
    - `generated`   本次实时生成并已回写，后续请求会变成 cache
    - `unavailable` 生成不了（没有原文 / 模型不可用 / 输出不合格），带 `reason` 与
                    `fallback_description`，由前端优雅降级

    原文缺失时会先走一次按需补抓（复用 get_or_fetch_card_content），这样存量卡片
    第一次点「中文导读」也能用，而不是要求用户先去点一次原文。
    """
    from src.modules.discovery.summary_spec import is_chinese_text

    payload = _digest_payload(item_id)
    if not is_database_configured():
        payload["reason"] = "db_unavailable"
        return payload

    try:
        with get_session_factory()() as session:
            record = session.execute(
                select(CollectionRecord).where(CollectionRecord.item_id == item_id)
            ).scalar_one_or_none()
    except Exception as e:  # noqa: BLE001 - 读库失败不该让详情页炸掉
        logger.warning(f"[WARN] 读取卡片导读失败: {item_id} - {e}")
        payload["reason"] = "db_error"
        return payload

    if record is None:
        payload["reason"] = "not_found"
        return payload

    payload["fallback_description"] = record.raw_description

    content = record.raw_content
    meta = record.content_meta or {}
    if not content:
        fetched = await get_or_fetch_card_content(item_id)
        content = fetched.get("content")
        meta = fetched.get("meta") or {}

    if not content:
        # 没有原文就没有素材，绝不靠「标题 + 一行描述」硬编一份导读
        payload["reason"] = "no_readme"
        return payload

    fingerprint = _content_fingerprint(meta, content)
    cached_meta = record.content_digest_meta or {}
    cached = record.content_digest_zh
    if cached and is_chinese_text(cached) and cached_meta.get("source_fingerprint") == fingerprint:
        payload.update(
            {
                "digest": cached,
                "source_fingerprint": fingerprint,
                "generated_at": cached_meta.get("generated_at"),
                "origin": "cache",
            }
        )
        return payload

    digest = await _generate_digest(record, item_id, content)
    if not digest:
        payload["reason"] = "generation_failed"
        return payload

    generated_at = datetime.now(timezone.utc).isoformat()
    _write_content_digest(
        item_id,
        digest,
        {
            "source_fingerprint": fingerprint,
            "source_chars": len(content),
            "generated_at": generated_at,
        },
    )
    payload.update(
        {
            "digest": digest,
            "source_fingerprint": fingerprint,
            "generated_at": generated_at,
            "origin": "generated",
        }
    )
    return payload


# ==================== 编排 ====================

@dataclass
class CollectResult:
    """一次采集的结果摘要（路由与调度器共用）"""

    status: str  # ok | partial | error | empty
    kind: str
    batch_id: Optional[str] = None
    fetched_count: int = 0
    new_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    # 细分统计（当前只有 README 富化的 target/filled）。为 None 表示本次没做富化，
    # 而不是「做了但全成功」—— 这两种情况在 UI 上要说得不一样。
    stats: Optional[Dict[str, int]] = None
    message: Optional[str] = None


def _summary_applied(item: Dict[str, Any]) -> bool:
    """摘要是否成功且**中文化**地落到卡片上。

    两道闸门缺一不可：
    1. `category` 存在 —— `_apply_summary` 走完的痕迹（分类受控，必然写入）
    2. `summary` 是中文 —— 摘要失败时卡片上留的是 GitHub 英文原描述，
       只看 category 会把它放行，卡片介绍就直接变英文了
    """
    from src.modules.discovery.summary_spec import is_chinese_text

    return "category" in item and is_chinese_text(item.get("summary") or "")


async def collect_items(
    *,
    kind: str,
    fetch: Callable[[], Awaitable[List[Dict[str, Any]]]],
    store: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    trigger: str = BATCH_TRIGGER_MANUAL,
    operator_user_id: UserId = None,
    params: Optional[Dict[str, Any]] = None,
    force: bool = False,
    summarize: bool = True,
    persist: bool = True,
    enrich: Optional[Callable[[List[Dict[str, Any]]], Awaitable[List[Dict[str, Any]]]]] = None,
    batch_id: Optional[uuid.UUID] = None,
    on_progress: Optional[ProgressCallback] = None,
) -> CollectResult:
    """抓取 -> 去重 -> 摘要 -> 入库 -> 记录溯源 的统一编排

    Args:
        kind: repo | article
        fetch: 采集函数，返回原始卡片列表
        store: 写入知识库的回调（通常是 kb.upsert）；为 None 时只做溯源记录
        force: True 时忽略去重，全量重摘要并覆盖
        summarize: False 时跳过 LLM 摘要（卡片按原样归档）
        persist: False 时既不落溯源记录也不写 Redis 标记。知识库不可用的降级
            路径必须传 False —— 卡片其实没进知识库，若标记为「已采集」，
            等知识库恢复后这批卡片会被永久跳过
        enrich: 可选的富化钩子（如补 README 原文快照），在去重之后、摘要之前调用，
            因此只作用于真正入库的新卡，且摘要 prompt 能读到 README 摘录；
            抛异常只记警告，不影响采集主流程
        batch_id: 已开好的批次号。异步任务路径会先 `start_batch()` 拿到批次号，
            再把它同时当作任务 id 传进来 —— 这样「进度」和「终态真相」共用一个
            id，进程重启丢了内存进度时，前端仍能按同一个 id 查到批次结局
        on_progress: 进度回调 `(stage, processed, total)`，供异步任务向轮询端
            上报真实进度。同步调用、异常被吞 —— 进度上报绝不能反过来影响采集
    """
    from src.modules.discovery.github_fetcher import summarize_items

    def _progress(stage: str, processed: int = 0, total: int = 0) -> None:
        """上报进度：吞掉一切异常（上报失败不该让整批采集失败）"""
        if on_progress is None:
            return
        try:
            on_progress(stage, processed, total)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[WARN] 采集进度上报失败（不影响采集）: {e}")

    if batch_id is None:
        batch_id = start_batch(
            kind,
            trigger=trigger,
            operator_user_id=operator_user_id,
            params=params,
        )

    _progress("fetching")
    try:
        items = await fetch()
    except Exception as e:  # noqa: BLE001 - 采集异常要落批次再往上抛
        logger.error(f"❌ 采集失败({kind}): {e}")
        finish_batch(batch_id, status="failed", error=str(e)[:1000])
        raise

    if not items:
        finish_batch(batch_id, status="succeeded")
        return CollectResult(
            status="empty",
            kind=kind,
            batch_id=_sid(batch_id),
            message="未返回数据，可能触发限流或网络不可达",
        )

    # 从这里到 finish_batch 之间任何**未预料**的异常，都会把批次永远留在
    # running —— 批次只开不关，等于溯源链路里留了一条假的「进行中」，运维看到
    # 的是一条不推进的记录，而真正的原因已经被异常带走了。fetch 有保护、单条
    # 入库/富化失败各自兜住、finish_batch 自身也吞异常，所以这里只需再补一道
    # 兜底：出了意外也要把终态落下去，然后再把异常抛给调用方。
    try:
        fetched_count = len(items)
        ids = [str(i.get("id")) for i in items]
        _progress("deduping", 0, fetched_count)
        if force:
            new_items, skipped_count = list(items), 0
        else:
            already = get_collected_ids(ids)
            new_items = [i for i in items if str(i.get("id")) not in already]
            skipped_count = fetched_count - len(new_items)

        # 富化放在摘要之前：摘要 prompt 要读 README 摘录，很多仓库的 GitHub 描述
        # 为空，只看一行描述只能写出「无描述、无法确定」的废话卡片。
        # 富化仍只在去重之后执行：只为真正要入库的新卡付费，已采集卡片不重复抓。
        if enrich is not None and new_items:
            # 不报 total：这个阶段是逐条抓 README，没有「批」的概念，报个 0/N
            # 只会让用户看到「已处理 0/1」卡住不动。前端此时用不确定态更诚实。
            _progress("enriching")
            try:
                new_items = await enrich(new_items)
            except Exception as e:  # noqa: BLE001 - 富化是锦上添花，不该让整批失败
                logger.warning(f"[WARN] 卡片富化失败（不影响采集）: {e}")

        if summarize and new_items:
            _progress("summarizing", 0, len(new_items))
            try:
                new_items = await summarize_items(
                    new_items,
                    kind=kind,
                    # 摘要是最长的一段（每批 20 条一次 LLM），把真实批次进度
                    # 透传给轮询端；否则前端只能靠猜
                    on_progress=lambda done, total: _progress("summarizing", done, total),
                )
            except Exception as e:  # noqa: BLE001
                # 摘要链路的整体异常（`_summarize_batch` 之外的意外：模块导入失败、
                # 客户端构造失败、网络库抛错等）。绝不能让它冒出去 —— 那样批次会
                # 卡在 running，这批卡片也不会被记为失败，下次抓取还会被当成已处理。
                # 这里**不改** `summarize`：让下面的循环按 `_summary_applied` 逐条
                # 判定，已摘要成功的照常入库，没摘要成的记为 failed 等下次重试。
                logger.error(f"❌ 摘要环节异常({kind})，未摘要成的卡片将记为失败待重试: {e}")

        # 富化结果的可见化：只数「真正尝试过」的卡片。
        # 分母不能按 `type == repo` 反推 —— 解析不出 owner/repo 的链接会被误算成
        # 「抓失败了」，于是失败率永远不是 0，指标一旦常亮就没人再看它。
        # 标记由 attach_readmes 打上，这里读完立刻 pop，不让它流到溯源记录或 Qdrant。
        enrich_stats: Dict[str, int] = {}
        if enrich is not None and new_items:
            readme_target = 0
            readme_filled = 0
            for item in new_items:
                if not item.pop("_readme_target", False):
                    continue
                readme_target += 1
                if item.get("raw_content"):
                    readme_filled += 1
            if readme_target:
                enrich_stats = {
                    "readme_target": readme_target,
                    "readme_filled": readme_filled,
                }

        failed_count = 0
        _progress("storing", 0, len(new_items))
        for done, item in enumerate(new_items, start=1):
            # 用 try/finally 而不是在三个出口各写一次进度：循环体里有两条
            # `continue`（摘要闸门未过、单条入库失败），逐个补上报迟早会漏一个，
            # 于是进度条在最需要它的时候停住不动。
            try:
                item_id = str(item.get("id") or "")
                # 不要求摘要时，卡片按原样就是终态
                finalized = True if not summarize else _summary_applied(item)

                # 未通过摘要闸门的卡片**绝不能入库**：卡片介绍直接展示 summary，一旦把
                # 「摘要没跑成、还带着英文原描述」的卡片写进知识库，用户看到的就是一张
                # 英文卡片，而且它只有在下一轮采集再次碰到同一个仓库时才可能被覆盖
                # （榜单早已换了一批）。所以入库必须后置到闸门之后。
                if not finalized:
                    failed_count += 1
                    if persist:
                        record_item(batch_id, item, status="failed")
                    logger.warning(f"[WARN] 摘要未中文化，暂不入库: {item_id}")
                    continue

                if store is not None:
                    try:
                        await store(item)
                    except Exception as e:  # noqa: BLE001 - 单条入库失败不影响整批
                        failed_count += 1
                        if persist:
                            record_item(batch_id, item, status="failed")
                        logger.warning(f"[WARN] 卡片入库失败: {item_id} - {e}")
                        # 不写 Redis 标记：下次还能重试，避免「永久丢失」被缓存掩盖
                        continue

                if persist:
                    record_item(batch_id, item, status="summarized")
                    _redis_mark([item_id])
            finally:
                _progress("storing", done, len(new_items))

        if failed_count == 0:
            batch_status = "succeeded"
        elif failed_count < len(new_items):
            batch_status = "partial"
        else:
            batch_status = "failed"

        # 返回给调用方的 status 必须与批次终态是**同一个事实**。
        # 这里原来硬编码 "ok"：23 条全部入库失败、批次已落 failed，路由却拿到
        # status=ok 原样返回，前端于是弹出「✅ 新增 23 条」而知识库一条都没多 ——
        # 失败被 UI 抹平了，用户只能看到「抓取成功但数量没变」，排查时还得反推。
        # 注意 "empty" 是另一个语义（没抓到数据），由上面的早返回分支负责。
        result_status = {
            "succeeded": "ok",
            "partial": "partial",
            "failed": "error",
        }[batch_status]

        finish_batch(
            batch_id,
            status=batch_status,
            fetched_count=fetched_count,
            new_count=len(new_items),
            skipped_count=skipped_count,
            failed_count=failed_count,
            stats=enrich_stats or None,
            # 非异常路径也要留下原因：否则 failed 批次在库里只有状态没有理由，
            # 只能去翻日志才能知道「为什么全失败了」
            error=(
                None
                if failed_count == 0
                else f"{failed_count}/{len(new_items)} 条未入库（摘要未中文化或写入失败，详见日志）"
            ),
        )
        logger.info(
            f"{'⚠️' if failed_count else '✅'} 采集完成({kind})：新增 {len(new_items)} 条，"
            f"跳过 {skipped_count} 条，失败 {failed_count} 条"
            + (
                f"，README 富化 {enrich_stats['readme_filled']}/{enrich_stats['readme_target']}"
                if enrich_stats
                else ""
            )
        )
        return CollectResult(
            status=result_status,
            kind=kind,
            batch_id=_sid(batch_id),
            fetched_count=fetched_count,
            new_count=len(new_items),
            skipped_count=skipped_count,
            failed_count=failed_count,
            stats=enrich_stats or None,
        )
    except Exception as e:  # noqa: BLE001 - 兜底：批次绝不能停在 running
        logger.error(f"❌ 采集编排异常({kind}): {e}")
        finish_batch(batch_id, status="failed", error=str(e)[:1000])
        raise


__all__ = [
    "BATCH_TRIGGER_MANUAL",
    "BATCH_TRIGGER_SCHEDULED",
    "BATCH_TRIGGER_SCRIPT",
    "PLATFORM_BY_SOURCE",
    "CollectResult",
    "backfill_records",
    "build_provenance",
    "collect_items",
    "finish_batch",
    "get_batch",
    "get_collected_ids",
    "get_or_fetch_card_content",
    "get_provenance",
    "get_redis_client",
    "is_collected",
    "record_item",
    "recover_orphan_batches",
    "start_batch",
]
