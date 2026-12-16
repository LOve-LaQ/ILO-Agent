# Tests - 收藏分类 / 备注 / 待看已读（真实 PostgreSQL）
"""收藏整理能力验收：分类 CRUD、收藏归属与备注状态、过滤、越权与边界。

需要 DATABASE_URL（真实 PostgreSQL），缺则整体跳过。
"""

import uuid

import pytest
from sqlalchemy import delete, select

from src.core.db import get_session_factory, is_database_configured
from src.models.engagement import BookmarkFolder, UserActivity, UserBookmark
from src.models.user import User
from tests._auth_helpers import register_and_login

pytestmark = pytest.mark.skipif(
    not is_database_configured(),
    reason="需要 DATABASE_URL（本机 PostgreSQL + backend/.env）",
)

EMAIL_PREFIX = "bmk_"
PASSWORD = "Str0ng-Passw0rd"


def _payload() -> dict:
    token = uuid.uuid4().hex[:10]
    return {
        "email": f"{EMAIL_PREFIX}{token}@example.com",
        "username": f"bmk_{token}",
        "password": PASSWORD,
    }


def _hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _register(client) -> dict:
    return register_and_login(client, _payload())


def _purge() -> None:
    with get_session_factory()() as session:
        user_ids = (
            session.execute(select(User.id).where(User.email.like(f"{EMAIL_PREFIX}%")))
            .scalars()
            .all()
        )
        if user_ids:
            session.execute(delete(UserBookmark).where(UserBookmark.user_id.in_(user_ids)))
            session.execute(
                delete(BookmarkFolder).where(BookmarkFolder.user_id.in_(user_ids))
            )
            session.execute(delete(UserActivity).where(UserActivity.user_id.in_(user_ids)))
            session.execute(delete(User).where(User.id.in_(user_ids)))
        session.commit()


@pytest.fixture(scope="module", autouse=True)
def _cleanup():
    _purge()
    yield
    _purge()


@pytest.fixture(scope="module")
def accounts(raw_client):
    return _register(raw_client), _register(raw_client)


