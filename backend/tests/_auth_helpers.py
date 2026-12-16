# Tests - 认证辅助
"""测试用的注册 → 验证 → 登录捷径。

注册接口现在不再自动登录（必须先确认邮箱）。大多数业务测试关心的是「登录之后」
的链路，不需要重复走邮件令牌；这里提供：

- `mark_email_verified(email)`：直接置 `email_verified_at`（不经过邮件）；
- `register_and_login(client, payload)`：注册 + 置已验证 + 登录，返回与旧注册响应
  结构一致的 `TokenResponse`，方便老用例平滑迁移。

邮箱确认本身的正确性由 `tests/test_email_verification.py` 走真实令牌覆盖。
"""

from datetime import datetime, timezone

from sqlalchemy import select

from src.core.db import get_session_factory
from src.models.user import User


def mark_email_verified(email: str) -> None:
    with get_session_factory()() as session:
        user = (
            session.execute(select(User).where(User.email == email.strip().lower()))
            .scalars()
            .first()
        )
        assert user is not None, f"用户不存在: {email}"
        if user.email_verified_at is None:
            user.email_verified_at = datetime.now(timezone.utc)
            session.commit()


def register_and_login(client, payload: dict) -> dict:
    """注册 -> 置已验证 -> 登录，返回 TokenResponse（含 access_token / user）。"""
    resp = client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 201, resp.text
    mark_email_verified(payload["email"])
    login = client.post(
        "/api/v1/auth/login",
        json={"identifier": payload["email"], "password": payload["password"]},
    )
    assert login.status_code == 200, login.text
    return login.json()
