# Admin Routes - 管理后台 API
"""阶段 6：管理员可运行时管理「功能开关」与「用户角色」。

- GET   /admin/features             : 列出全部功能开关（含默认值）
- PATCH /admin/features/{key}       : 开 / 关某个功能模块
- GET   /admin/users                : 用户列表（含角色）
- PATCH /admin/users/{id}/role      : 调整某个用户的角色
- DELETE /admin/users/{id}          : 删除某个账号（立即清除个人数据并匿名化）
- GET   /admin/llm/usage            : LLM 成本面板
- POST  /admin/diagnostics/proxy    : 出网代理自检（隧道到宿主机的必经环节）
- GET   /admin/diagnostics/proxy/history : 最近几次自检记录

契约：
- 全部要求 **admin 角色**（见 api/deps.py 的 require_admin）
- 开关改动**立即生效**：`is_enabled` 每次直读数据库，不做进程内缓存，
  否则演示时会出现「明明关了却还在跑」
- 角色只能改「不是自己」的账号：允许管理员给自己降权，等于给系统留了一个
  「最后一个管理员把自己锁在门外」的死局
"""

from datetime import datetime, timezone
from typing import Any, Dict, Optional
from uuid import UUID

from fastapi import APIRouter, Query, Request
from loguru import logger
from pydantic import ValidationError
from sqlalchemy import select

from src.api.deps import AdminUser, DbSession
from src.core.config import settings
from src.core.errors import ERROR_RESPONSES, ILOException
from src.core.roles import ROLE_ADMIN, VALID_ROLES, effective_role, parse_emails
from src.models.collection import CollectionRecord
from src.models.user import User
from src.schemas.auth import SimpleMessageResponse
from src.schemas.admin import (
    AdminCardItem,
    AdminCardListResponse,
    AdminCardUpdateRequest,
    AdminUserItem,
    AdminUserListResponse,
    AdminUserRoleUpdateRequest,
    FeatureFlagItem,
    FeatureFlagListResponse,
    FeatureFlagUpdateRequest,
    LlmUsageResponse,
)
from src.schemas.diagnostics import (
    ProxyDiagnosticResponse,
    ProxyHistoryItem,
    ProxyHistoryListResponse,
)
from src.services.activity_service import log_activity
from src.services.diagnostics import (
    HISTORY_FILE,
    read_history,
    run_proxy_diagnostic,
)
from src.services.feature_flags import (
    FLAG_DEFINITIONS,
    list_flags,
    set_flag,
)
from src.services.llm_cost import build_usage_report
from src.services.retention_cleanup import anonymize_user

router = APIRouter(prefix="/admin", tags=["Admin"], responses=ERROR_RESPONSES)

# 由配置白名单强制提权的账号：改数据库角色不会生效，必须明确指出，
# 否则管理员会以为「按钮坏了」
_WHITELIST_HINT = (
    "该账号由 ADMIN_EMAILS 配置白名单强制为管理员，改角色不会生效。"
    "如需调整，请修改 backend/.env 后重启服务。"
)


@router.get("/features", response_model=FeatureFlagListResponse)
def get_feature_flags(user: AdminUser, db: DbSession) -> FeatureFlagListResponse:
    """列出全部功能开关。

    即使某个开关从未被改过也会出现在列表里（值取自代码默认值）——
    管理员需要看到「全貌」，而不是「只有被改过的那几个」。
    """
    items = list_flags(db)
    return FeatureFlagListResponse(items=items, count=len(items))


@router.patch("/features/{key}", response_model=FeatureFlagItem)
def update_feature_flag(
    key: str, data: FeatureFlagUpdateRequest, user: AdminUser, db: DbSession
) -> FeatureFlagItem:
    """开启 / 关闭一个功能模块。

    `key` 必须是 `services/feature_flags.py` 里注册过的开关：允许写任意 key
    等于给数据库开了一个可以无限堆积垃圾行的写入口，而管理页永远只会展示
    已知的那几个。
    """
    if key not in FLAG_DEFINITIONS:
        raise ILOException(
            "FEATURE_UNKNOWN",
            f"未知的功能开关：{key}。",
            status_code=404,
            detail={"known": sorted(FLAG_DEFINITIONS)},
        )

    return FeatureFlagItem(**set_flag(db, key, data.enabled, user.id))


