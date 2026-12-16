# Tests - 邮箱验证（强制验证 / 幂等 / typ 隔离 / 匿名重发）
"""邮箱验证验收：注册后必须点开确认邮件里的链接才能登录。

需要 DATABASE_URL（本机 PostgreSQL + backend/.env），缺则整体跳过。

开发/测试环境 EMAIL_PROVIDER=console（conftest 强制）：邮件只落 email_outbox、
不真正投递，因此测试可以直接从库里取出确认链接里的令牌，无需真实邮箱。
"""

import re
import uuid

import pytest
from sqlalchemy import delete, select

from src.core.config import settings
from src.core.db import get_session_factory, is_database_configured
from src.models.engagement import UserActivity
from src.models.notification import EmailOutbox
from src.models.user import User
from tests._auth_helpers import mark_email_verified

pytestmark = pytest.mark.skipif(
    not is_database_configured(),
    reason="需要 DATABASE_URL（本机 PostgreSQL + backend/.env）",
)

EMAIL_PREFIX = "verify_"
PASSWORD = "Str0ng-Passw0rd"

# 确认链接里的令牌是 JWT（base64url 段用 . 连接），字符集比 token_urlsafe 多一个点
TOKEN_RE = re.compile(r"token=([A-Za-z0-9_.\-]+)")


def _payload() -> dict:
    token = uuid.uuid4().hex[:10]
    return {
        "email": f"{EMAIL_PREFIX}{token}@example.com",
        "username": f"verify_{token}",
        "password": PASSWORD,
    }


def _register(client, payload: dict | None = None) -> dict:
    payload = payload or _payload()
    resp = client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _confirm_emails(email: str) -> list[EmailOutbox]:
    with get_session_factory()() as session:
        return list(
            session.execute(
                select(EmailOutbox)
                .where(
                    EmailOutbox.to_email == email,
                    EmailOutbox.purpose == "email_confirm",
                )
                .order_by(EmailOutbox.created_at.asc())
            )
            .scalars()
            .all()
        )


def _latest_confirm_token(email: str) -> str:
    rows = _confirm_emails(email)
    assert rows, "注册后必须落一封确认邮件到 email_outbox"
    match = TOKEN_RE.search(rows[-1].body_text)
    assert match, f"邮件正文里应当包含确认链接：{rows[-1].body_text!r}"
    return match.group(1)


def _purge() -> None:
    with get_session_factory()() as session:
        user_ids = (
            session.execute(select(User.id).where(User.email.like(f"{EMAIL_PREFIX}%")))
            .scalars()
            .all()
        )
        # email_outbox 没有指向用户的外键，按收件地址清理
        session.execute(
            delete(EmailOutbox).where(EmailOutbox.to_email.like(f"{EMAIL_PREFIX}%"))
        )
        if user_ids:
            session.execute(
                delete(UserActivity).where(UserActivity.user_id.in_(user_ids))
            )
            session.execute(delete(User).where(User.id.in_(user_ids)))
        session.commit()


@pytest.fixture(scope="module", autouse=True)
def _cleanup_test_users():
    _purge()
    yield
    _purge()


@pytest.fixture(autouse=True)
def _isolated_cookie_jar(anonymous_client):
    anonymous_client.cookies.clear()
    yield
    anonymous_client.cookies.clear()


# ==================== 发信 / 注册不登录 ====================


def test_register_queues_confirmation_email(anonymous_client):
    """注册即发确认邮件，返回提示而不是登录凭证。"""
    payload = _payload()
    registered = _register(anonymous_client, payload)

    assert registered["status"] == "ok"
    assert registered["email"] == payload["email"]
    assert "注册成功" in registered["message"]
    assert "access_token" not in registered

    rows = _confirm_emails(payload["email"])
    assert len(rows) == 1, "注册应当恰好发出一封确认邮件"
    assert rows[0].status == "sent"
    assert "/verify-email?token=" in rows[0].body_text
    assert "确认邮箱后即可登录" in rows[0].body_text


def test_register_does_not_start_session(anonymous_client):
    """注册不再自动登录：既没有 access token，也不种 refresh Cookie。"""
    payload = _payload()
    resp = anonymous_client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 201, resp.text
    assert settings.refresh_cookie_name not in resp.headers.get("set-cookie", "")
    assert anonymous_client.get("/api/v1/auth/me").status_code == 401


