# Services - 收藏（服务端资产）
"""用户收藏落 PostgreSQL（阶段 3 行为溯源）。

把收藏从浏览器 localStorage 搬到服务端，解决三件事：
1. 换设备 / 清缓存后收藏还在；
2. 收藏可统计（「被收藏最多的卡片」这种运营指标才有得算）；
3. 收藏是**行为溯源**的一部分，与 user_activities 里的 bookmark 流水互相印证。

在此基础上扩展了**收藏整理**能力：自定义分类（单分类，可为空=未分类）、
收藏备注、待看 / 已读状态。分类删除时只把收藏移回未分类，绝不顺带删收藏。

与 learning/collection 服务不同，这里的失败**不吞掉**：收藏是用户显式动作，
静默失败会让用户以为「收藏成功了」却在下次打开时消失。
"""

import uuid
from typing import Any, Dict, List, Optional, Set, Union

from loguru import logger
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from src.core.db import get_session_factory, is_database_configured
from src.models.engagement import (
    BOOKMARK_STATUSES,
    BookmarkFolder,
    UserBookmark,
)

UserId = Union[uuid.UUID, str, None]

MAX_ITEM_ID_LEN = 64
MAX_FOLDER_NAME_LEN = 30
MAX_FOLDERS_PER_USER = 50
MAX_NOTE_LEN = 500

# 用来区分「调用方没传这个字段」与「显式传了 None」
_UNSET: Any = object()


class BookmarkError(RuntimeError):
    """收藏操作失败（由路由层转成统一错误契约）"""