def test_folder_crud_and_validation(anonymous_client, accounts):
    me, other = accounts
    headers = _hdr(me["access_token"])
    other_headers = _hdr(other["access_token"])

    created = anonymous_client.post(
        "/api/v1/me/bookmark-folders", json={"name": "稍后精读"}, headers=headers
    )
    assert created.status_code == 201, created.text
    folder = created.json()
    assert folder["name"] == "稍后精读"
    assert folder["count"] == 0
    folder_id = folder["id"]

    # 同名（大小写不敏感）拒绝
    dup = anonymous_client.post(
        "/api/v1/me/bookmark-folders", json={"name": " 稍后精读 "}, headers=headers
    )
    assert dup.status_code == 409, dup.text
    assert dup.json()["code"] == "FOLDER_NAME_DUPLICATE"

    # 纯空白名称被服务层拒绝（schema 只拦长度）
    blank = anonymous_client.post(
        "/api/v1/me/bookmark-folders", json={"name": "   "}, headers=headers
    )
    assert blank.status_code == 400, blank.text
    assert blank.json()["code"] == "FOLDER_NAME_INVALID"

    # 其他用户可建同名分类，但看不到我的
    other_created = anonymous_client.post(
        "/api/v1/me/bookmark-folders", json={"name": "稍后精读"}, headers=other_headers
    )
    assert other_created.status_code == 201, other_created.text
    other_list = anonymous_client.get(
        "/api/v1/me/bookmark-folders", headers=other_headers
    ).json()
    assert other_list["count"] == 1
    assert other_list["items"][0]["id"] == other_created.json()["id"]

    # 重命名
    renamed = anonymous_client.patch(
        f"/api/v1/me/bookmark-folders/{folder_id}",
        json={"name": "必读"},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "必读"

    # 重命名成另一个已有分类的同名 → 409
    second = anonymous_client.post(
        "/api/v1/me/bookmark-folders", json={"name": "回头看"}, headers=headers
    )
    assert second.status_code == 201, second.text
    conflict = anonymous_client.patch(
        f"/api/v1/me/bookmark-folders/{second.json()['id']}",
        json={"name": "必读"},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "FOLDER_NAME_DUPLICATE"

    # 越权：重命名 / 删除我的分类都返回 404
    for method in ("patch", "delete"):
        kwargs = {"json": {"name": "被篡改"}} if method == "patch" else {}
        resp = getattr(anonymous_client, method)(
            f"/api/v1/me/bookmark-folders/{folder_id}",
            headers=other_headers,
            **kwargs,
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "FOLDER_NOT_FOUND"

    # 删除空分类
    removed = anonymous_client.delete(
        f"/api/v1/me/bookmark-folders/{second.json()['id']}", headers=headers
    )
    assert removed.status_code == 200, removed.text


def test_bookmark_update_and_filters(anonymous_client, accounts):
    me, other = accounts
    headers = _hdr(me["access_token"])
    other_headers = _hdr(other["access_token"])

    folder_id = anonymous_client.post(
        "/api/v1/me/bookmark-folders", json={"name": "bmk-精读"}, headers=headers
    ).json()["id"]

    assert (
        anonymous_client.post(
            "/api/v1/me/bookmarks/bmk-card-a", headers=headers
        ).status_code
        == 200
    )
    assert (
        anonymous_client.post(
            "/api/v1/me/bookmarks/bmk-card-b", headers=headers
        ).status_code
        == 200
    )

    updated = anonymous_client.patch(
        "/api/v1/me/bookmarks/bmk-card-a",
        json={"folder_id": folder_id, "note": " 重点看 benchmark ", "status": "read"},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["folder_id"] == folder_id
    assert body["folder_name"] == "bmk-精读"
    assert body["note"] == "重点看 benchmark"
    assert body["status"] == "read"

    listed = anonymous_client.get("/api/v1/me/bookmarks", headers=headers).json()
    by_id = {item["item_id"]: item for item in listed["items"]}
    assert by_id["bmk-card-a"]["folder_name"] == "bmk-精读"
    assert by_id["bmk-card-a"]["status"] == "read"
    assert by_id["bmk-card-b"]["folder_id"] is None
    assert by_id["bmk-card-b"]["status"] == "unread"

    folders = anonymous_client.get(
        "/api/v1/me/bookmark-folders", headers=headers
    ).json()
    row = next(f for f in folders["items"] if f["id"] == folder_id)
    assert row["count"] == 1
    assert folders["uncategorized_count"] == 1

    # 分类过滤
    only_folder = anonymous_client.get(
        f"/api/v1/me/bookmarks?folder_id={folder_id}", headers=headers
    ).json()
    assert [item["item_id"] for item in only_folder["items"]] == ["bmk-card-a"]

    uncategorized = anonymous_client.get(
        "/api/v1/me/bookmarks?folder_id=uncategorized", headers=headers
    ).json()
    assert [item["item_id"] for item in uncategorized["items"]] == ["bmk-card-b"]

    # 状态过滤
    read = anonymous_client.get(
        "/api/v1/me/bookmarks?status=read", headers=headers
    ).json()
    assert [item["item_id"] for item in read["items"]] == ["bmk-card-a"]

    # 显式置空：移回未分类 + 清空备注
    cleared = anonymous_client.patch(
        "/api/v1/me/bookmarks/bmk-card-a",
        json={"folder_id": None, "note": ""},
        headers=headers,
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["folder_id"] is None
    assert cleared.json()["folder_name"] is None
    assert cleared.json()["note"] is None
    assert cleared.json()["status"] == "read", "未传的 status 不应被改动"

    # 非法状态 → 422（schema Literal 拦截）
    bad_status = anonymous_client.patch(
        "/api/v1/me/bookmarks/bmk-card-a",
        json={"status": "weird"},
        headers=headers,
    )
    assert bad_status.status_code == 422

    # 不存在的收藏 → 404
    missing = anonymous_client.patch(
        "/api/v1/me/bookmarks/bmk-not-exist",
        json={"note": "x"},
        headers=headers,
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "BOOKMARK_NOT_FOUND"

    # 引用他人的分类 → 404，不能把收藏挂到别人分类下
    other_folder = anonymous_client.post(
        "/api/v1/me/bookmark-folders", json={"name": "bmk-别人的"}, headers=other_headers
    ).json()["id"]
    cross = anonymous_client.patch(
        "/api/v1/me/bookmarks/bmk-card-a",
        json={"folder_id": other_folder},
        headers=headers,
    )
    assert cross.status_code == 404
    assert cross.json()["code"] == "FOLDER_NOT_FOUND"


def test_deleting_folder_keeps_bookmarks_uncategorized(anonymous_client, accounts):
    me, _ = accounts
    headers = _hdr(me["access_token"])

    folder_id = anonymous_client.post(
        "/api/v1/me/bookmark-folders", json={"name": "bmk-待删"}, headers=headers
    ).json()["id"]
    anonymous_client.post("/api/v1/me/bookmarks/bmk-keep-a", headers=headers)
    anonymous_client.patch(
        "/api/v1/me/bookmarks/bmk-keep-a",
        json={"folder_id": folder_id, "note": "留着"},
        headers=headers,
    )

    removed = anonymous_client.delete(
        f"/api/v1/me/bookmark-folders/{folder_id}", headers=headers
    )
    assert removed.status_code == 200, removed.text
    assert "1 条收藏已移回未分类" in removed.json()["message"]

    listed = anonymous_client.get("/api/v1/me/bookmarks", headers=headers).json()
    by_id = {item["item_id"]: item for item in listed["items"]}
    assert "bmk-keep-a" in by_id, "删除分类不能顺带删收藏"
    assert by_id["bmk-keep-a"]["folder_id"] is None
    assert by_id["bmk-keep-a"]["note"] == "留着"

    # 已删除的分类再删 → 404
    again = anonymous_client.delete(
        f"/api/v1/me/bookmark-folders/{folder_id}", headers=headers
    )
    assert again.status_code == 404
