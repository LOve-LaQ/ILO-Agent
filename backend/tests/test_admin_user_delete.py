# Tests - 管理员删除账号
"""后台删号验收：权限边界、自我保护、数据清除、列表隐藏、白名单保护。

需要 DATABASE_URL（真实 PostgreSQL），缺则整体跳过。
删号复用 `services/retention_cleanup.py` 的 `anonymize_user`：个人数据清除，
users 行匿名化保留（邮箱 / 用户名变为 deleted-*，密码变为不可登录占位值）。
"""

import uuid

import pytest
from sqlalchemy import delete, select

from src.core.config import settings
from src.core.db import get_session_factory, is_database_configured
from src.models.engagement import UserActivity, UserBookmark
from src.models.learning import LearningSession
from src.models.user import User
from tests._auth_helpers import register_and_login

pytestmark = pytest.mark.skipif(
    not is_database_configured(),
    reason="需要 DATABASE_URL（本机 PostgreSQL + backend/.env）",
)

EMAIL_PREFIX = "admdel_"
PASSWORD = "Str0ng-Passw0rd"

# 匿名化后邮箱会变成 deleted-*，清理只能靠记 id
_CREATED_IDS: set = set()


def _unique() -> str:
    return uuid.uuid4().hex[:10]


def _payload() -> dict:
    token = _unique()
    return {
        "email": f"{EMAIL_PREFIX}{token}@example.com",
        "username": f"admdel_{token}",
        "password": PASSWORD,
    }


def _hdr(access_token: str) -> dict:
    return {"Authorization": f"Bearer {access_token}"}


def _register(client) -> dict:
    body = register_and_login(client, _payload())
    _CREATED_IDS.add(body["user"]["id"])
    return body


def _promote(user_id: str, role: str = "admin") -> None:
    with get_session_factory()() as session:
        user = session.get(User, uuid.UUID(user_id))
        assert user is not None
        user.role = role
        session.commit()


def _purge() -> None:
    with get_session_factory()() as session:
        ids = {uuid.UUID(i) for i in _CREATED_IDS}
        # 自愈：上一轮中断留下的、带固定前缀且尚未匿名化的账号
        ids |= set(
            session.execute(
                select(User.id).where(User.email.like(f"{EMAIL_PREFIX}%"))
            )
            .scalars()
            .all()
        )
        # 匿名化后的空壳行只能用 id 定位，_CREATED_IDS 已覆盖本模块创建过的账号
        if ids:
            session.execute(
                delete(UserActivity).where(UserActivity.user_id.in_(ids))
            )
            session.execute(delete(UserBookmark).where(UserBookmark.user_id.in_(ids)))
            session.execute(
                delete(LearningSession).where(LearningSession.user_id.in_(ids))
            )
            session.execute(delete(User).where(User.id.in_(ids)))
        session.commit()


@pytest.fixture(scope="module", autouse=True)
def _cleanup():
    _purge()
    yield
    _purge()


@pytest.fixture(autouse=True)
def _isolated_cookie_jar(anonymous_client):
    anonymous_client.cookies.clear()
    yield
    anonymous_client.cookies.clear()


# ==================== 权限边界 ====================


def test_requires_login(anonymous_client):
    target_id = str(uuid.uuid4())
    resp = anonymous_client.delete(f"/api/v1/admin/users/{target_id}")
    assert resp.status_code == 401