class BookmarkInputError(RuntimeError):
    """收藏/分类的输入不合法或目标不存在（带 code / status_code，由路由层直译）"""

    def __init__(
        self, message: str, *, code: str = "INVALID_REQUEST", status_code: int = 400
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class FolderError(BookmarkInputError):
    """收藏分类的业务校验错误"""


def _coerce_user_id(value: UserId) -> Optional[uuid.UUID]:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _parse_uuid(value: Any) -> Optional[uuid.UUID]:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _require_uid(user_id: UserId) -> uuid.UUID:
    uid = _coerce_user_id(user_id)
    if uid is None:
        raise BookmarkError("收藏操作缺少有效用户标识。")
    return uid


def _require_db() -> None:
    if not is_database_configured():
        raise BookmarkError("收藏需要数据库支持，当前环境未配置 DATABASE_URL。")


def add_bookmark(user_id: UserId, item_id: str) -> bool:
    """收藏一张卡片；返回 True 表示本次新建，False 表示此前已收藏（幂等）"""
    _require_db()
    uid = _require_uid(user_id)
    item_id = (item_id or "").strip()
    if not item_id:
        raise BookmarkError("缺少要收藏的卡片 id。")
    if len(item_id) > MAX_ITEM_ID_LEN:
        raise BookmarkError("卡片 id 非法。")

    try:
        with get_session_factory()() as session:
            # ON CONFLICT DO NOTHING + RETURNING：一次往返同时拿到「是否新建」，
            # 且并发重复点击不会抛唯一约束错误
            stmt = (
                pg_insert(UserBookmark)
                .values(user_id=uid, item_id=item_id)
                .on_conflict_do_nothing(constraint="uq_user_bookmarks_user_id_item_id")
                .returning(UserBookmark.id)
            )
            created = session.execute(stmt).scalar_one_or_none() is not None
            # 必须显式提交：`with Session()` 退出时只 close，事务会被回滚 ——
            # 少了这一行，收藏会「报告成功但根本没存下来」，且重复点击永远返回新建。
            session.commit()
            return created
    except BookmarkError:
        raise
    except Exception as e:  # noqa: BLE001 - 转成业务错误，由路由层归一
        logger.error(f"❌ 收藏失败: {item_id} - {e}")
        raise BookmarkError("收藏失败，请稍后重试。")


def remove_bookmark(user_id: UserId, item_id: str) -> bool:
    """取消收藏；返回 True 表示确实删掉了一条（幂等）"""
    _require_db()
    uid = _require_uid(user_id)
    try:
        with get_session_factory()() as session:
            result = session.execute(
                delete(UserBookmark).where(
                    UserBookmark.user_id == uid, UserBookmark.item_id == item_id
                )
            )
            session.commit()
            return (result.rowcount or 0) > 0
    except Exception as e:  # noqa: BLE001
        logger.error(f"❌ 取消收藏失败: {item_id} - {e}")
        raise BookmarkError("取消收藏失败，请稍后重试。")


def is_bookmarked(user_id: UserId, item_id: str) -> bool:
    uid = _coerce_user_id(user_id)
    if not is_database_configured() or uid is None:
        return False
    try:
        with get_session_factory()() as session:
            return (
                session.execute(
                    select(UserBookmark.id).where(
                        UserBookmark.user_id == uid, UserBookmark.item_id == item_id
                    )
                ).scalar_one_or_none()
                is not None
            )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[WARN] 收藏状态查询失败: {item_id} - {e}")
        return False


def get_bookmarked_ids(user_id: UserId) -> Set[str]:
    """取该用户全部收藏的卡片 id（前端一次拉取即可渲染所有卡片的收藏态）"""
    uid = _coerce_user_id(user_id)
    if not is_database_configured() or uid is None:
        return set()
    try:
        with get_session_factory()() as session:
            rows = session.execute(
                select(UserBookmark.item_id).where(UserBookmark.user_id == uid)
            ).scalars()
            return {row for row in rows}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[WARN] 收藏 id 列表读取失败: {e}")
        return set()


def list_bookmarks(
    user_id: UserId,
    limit: int = 50,
    offset: int = 0,
    *,
    folder_id: Optional[str] = None,
    uncategorized: bool = False,
    status: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """按收藏时间倒序取收藏列表，可按分类 / 未分类 / 阅读状态过滤。

    返回行里带分类名（outerjoin 一次取回），前端列表不必再逐个查分类。
    """
    uid = _coerce_user_id(user_id)
    if not is_database_configured() or uid is None:
        return []
    try:
        with get_session_factory()() as session:
            query = (
                select(UserBookmark, BookmarkFolder.name)
                .outerjoin(BookmarkFolder, UserBookmark.folder_id == BookmarkFolder.id)
                .where(UserBookmark.user_id == uid)
            )
            if uncategorized:
                query = query.where(UserBookmark.folder_id.is_(None))
            elif folder_id:
                fid = _parse_uuid(folder_id)
                if fid is None:
                    return []
                query = query.where(UserBookmark.folder_id == fid)
            if status:
                query = query.where(UserBookmark.status == status)

            rows = session.execute(
                query.order_by(
                    UserBookmark.created_at.desc(), UserBookmark.id.desc()
                )
                .limit(max(1, min(limit, 2000)))
                .offset(max(0, offset))
            ).all()
            return [
                {
                    "item_id": bookmark.item_id,
                    "created_at": bookmark.created_at,
                    "folder_id": str(bookmark.folder_id) if bookmark.folder_id else None,
                    "folder_name": folder_name,
                    "note": bookmark.note,
                    "status": bookmark.status,
                }
                for bookmark, folder_name in rows
            ]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[WARN] 收藏列表读取失败: {e}")
        return []


def update_bookmark(
    user_id: UserId,
    item_id: str,
    *,
    folder_id: Any = _UNSET,
    note: Any = _UNSET,
    status: Any = _UNSET,
) -> Optional[Dict[str, Any]]:
    """更新一条收藏的分类 / 备注 / 阅读状态；收藏不存在返回 None。

    只修改调用方显式传入的字段（`_UNSET` 表示未传）。`folder_id=None` 表示移回未分类。
    """
    _require_db()
    uid = _require_uid(user_id)
    item_id = (item_id or "").strip()
    if not item_id:
        raise BookmarkInputError(
            "缺少要更新的卡片 id。", code="BOOKMARK_NOT_FOUND", status_code=404
        )

    if status is not _UNSET and status is not None and status not in BOOKMARK_STATUSES:
        raise BookmarkInputError(
            f"不支持的阅读状态：{status}。",
            code="INVALID_BOOKMARK_STATUS",
            status_code=400,
        )

    try:
        with get_session_factory()() as session:
            bookmark = (
                session.execute(
                    select(UserBookmark).where(
                        UserBookmark.user_id == uid, UserBookmark.item_id == item_id
                    )
                )
                .scalars()
                .first()
            )
            if bookmark is None:
                return None

            folder_name: Optional[str] = None
            if folder_id is not _UNSET:
                if folder_id is None:
                    bookmark.folder_id = None
                else:
                    fid = _parse_uuid(folder_id)
                    folder = session.get(BookmarkFolder, fid) if fid is not None else None
                    if folder is None or folder.user_id != uid:
                        raise FolderError(
                            "目标分类不存在。", code="FOLDER_NOT_FOUND", status_code=404
                        )
                    bookmark.folder_id = folder.id
                    folder_name = folder.name
            elif bookmark.folder_id is not None:
                existing = session.get(BookmarkFolder, bookmark.folder_id)
                folder_name = existing.name if existing is not None else None

            if note is not _UNSET:
                cleaned = (note or "").strip()
                if len(cleaned) > MAX_NOTE_LEN:
                    raise BookmarkInputError(
                        f"备注不能超过 {MAX_NOTE_LEN} 个字符。",
                        code="NOTE_TOO_LONG",
                        status_code=400,
                    )
                bookmark.note = cleaned or None

            if status is not _UNSET and status is not None:
                bookmark.status = status

            session.commit()
            return {
                "item_id": bookmark.item_id,
                "folder_id": str(bookmark.folder_id) if bookmark.folder_id else None,
                "folder_name": folder_name,
                "note": bookmark.note,
                "status": bookmark.status,
            }
    except BookmarkInputError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error(f"❌ 更新收藏失败: {item_id} - {e}")
        raise BookmarkError("更新收藏失败，请稍后重试。")


def count_bookmarks(user_id: UserId) -> int:
    uid = _coerce_user_id(user_id)
    if not is_database_configured() or uid is None:
        return 0
    try:
        with get_session_factory()() as session:
            return int(
                session.execute(
                    select(func.count(UserBookmark.id)).where(UserBookmark.user_id == uid)
                ).scalar()
                or 0
            )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[WARN] 收藏统计失败: {e}")
        return 0


# ==================== 收藏分类 ====================


def _clean_folder_name(name: str) -> str:
    cleaned = " ".join((name or "").split())
    if not cleaned:
        raise FolderError("分类名不能为空。", code="FOLDER_NAME_INVALID", status_code=400)
    if len(cleaned) > MAX_FOLDER_NAME_LEN:
        raise FolderError(
            f"分类名不能超过 {MAX_FOLDER_NAME_LEN} 个字符。",
            code="FOLDER_NAME_INVALID",
            status_code=400,
        )
    return cleaned


def list_folders(user_id: UserId) -> Dict[str, Any]:
    """列出用户的收藏分类（含每类收藏数、未分类数量）"""
    _require_db()
    uid = _require_uid(user_id)
    try:
        with get_session_factory()() as session:
            counts = dict(
                session.execute(
                    select(UserBookmark.folder_id, func.count(UserBookmark.id))
                    .where(UserBookmark.user_id == uid)
                    .group_by(UserBookmark.folder_id)
                ).all()
            )
            folders = (
                session.execute(
                    select(BookmarkFolder)
                    .where(BookmarkFolder.user_id == uid)
                    .order_by(
                        BookmarkFolder.sort_order.asc(), BookmarkFolder.created_at.asc()
                    )
                )
                .scalars()
                .all()
            )
            items = [
                {
                    "id": str(folder.id),
                    "name": folder.name,
                    "count": int(counts.get(folder.id, 0)),
                    "created_at": folder.created_at,
                }
                for folder in folders
            ]
            total = sum(int(value) for value in counts.values())
            return {
                "items": items,
                "count": len(items),
                "total_bookmarks": total,
                "uncategorized_count": int(counts.get(None, 0)),
            }
    except BookmarkError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error(f"❌ 收藏分类读取失败: {e}")
        raise BookmarkError("收藏分类加载失败，请稍后重试。")


def create_folder(user_id: UserId, name: str) -> Dict[str, Any]:
    """新建收藏分类（同一用户下大小写不敏感去重，数量有上限）"""
    _require_db()
    uid = _require_uid(user_id)
    cleaned = _clean_folder_name(name)

    try:
        with get_session_factory()() as session:
            existing_total = int(
                session.execute(
                    select(func.count(BookmarkFolder.id)).where(
                        BookmarkFolder.user_id == uid
                    )
                ).scalar()
                or 0
            )
            if existing_total >= MAX_FOLDERS_PER_USER:
                raise FolderError(
                    f"分类数量已达上限（{MAX_FOLDERS_PER_USER} 个）。",
                    code="FOLDER_LIMIT_REACHED",
                    status_code=400,
                )
            duplicate = session.execute(
                select(BookmarkFolder.id).where(
                    BookmarkFolder.user_id == uid,
                    func.lower(BookmarkFolder.name) == cleaned.lower(),
                )
            ).scalar_one_or_none()
            if duplicate is not None:
                raise FolderError(
                    f"已存在同名分类「{cleaned}」。",
                    code="FOLDER_NAME_DUPLICATE",
                    status_code=409,
                )

            folder = BookmarkFolder(user_id=uid, name=cleaned)
            session.add(folder)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                raise FolderError(
                    f"已存在同名分类「{cleaned}」。",
                    code="FOLDER_NAME_DUPLICATE",
                    status_code=409,
                )
            session.refresh(folder)
            return {
                "id": str(folder.id),
                "name": folder.name,
                "count": 0,
                "created_at": folder.created_at,
            }
    except BookmarkInputError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error(f"❌ 新建收藏分类失败: {e}")
        raise BookmarkError("新建分类失败，请稍后重试。")


def rename_folder(user_id: UserId, folder_id: str, name: str) -> Dict[str, Any]:
    """重命名收藏分类"""
    _require_db()
    uid = _require_uid(user_id)
    cleaned = _clean_folder_name(name)

    try:
        with get_session_factory()() as session:
            fid = _parse_uuid(folder_id)
            folder = session.get(BookmarkFolder, fid) if fid is not None else None
            if folder is None or folder.user_id != uid:
                raise FolderError("分类不存在。", code="FOLDER_NOT_FOUND", status_code=404)

            duplicate = session.execute(
                select(BookmarkFolder.id).where(
                    BookmarkFolder.user_id == uid,
                    BookmarkFolder.id != folder.id,
                    func.lower(BookmarkFolder.name) == cleaned.lower(),
                )
            ).scalar_one_or_none()
            if duplicate is not None:
                raise FolderError(
                    f"已存在同名分类「{cleaned}」。",
                    code="FOLDER_NAME_DUPLICATE",
                    status_code=409,
                )

            folder.name = cleaned
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                raise FolderError(
                    f"已存在同名分类「{cleaned}」。",
                    code="FOLDER_NAME_DUPLICATE",
                    status_code=409,
                )
            count = int(
                session.execute(
                    select(func.count(UserBookmark.id)).where(
                        UserBookmark.user_id == uid, UserBookmark.folder_id == folder.id
                    )
                ).scalar()
                or 0
            )
            return {
                "id": str(folder.id),
                "name": folder.name,
                "count": count,
                "created_at": folder.created_at,
            }
    except BookmarkInputError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error(f"❌ 重命名收藏分类失败: {e}")
        raise BookmarkError("重命名分类失败，请稍后重试。")


def delete_folder(user_id: UserId, folder_id: str) -> int:
    """删除收藏分类，其下收藏移回未分类；返回被移回的收藏数"""
    _require_db()
    uid = _require_uid(user_id)
    try:
        with get_session_factory()() as session:
            fid = _parse_uuid(folder_id)
            folder = session.get(BookmarkFolder, fid) if fid is not None else None
            if folder is None or folder.user_id != uid:
                raise FolderError("分类不存在。", code="FOLDER_NOT_FOUND", status_code=404)

            # 显式置空，不依赖数据库 SET NULL 级联（事务边界内更可控）
            moved = session.execute(
                update(UserBookmark)
                .where(UserBookmark.user_id == uid, UserBookmark.folder_id == folder.id)
                .values(folder_id=None)
            )
            session.delete(folder)
            session.commit()
            return int(moved.rowcount or 0)
    except BookmarkInputError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error(f"❌ 删除收藏分类失败: {e}")
        raise BookmarkError("删除分类失败，请稍后重试。")


__all__ = [
    "BookmarkError",
    "BookmarkInputError",
    "FolderError",
    "MAX_FOLDER_NAME_LEN",
    "MAX_FOLDERS_PER_USER",
    "MAX_NOTE_LEN",
    "add_bookmark",
    "count_bookmarks",
    "create_folder",
    "delete_folder",
    "get_bookmarked_ids",
    "is_bookmarked",
    "list_bookmarks",
    "list_folders",
    "remove_bookmark",
    "rename_folder",
    "update_bookmark",
]
