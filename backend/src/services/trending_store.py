# Trending Store - GitHub 官方日榜快照的读写（PostgreSQL）
"""`trending_daily_snapshots` 表的唯一读写入口。

- 写入：按 `(day, scope)` upsert，重复抓取同一天只覆盖不新增
- 读取：按 scope 取最新一天 / 指定一天，附带最近 7 天可选日期
- 关联：按 `owner/repo` 匹配 `collection_records.card_payload->>'title'`，
  让官方榜能标出「站内已解读」并跳去卡片页

DB 未配置 / 不可用时读接口返回 None（路由降级为 `source=unavailable`），
写接口抛异常由调度器记日志，不让一次抓取失败拖垮服务。
"""

from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.db import get_session_factory, is_database_configured
from src.models.trending import TrendingSnapshot


def _iso_day(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    return str(value)[:10]


def save_snapshot(
    day: date,
    scope: str,
    items: List[Dict[str, Any]],
    *,
    source_url: str,
    parser_version: int = 1,
    captured_at: Optional[datetime] = None,
) -> None:
    """写入（或覆盖）某天某 scope 的快照。调用方保证 items 已通过解析校验。"""
    if not is_database_configured():
        raise RuntimeError("未配置 DATABASE_URL，无法写入 trending 快照")
    now = captured_at or datetime.now(timezone.utc)
    stmt = pg_insert(TrendingSnapshot).values(
        day=day,
        scope=scope,
        captured_at=now,
        items=items,
        item_count=len(items),
        parser_version=parser_version,
        source_url=source_url,
    )
    # 注意：不要写 stmt.excluded.items —— excluded 是类映射对象，`.items` 会命中
    # dict 的 items 方法而不是列，SQLAlchemy 会拿一个 bound method 去序列化 JSONB
    # 报「Object of type method is not JSON serializable」。这里直接复用本地值。
    stmt = stmt.on_conflict_do_update(
        index_elements=["day", "scope"],
        set_={
            "captured_at": now,
            "items": items,
            "item_count": len(items),
            "parser_version": parser_version,
            "source_url": source_url,
        },
    )
    with get_session_factory()() as session:
        session.execute(stmt)
        session.commit()


def _row_to_dict(row: TrendingSnapshot) -> Dict[str, Any]:
    return {
        "day": _iso_day(row.day),
        "scope": row.scope,
        "captured_at": row.captured_at,
        "items": row.items if isinstance(row.items, list) else [],
        "item_count": row.item_count,
        "parser_version": row.parser_version,
        "source_url": row.source_url,
    }


def get_snapshot(scope: str, day: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """取某天（缺省为最新一天）的快照；无数据 / DB 不可用返回 None。"""
    if not is_database_configured():
        return None
    try:
        with get_session_factory()() as session:
            query = select(TrendingSnapshot).where(TrendingSnapshot.scope == scope)
            if day is not None:
                query = query.where(TrendingSnapshot.day == day)
            query = query.order_by(TrendingSnapshot.day.desc()).limit(1)
            row = session.execute(query).scalar_one_or_none()
            return _row_to_dict(row) if row is not None else None
    except Exception as exc:  # noqa: BLE001 - 读接口降级而非 500
        logger.warning(f"[trending] 读取快照失败: {exc}")
        return None


def list_days(scope: str, limit: int = 7) -> List[str]:
    """最近 N 个有数据的日期（倒序），供前端日期切换。"""
    if not is_database_configured():
        return []
    try:
        with get_session_factory()() as session:
            query = (
                select(TrendingSnapshot.day)
                .where(TrendingSnapshot.scope == scope)
                .order_by(TrendingSnapshot.day.desc())
                .limit(max(1, min(limit, 31)))
            )
            return [d.isoformat() for d in session.execute(query).scalars().all()]
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[trending] 读取可用日期失败: {exc}")
        return []


def has_snapshot(day: date, scope: str) -> bool:
    """当天是否已有快照（调度器据此决定补跑 / 重试）。DB 不可用按「没有」处理，
    调用方抓取失败也会被捕获记录，不会因此死循环。"""
    if not is_database_configured():
        return False
    try:
        with get_session_factory()() as session:
            exists = session.execute(
                select(TrendingSnapshot.day).where(
                    TrendingSnapshot.day == day, TrendingSnapshot.scope == scope
                )
            ).first()
            return exists is not None
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[trending] 查询快照是否存在失败: {exc}")
        return False


def match_in_library(full_names: List[str]) -> Dict[str, str]:
    """把 `owner/repo` 映射到站内卡片 id（`gh-<id>`），未收录的不出现在结果里。

    匹配字段用 `card_payload->>'title'`（与 `github_fetcher` 的 title 同构），
    做了大小写归一（GitHub 仓库名大小写不敏感）。
    """
    names = sorted({n.strip().lower() for n in full_names if n and "/" in n})
    if not names or not is_database_configured():
        return {}
    try:
        from src.models.collection import CollectionRecord

        title_expr = func.lower(CollectionRecord.card_payload["title"].astext)
        with get_session_factory()() as session:
            rows = session.execute(
                select(CollectionRecord.item_id, title_expr).where(
                    CollectionRecord.source_platform == "github",
                    title_expr.in_(names),
                )
            ).all()
            return {title: item_id for item_id, title in rows if title and item_id}
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[trending] 匹配知识库仓库失败: {exc}")
        return {}


__all__ = [
    "get_snapshot",
    "has_snapshot",
    "list_days",
    "match_in_library",
    "save_snapshot",
]