def test_normal_user_is_forbidden(anonymous_client):
    target = _register(anonymous_client)
    other = _register(anonymous_client)
    resp = anonymous_client.delete(
        f"/api/v1/admin/users/{target['user']['id']}",
        headers=_hdr(other["access_token"]),
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == "ADMIN_REQUIRED"

    with get_session_factory()() as session:
        row = session.get(User, uuid.UUID(target["user"]["id"]))
        assert row is not None and row.deleted_at is None, "普通用户绝不能删掉别人"


# ==================== 删除主链路 ====================


def test_admin_deletes_user_and_purges_data(anonymous_client):
    admin = _register(anonymous_client)
    _promote(admin["user"]["id"])
    target = _register(anonymous_client)
    target_id = target["user"]["id"]
    target_email = target["user"]["email"]

    # 造一点个人数据，验证会被一起清掉
    bookmark = anonymous_client.post(
        "/api/v1/me/bookmarks/admdel-card", headers=_hdr(target["access_token"])
    )
    assert bookmark.status_code == 200, bookmark.text
    created = anonymous_client.post(
        "/api/v1/learning/session",
        json={"news_item_id": "admdel-news", "title": "删除测试主题"},
        headers=_hdr(target["access_token"]),
    )
    assert created.status_code == 200, created.text

    resp = anonymous_client.delete(
        f"/api/v1/admin/users/{target_id}", headers=_hdr(admin["access_token"])
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert "已删除" in body["message"]

    with get_session_factory()() as session:
        row = session.get(User, uuid.UUID(target_id))
        assert row is not None, "users 行保留（外键完整性），只做匿名化"
        assert row.deleted_at is not None
        assert row.is_active is False
        assert row.email.endswith("@deleted.invalid")
        assert row.username.startswith("deleted_")
        assert (
            session.execute(
                select(UserBookmark).where(UserBookmark.user_id == uuid.UUID(target_id))
            )
            .scalars()
            .first()
            is None
        )
        assert (
            session.execute(
                select(LearningSession).where(
                    LearningSession.user_id == uuid.UUID(target_id)
                )
            )
            .scalars()
            .first()
            is None
        )
        assert (
            session.execute(
                select(UserActivity).where(UserActivity.user_id == uuid.UUID(target_id))
            )
            .scalars()
            .first()
            is None
        )

    # 旧邮箱无法再登录
    login = anonymous_client.post(
        "/api/v1/auth/login",
        json={"identifier": target_email, "password": PASSWORD},
    )
    assert login.status_code == 401, login.text

    # 列表里不再出现（搜索旧邮箱命中 0 条）
    listed = anonymous_client.get(
        f"/api/v1/admin/users?search={target_email}",
        headers=_hdr(admin["access_token"]),
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["count"] == 0

    # 再删一次：已被删除的账号返回 404，而不是假装成功
    again = anonymous_client.delete(
        f"/api/v1/admin/users/{target_id}", headers=_hdr(admin["access_token"])
    )
    assert again.status_code == 404
    assert again.json()["code"] == "USER_NOT_FOUND"


def test_admin_cannot_delete_self(anonymous_client):
    admin = _register(anonymous_client)
    _promote(admin["user"]["id"])
    resp = anonymous_client.delete(
        f"/api/v1/admin/users/{admin['user']['id']}",
        headers=_hdr(admin["access_token"]),
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "CANNOT_DELETE_SELF"

    with get_session_factory()() as session:
        row = session.get(User, uuid.UUID(admin["user"]["id"]))
        assert row is not None and row.deleted_at is None and row.is_active is True


def test_whitelisted_admin_cannot_be_deleted(anonymous_client, monkeypatch):
    admin = _register(anonymous_client)
    _promote(admin["user"]["id"])
    target = _register(anonymous_client)
    target_email = target["user"]["email"]

    monkeypatch.setattr(
        settings, "admin_emails", f"{target_email},someone@example.com"
    )

    resp = anonymous_client.delete(
        f"/api/v1/admin/users/{target['user']['id']}",
        headers=_hdr(admin["access_token"]),
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "USER_MANAGED_BY_CONFIG"

    with get_session_factory()() as session:
        row = session.get(User, uuid.UUID(target["user"]["id"]))
        assert row is not None and row.deleted_at is None


def test_delete_missing_user_returns_404(anonymous_client):
    admin = _register(anonymous_client)
    _promote(admin["user"]["id"])
    resp = anonymous_client.delete(
        f"/api/v1/admin/users/{uuid.uuid4()}", headers=_hdr(admin["access_token"])
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == "USER_NOT_FOUND"