def test_login_blocked_until_email_verified(anonymous_client):
    """未验证账号登录返回 403 EMAIL_NOT_VERIFIED；确认后才能登录。"""
    payload = _payload()
    _register(anonymous_client, payload)

    blocked = anonymous_client.post(
        "/api/v1/auth/login",
        json={"identifier": payload["email"], "password": PASSWORD},
    )
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["code"] == "EMAIL_NOT_VERIFIED"

    # 密码错误仍是 401：未验证状态不泄露账号是否存在（先验密码再验状态）
    wrong = anonymous_client.post(
        "/api/v1/auth/login",
        json={"identifier": payload["email"], "password": "Wr0ng-Passw0rd"},
    )
    assert wrong.status_code == 401
    assert wrong.json()["code"] == "INVALID_CREDENTIALS"

    confirm = anonymous_client.post(
        "/api/v1/auth/email/confirm",
        json={"token": _latest_confirm_token(payload["email"])},
    )
    assert confirm.status_code == 200, confirm.text

    ok = anonymous_client.post(
        "/api/v1/auth/login",
        json={"identifier": payload["email"], "password": PASSWORD},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["user"]["email_verified"] is True


# ==================== 确认 ====================


def test_confirm_is_idempotent(anonymous_client):
    """用户常连点两三次，重复确认必须返回同样的成功话术，不能报错。"""
    payload = _payload()
    _register(anonymous_client, payload)
    token = _latest_confirm_token(payload["email"])

    first = anonymous_client.post("/api/v1/auth/email/confirm", json={"token": token})
    second = anonymous_client.post("/api/v1/auth/email/confirm", json={"token": token})

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == second.json()
    assert "登录" in first.json()["message"]


def test_confirm_rejects_forged_token(anonymous_client):
    resp = anonymous_client.post(
        "/api/v1/auth/email/confirm", json={"token": "not-a-real-token"}
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "EMAIL_CONFIRM_INVALID"


def test_confirm_rejects_access_token(anonymous_client):
    """安全关键：登录用的 access token 绝不能拿来当确认凭据（靠 `typ` 隔离）。"""
    # 先造一个已验证的账号拿真实 access token
    verified_payload = _payload()
    _register(anonymous_client, verified_payload)
    mark_email_verified(verified_payload["email"])
    verified = anonymous_client.post(
        "/api/v1/auth/login",
        json={"identifier": verified_payload["email"], "password": PASSWORD},
    )
    assert verified.status_code == 200, verified.text
    access = verified.json()["access_token"]

    target = _payload()
    _register(anonymous_client, target)

    resp = anonymous_client.post("/api/v1/auth/email/confirm", json={"token": access})
    assert resp.status_code == 400
    assert resp.json()["code"] == "EMAIL_CONFIRM_INVALID"

    # 且不能因为这次尝试就把目标账号标记成已验证
    still_blocked = anonymous_client.post(
        "/api/v1/auth/login", json={"identifier": target["email"], "password": PASSWORD}
    )
    assert still_blocked.status_code == 403
    assert still_blocked.json()["code"] == "EMAIL_NOT_VERIFIED"


def test_expired_confirm_token_is_rejected(monkeypatch, anonymous_client):
    """令牌过期即拒绝（把有效期压到 0 小时来构造过期）。

    注意补丁必须在**注册之前**打：确认令牌是注册那一刻按当时的有效期签发的，
    注册后再改配置不会追溯影响已发出的那封信。
    """
    monkeypatch.setattr(settings, "email_verification_expire_hours", 0)
    payload = _payload()
    _register(anonymous_client, payload)
    token = _latest_confirm_token(payload["email"])

    resp = anonymous_client.post("/api/v1/auth/email/confirm", json={"token": token})
    assert resp.status_code == 400
    assert resp.json()["code"] == "EMAIL_CONFIRM_INVALID"


# ==================== 重发（匿名可达） ====================


def test_resend_sends_another_email_then_stops_once_verified(anonymous_client):
    """重发是「验证邮件丢了」的补救入口；确认之后不再重发。"""
    payload = _payload()
    _register(anonymous_client, payload)
    email = payload["email"]

    resend = anonymous_client.post("/api/v1/auth/email/resend", json={"email": email})
    assert resend.status_code == 200, resend.text
    assert len(_confirm_emails(email)) == 2, "重发应当真的再发一封"

    token = _latest_confirm_token(email)
    assert (
        anonymous_client.post(
            "/api/v1/auth/email/confirm", json={"token": token}
        ).status_code
        == 200
    )

    after = anonymous_client.post("/api/v1/auth/email/resend", json={"email": email})
    assert after.status_code == 200, after.text
    assert len(_confirm_emails(email)) == 2, "已验证后不应再发信"


def test_resend_unknown_email_returns_same_message(anonymous_client):
    """不存在的邮箱也返回同一话术（防枚举），且不会发信。"""
    ghost = f"{EMAIL_PREFIX}ghost@example.com"
    resp = anonymous_client.post("/api/v1/auth/email/resend", json={"email": ghost})
    assert resp.status_code == 200, resp.text
    assert "如果该邮箱已注册" in resp.json()["message"]
    assert _confirm_emails(ghost) == []


def test_resend_requires_valid_email_shape(anonymous_client):
    resp = anonymous_client.post(
        "/api/v1/auth/email/resend", json={"email": "not-an-email"}
    )
    assert resp.status_code == 422
