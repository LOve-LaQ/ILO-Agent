# Email Verification - 注册确认邮件
"""注册后发出的验证邮件：点开确认链接之前账号不能登录。

**为什么强制验证**：邮箱是账号的唯一找回通道（忘记密码 / 重置链接都只发邮箱）。
不验证就放行，等于允许用一个可能填错、或不归自己所有的邮箱占用账号；强制验证后，
「这个邮箱确实收得到信」才成为可登录的前提，注册、找回、注销三条链路都以它为基础。

**为什么用 JWT 而不是建一张一次性令牌表**：确认邮箱是**幂等**状态（点一次和点
十次结果一样），不像重置密码那样「用过必须作废、必须防重放」。所以不需要落库的
`used_at`，用一枚 `typ=email_verify` 的载荷 JWT 就够了（见 `core/security.create_token`）。
好处是：不加新表、不加迁移、也不用进保留期清理。代价是无法主动作废 —— 过期或
丢失后靠 `POST /auth/email/resend` 重新签发一枚覆盖即可。
"""

from typing import Optional

import jwt

from src.core.config import settings
from src.core.security import create_token, decode_token
from src.models.user import User
from src.services.email_service import send_email

# 与 access / refresh 并列的 token 类型。靠 `typ` 保证：确认链接不能被当成
# 登录凭证使用，反过来登录 token 也过不了确认校验。
EMAIL_VERIFY_TYPE = "email_verify"


def issue_token(user: User) -> str:
    """签发确认令牌（放进邮件链接）"""
    token, _ = create_token(str(user.id), EMAIL_VERIFY_TYPE)
    return token


def resolve_token(token: Optional[str]) -> Optional[str]:
    """核验确认令牌，有效则返回 user_id，否则返回 None。

    不区分「签名不对」「类型不对」「已过期」—— 对调用方而言都是「链接不可用」，
    合并成一个 None 可以避免把失败原因泄露成可枚举的信号。
    """
    if not token:
        return None
    try:
        payload = decode_token(token, EMAIL_VERIFY_TYPE)
    except jwt.PyJWTError:
        return None
    subject = payload.get("sub")
    return subject if isinstance(subject, str) and subject else None


def _body_text(username: str, link: str) -> str:
    return (
        f"你好 {username}：\n\n"
        "感谢注册 ILO-Agent。请点击下面的链接，确认这个邮箱能收到我们的邮件：\n\n"
        f"{link}\n\n"
        f"链接 {settings.email_verification_expire_hours} 小时内有效。\n"
        "确认邮箱后即可登录 ILO-Agent 使用完整功能。\n\n"
        "如果这不是你本人的操作，忽略本邮件即可，账号不会受到任何影响。\n"
    )


def send_verification_email(user: User) -> None:
    """发出确认邮件。

    best-effort：`send_email` 内部会吞掉发信异常（见 services/email_service），
    所以这里不必再兜一层 —— 注册不能因为发信失败而失败。
    """
    link = (
        f"{settings.frontend_base_url.rstrip('/')}/verify-email"
        f"?token={issue_token(user)}"
    )
    send_email(
        user.email,
        "确认你的 ILO 邮箱",
        _body_text(user.username, link),
        purpose="email_confirm",
    )


__all__ = [
    "EMAIL_VERIFY_TYPE",
    "issue_token",
    "resolve_token",
    "send_verification_email",
]