@router.get("/users", response_model=AdminUserListResponse)
def get_users(
    user: AdminUser,
    db: DbSession,
    limit: int = Query(50, ge=1, le=200, description="返回条数上限"),
    offset: int = Query(0, ge=0, description="跳过条数"),
    search: Optional[str] = Query(None, description="按邮箱或用户名模糊搜索"),
) -> AdminUserListResponse:
    """用户列表（按注册时间倒序）。

    只返回 id / 邮箱 / 用户名 / 角色 / 状态 —— 不含 password_hash、
    注销令牌、IP 哈希等任何敏感列。后台是权限最大的界面，
    泄露面必须最小。
    """
    # 已注销的匿名壳（deleted_at 非空）不再展示：它们只是为外键完整性保留的占位行，
    # 邮箱已被替换成 deleted-xxx@deleted.invalid，出现在列表里只会干扰管理员判断
    query = db.query(User).filter(User.deleted_at.is_(None))
    if search:
        pattern = f"%{search.strip()}%"
        query = query.filter(User.email.ilike(pattern) | User.username.ilike(pattern))

    total = query.count()
    rows = (
        query.order_by(User.created_at.desc()).offset(offset).limit(limit).all()
    )

    items = [
        AdminUserItem(
            id=str(row.id),
            email=row.email,
            username=row.username,
            role=effective_role(row, settings.admin_emails),
            is_active=row.is_active,
            created_at=row.created_at,
        )
        for row in rows
    ]
    return AdminUserListResponse(items=items, count=total)


@router.patch("/users/{user_id}/role", response_model=AdminUserItem)
def update_user_role(
    user_id: UUID, data: AdminUserRoleUpdateRequest, user: AdminUser, db: DbSession
) -> AdminUserItem:
    """调整某个用户的角色。

    两道拒绝：
    - 改自己：防止最后一个管理员把自己降权，从此再也进不了后台；
    - 白名单账号：配置强制为 admin，改库无效，直接说明而不是假装成功。
    """
    role = (data.role or "").strip().lower()
    if role not in VALID_ROLES:
        raise ILOException(
            "INVALID_ROLE",
            f"不支持的角色：{data.role}。",
            status_code=400,
            detail={"allowed": sorted(VALID_ROLES)},
        )

    if user_id == user.id:
        raise ILOException(
            "CANNOT_CHANGE_OWN_ROLE",
            "不能修改自己的角色，请让另一位管理员操作。",
            status_code=409,
        )

    target = db.get(User, user_id)
    if target is None:
        raise ILOException("USER_NOT_FOUND", "目标用户不存在。", status_code=404)

    if (target.email or "").strip().lower() in parse_emails(settings.admin_emails):
        raise ILOException("ROLE_MANAGED_BY_CONFIG", _WHITELIST_HINT, status_code=409)

    target.role = role
    db.commit()
    db.refresh(target)

    return AdminUserItem(
        id=str(target.id),
        email=target.email,
        username=target.username,
        role=effective_role(target, settings.admin_emails),
        is_active=target.is_active,
        created_at=target.created_at,
    )


@router.delete("/users/{user_id}", response_model=SimpleMessageResponse)
def delete_user(
    user_id: UUID, request: Request, user: AdminUser, db: DbSession
) -> SimpleMessageResponse:
    """删除某个账号：立即清除个人数据并匿名化 users 行（不走冷静期）。

    三道拒绝：
    - 删自己：会立刻让自己失去登录态，也避免最后一个管理员把自己锁在门外；
    - 白名单账号：由 ADMIN_EMAILS 强制为管理员，删掉它会让配置指向一个不存在的账号；
    - 不存在的 / 已删除账号：404，而不是假装成功。

    与用户自助注销不同：后台操作无需等待冷静期，直接复用同一套 `anonymize_user`
    （清空会话、收藏、学习会话、行为流水、重置令牌、同意记录、兴趣画像，
    并把邮箱 / 用户名 / 密码替换为不可登录的占位值），users 行保留以维持外键完整。
    """
    if user_id == user.id:
        raise ILOException(
            "CANNOT_DELETE_SELF",
            "不能删除自己的账号，请让另一位管理员操作。",
            status_code=409,
        )

    target = db.get(User, user_id)
    if target is None or target.deleted_at is not None:
        raise ILOException("USER_NOT_FOUND", "目标用户不存在或已被删除。", status_code=404)

    if (target.email or "").strip().lower() in parse_emails(settings.admin_emails):
        raise ILOException("USER_MANAGED_BY_CONFIG", _WHITELIST_HINT, status_code=409)

    target_label = target.username
    anonymize_user(db, target)
    db.commit()
    logger.info(f"Admin deleted user: admin={user.id} target={user_id}")

    # 行为溯源：管理员删号是高风险操作，必须留痕（目标用户的行已被清除，所以记在管理员名下）
    log_activity(
        "admin_delete_user",
        user_id=user.id,
        target_type="user",
        target_id=str(user_id),
        metadata={"target_username": target_label},
        request=request,
    )
    return SimpleMessageResponse(
        status="ok", message=f"账号「{target_label}」已删除，个人数据已清除。"
    )


@router.get("/whoami", response_model=AdminUserItem)
def whoami(user: AdminUser) -> AdminUserItem:
    """当前管理员自述：前端据此确认「后台入口该不该显示」。

    单独开一个端点而不是复用 /auth/me：`/auth/me` 匿名也能调（返回 401 由前端处理），
    而这里能走到 body 就说明「角色校验已通过」，语义更明确。
    """
    return AdminUserItem(
        id=str(user.id),
        email=user.email,
        username=user.username,
        role=ROLE_ADMIN,
        is_active=user.is_active,
        created_at=user.created_at,
    )


@router.get("/llm/usage", response_model=LlmUsageResponse)
def get_llm_usage(
    user: AdminUser,
    db: DbSession,
    days: int = Query(14, ge=1, le=90, description="统计窗口天数（含今天）"),
) -> LlmUsageResponse:
    """LLM 成本：用量、花费、用途/模型拆分与未来 7 天预测。

    【为什么和功能开关放在同一个 router】它们服务同一个决策 ——「这台机器现在
    该不该继续花钱」。开关是**止血的手**，成本面板是**判断该不该止血的眼睛**；
    分到两个页面会让管理员在两个标签页之间来回对照。

    【为什么预测放在后端】预测依赖明细行与价目表，前端拿不到原始 token；
    更重要的是口径必须唯一：如果前端自己再算一遍「日均 × 30」，两个数字会打架，
    而管理人只会相信更小的那个。
    """
    report = build_usage_report(db, days=days, budget_cny=settings.llm_monthly_budget_cny)
    return LlmUsageResponse(**report)


# ==================== 环境自检 ====================


@router.post("/diagnostics/proxy", response_model=ProxyDiagnosticResponse)
def check_proxy(user: AdminUser) -> ProxyDiagnosticResponse:
    """立刻跑一次出网代理自检，并记一条历史。

    【为什么是 POST 而不是 GET】它有副作用（写历史文件、落一条 WARNING 日志），
    而且耗时可达数秒、结果随时间变化。用 GET 会让浏览器/代理/CDN 有机会缓存或
    预取它 —— 一个「看起来只是查询」的接口被缓存，是运维面板最经典的故障来源。

    【为什么用同步 def】探测是阻塞 IO：httpx 同步请求 + 可能 fork 一个 netstat
    子进程。声明成 `async def` 会把这几秒的等待压在事件循环上，整个服务（包括
    正在进行的采集）一起卡住。同步 def 会被 FastAPI 丢进线程池，互不影响。

    【为什么这里不返回原始配置里的账号密码】服务层已经脱敏（`_mask`），
    这个响应会出现在页面上、也会进浏览器历史/日志里，不能带凭证。
    """
    record = run_proxy_diagnostic(triggered_by=str(user.id))
    return ProxyDiagnosticResponse(**record)


@router.get("/diagnostics/proxy/history", response_model=ProxyHistoryListResponse)
def get_proxy_history(
    user: AdminUser,
    limit: int = Query(10, ge=1, le=50, description="返回条数上限（最新在前）"),
) -> ProxyHistoryListResponse:
    """最近几次自检记录。

    【为什么要单独开这个读接口】`logs/proxy-diagnostics.jsonl` 是关键证据：
    「今天早上采集为什么没抓到 README」可以和自检记录对时间轴。让管理员去容器里
    `docker exec cat` 一个文件，等于把这个能力藏起来了。

    【为什么单行解析失败要跳过而不是整体报错】文件是可写可编辑的，一行脏数据
    不该让整个面板变成红色错误页 —— 那会让人误以为「自检系统本身坏了」。
    """
    items = []
    for record in read_history(limit=limit):
        try:
            items.append(ProxyHistoryItem(**record))
        except ValidationError:
            continue
    return ProxyHistoryListResponse(
        items=items, count=len(items), file=str(HISTORY_FILE)
    )


# ==================== 内容运营（卡片下架 / 置顶 / 改摘要） ====================


def _to_admin_card(payload: Dict[str, Any]) -> AdminCardItem:
    """Qdrant payload -> 后台卡片行（缺字段给安全默认值）"""
    return AdminCardItem(
        item_id=str(payload.get("id") or ""),
        title=str(payload.get("title") or payload.get("id") or ""),
        summary=payload.get("summary"),
        one_liner=payload.get("one_liner"),
        type=str(payload.get("type") or "repo"),
        source=payload.get("source"),
        source_platform=payload.get("source_platform"),
        category=payload.get("category"),
        hidden=bool(payload.get("hidden")),
        pinned=bool(payload.get("pinned")),
        published_at=payload.get("published_at") or payload.get("created_at"),
        collected_at=payload.get("collected_at"),
        pinned_at=payload.get("pinned_at"),
    )


@router.get("/cards", response_model=AdminCardListResponse)
def list_cards(
    user: AdminUser,
    search: str = Query("", max_length=100, description="按标题 / 摘要 / id 模糊搜索"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> AdminCardListResponse:
    """后台卡片列表（含已下架），按「置顶 -> 时间」倒序。

    列表包含已下架卡片：否则管理员下架一张后就在界面里再也找不到它，恢复上架
    无从谈起。真正的隐藏边界在对外读接口（tech_knowledge 的 `hidden` 过滤）。
    """
    try:
        from src.modules.discovery.tech_knowledge import get_knowledge_base

        kb = get_knowledge_base()
        data = kb.admin_list_cards(search=search, limit=limit, offset=offset)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[WARN] 后台读取卡片列表失败: {e}")
        raise ILOException(
            "CARD_STORE_UNAVAILABLE", "知识库暂不可用，请稍后重试。", status_code=503
        )

    items = [_to_admin_card(p) for p in data["items"]]
    return AdminCardListResponse(items=items, count=len(items), total=data["total"])


@router.patch("/cards/{item_id}", response_model=AdminCardItem)
def update_card(
    item_id: str,
    data: AdminCardUpdateRequest,
    request: Request,
    user: AdminUser,
    db: DbSession,
) -> AdminCardItem:
    """修改卡片的运营状态：下架 / 恢复、置顶 / 取消、手动改写摘要或标题。

    同时写两处：Qdrant 的 payload（对外读路径直接读它）与 collection_records 的
    `card_payload` 快照（溯源与收藏快照的真相源）。只写前者会让「采集当时快照」
    与展示内容悄悄分叉。

    下架是软隐藏而非删除：卡片仍可按 id 打开（例如从收藏进入），只是不再出现在
    发现页 / 搜索 / 推荐 / 相似推荐 / 来源计数里。
    """
    updates: Dict[str, Any] = {}
    if data.hidden is not None:
        updates["hidden"] = bool(data.hidden)
    if data.pinned is not None:
        updates["pinned"] = bool(data.pinned)
        updates["pinned_at"] = (
            datetime.now(timezone.utc).isoformat() if data.pinned else None
        )
    if data.summary is not None:
        updates["summary"] = data.summary.strip()
    if data.title is not None:
        updates["title"] = data.title.strip()

    if not updates:
        raise ILOException(
            "NO_CHANGES", "没有需要修改的字段。", status_code=422
        )

    try:
        from src.modules.discovery.tech_knowledge import get_knowledge_base

        merged = get_knowledge_base().update_card_fields(item_id, updates)
    except Exception as e:  # noqa: BLE001 - Qdrant 写失败要明确告知管理员
        logger.warning(f"[WARN] 后台更新卡片失败: {item_id} - {e}")
        raise ILOException(
            "CARD_UPDATE_FAILED", "更新卡片失败，请稍后重试。", status_code=503
        )

    if merged is None:
        raise ILOException("CARD_NOT_FOUND", "卡片不存在。", status_code=404)

    # 同步采集记录里的卡片快照（不存在记录时跳过：历史数据可能只有 Qdrant 卡片）
    try:
        record = db.execute(
            select(CollectionRecord).where(CollectionRecord.item_id == item_id)
        ).scalar_one_or_none()
        if record is not None:
            record.card_payload = {**(record.card_payload or {}), **updates}
            db.commit()
    except Exception as e:  # noqa: BLE001 - 快照同步失败不该回滚 Qdrant 的修改，但要留痕
        logger.warning(f"[WARN] 同步采集记录快照失败: {item_id} - {e}")
        db.rollback()

    log_activity(
        "admin_update_card",
        user_id=user.id,
        target_type="card",
        target_id=item_id,
        metadata={"fields": sorted(updates)},
        request=request,
    )
    return _to_admin_card(merged)
