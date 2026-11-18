# Captcha - 人机校验（VAPTCHA V4）
"""阶段 5：注册 / 找回密码 / 重置密码的入口闸门。

**为什么服务端必须二次校验**：前端拿到 token 只代表「这个浏览器验证通过了」。
攻击者完全可以跳过前端直接 `POST /auth/register`，前端校验一次都不会执行。
token 是「证据」，验证证据真伪只能在服务端做 —— 这是这一层唯一有意义的位置。
所以这里不做「前端传了 token 就放行」的宽容处理。

**V4 的调用契约（实测确认）**：POST JSON 到 `VAPTCHA_VERIFY_URL`
（`https://v41.vaptcha.com/api/verify`），请求体为 `{vid, vkey, token, knock, dfu, ip}`
—— 密钥字段名是 **`vkey`**（不是 V3 的 `secretkey`，也不是 form 表单）。
`knock`/`dfu` 来自前端 `validate()`，且被 token 签名覆盖，必须原样透传，
否则上游无法完成验签。判定只看 `data.result===true` 且 `data.code===0`；
`code` 语义：0 通过 / 1 鉴权不通过 / 2 token 过期 / 3 其它失败。
端点地址做成配置项，换版本或换厂商只改 .env。

**校验失败一律 fail-closed**：网络超时、上游异常、响应无法解析，全部按「未通过」
处理。取舍很明确 —— 宁可让用户重试一次，也不能让一个绕过前端的脚本凭「校验服务不可用」
直接注册成功。
"""

from typing import Optional

import httpx
from loguru import logger

from src.core.config import settings
from src.core.errors import ILOException

# 上游校验的超时见 Settings.captcha_timeout：这是注册链路里的同步阻塞点，
# 超过这个时间用户已经在怀疑卡死了。不在这里存常量 —— 模块级常量在导入时冻结，
# 改了 .env 也不会生效，排查时反而更难解释。


class CaptchaError(ILOException):
    """人机校验未通过（统一 400，前端据 code 提示重新验证）"""

    def __init__(self, message: str, *, code: str = "CAPTCHA_FAILED"):
        super().__init__(code, message, status_code=400)


class CaptchaVerifier:
    """人机校验适配器基类

    换厂商（极验 / 阿里云验证码）时只需新增一个子类并改 `CAPTCHA_PROVIDER`，
    路由侧调用点不变。
    """

    name = "base"

    def verify(
        self,
        token: Optional[str],
        *,
        remote_ip: Optional[str] = None,
        ip: Optional[str] = None,
        knock: Optional[str] = None,
        dfu: Optional[str] = None,
    ) -> None:
        raise NotImplementedError

    def _require_token(self, token: Optional[str]) -> str:
        """token 缺失即拒绝：绝不能因为「前端没传」就默认放行"""
        value = (token or "").strip()
        if not value:
            raise CaptchaError("请先完成人机验证。", code="CAPTCHA_REQUIRED")
        return value


class NullVerifier(CaptchaVerifier):
    """关闭校验（`CAPTCHA_PROVIDER=off`）

    只在非生产环境允许，生产环境由 `assert_security_config()` 在启动时直接拦下 ——
    否则一次环境变量误配就能让注册入口彻底裸奔。
    """

    name = "off"

    def verify(
        self,
        token: Optional[str],
        *,
        remote_ip: Optional[str] = None,
        ip: Optional[str] = None,
        knock: Optional[str] = None,
        dfu: Optional[str] = None,
    ) -> None:
        return


class VaptchaVerifier(CaptchaVerifier):
    """VAPTCHA V4 服务端二次校验"""

    name = "vaptcha"

    def verify(
        self,
        token: Optional[str],
        *,
        remote_ip: Optional[str] = None,
        ip: Optional[str] = None,
        knock: Optional[str] = None,
        dfu: Optional[str] = None,
    ) -> None:
        value = self._require_token(token)

        vid = (settings.vaptcha_vid or "").strip()
        vkey = (settings.vaptcha_key or "").strip()
        if not vid or not vkey:
            # 缺配置时不能静默放行：那等于「忘了配 = 没防护」，而忘配恰恰最容易发生
            logger.error("[ERROR] 未配置 VAPTCHA_VID / VAPTCHA_KEY，人机校验无法执行")
            raise CaptchaError("人机校验服务未配置，请联系管理员。", code="CAPTCHA_MISCONFIGURED")

        # V4 契约：JSON 体，密钥字段名是 vkey；knock/dfu 被 token 签名覆盖，必须一并提交
        payload = {"vid": vid, "vkey": vkey, "token": value}
        # 签名公式是 HMAC(timestamp.ip.dfu.knock, vkey)——ip 也是被签名覆盖的字段，
        # 必须与「验证时 VAPTCHA 看到的那个 IP」一致，否则上游验签必然失败。
        # 前端 validate() 回传的 ip 正是签名所用 IP，因此优先采用；它只会让验签「更可能对」，
        # 改它只会导致验签失败、无法伪造（签名仍需 vkey），所以优先采用不构成越权风险。
        # 兜底才用服务端看到的来源 IP（本机直连时是 127.0.0.1，与签名 IP 不同，故只能兜底）。
        effective_ip = (ip or "").strip() or remote_ip
        if effective_ip:
            payload["ip"] = effective_ip
        if knock:
            payload["knock"] = knock
        if dfu:
            payload["dfu"] = dfu

        try:
            response = httpx.post(
                settings.vaptcha_verify_url,
                json=payload,
                timeout=settings.captcha_timeout,
            )
            body = response.json()
        except Exception as e:  # noqa: BLE001 - 网络/解析异常统一按未通过处理
            logger.warning(f"[WARN] 人机校验请求失败（按未通过处理）: {e}")
            raise CaptchaError("人机校验服务暂时不可用，请稍后重试。")

        data = body.get("data") or {}
        try:
            data_code = int(data.get("code"))
        except (TypeError, ValueError):
            data_code = -1
        # 严格口径：data.result 为真且 data.code==0 才算通过（data.result 是真正的布尔判定）
        passed = data.get("result") is True and data_code == 0

        if not passed:
            # 上游判定原文进日志：联调阶段 URL/字段名/vkey 不对时，这一行是唯一线索。
            # 只含上游判定结果，不含用户凭证。
            logger.warning(
                f"[WARN] 人机校验未通过: code={data.get('code')} "
                f"note={data.get('note')} msg={body.get('msg')}"
            )
            raise CaptchaError("人机验证未通过，请重新验证。")


def get_captcha_verifier() -> CaptchaVerifier:
    """按配置产出校验器（每请求调用一次：provider 可从环境变量热改）"""
    provider = (settings.captcha_provider or "").strip().lower()
    if provider == "vaptcha":
        return VaptchaVerifier()
    return NullVerifier()


def is_captcha_enabled() -> bool:
    """当前是否真的在做校验（前端据此决定要不要渲染验证组件）"""
    return not isinstance(get_captcha_verifier(), NullVerifier)


def verify_captcha(
    token: Optional[str],
    *,
    request=None,
    ip: Optional[str] = None,
    knock: Optional[str] = None,
    dfu: Optional[str] = None,
) -> None:
    """路由侧统一入口：校验不通过抛 400

    `ip` 是前端 `validate()` 回传的「签名所用 IP」，优先于服务端来源 IP（详见 VaptchaVerifier）。
    """
    from src.core.net import client_ip

    get_captcha_verifier().verify(
        token,
        remote_ip=client_ip(request) if request else None,
        ip=ip,
        knock=knock,
        dfu=dfu,
    )


def assert_security_config() -> None:
    """启动期安全自检（生产默认 fail-closed，开发只告警）

    这类检查必须在启动时做而不是等第一次注册才发现：配错的代价是整个注册入口
    失去防护、或用户永远收不到重置邮件。默认按**生产**处理（见 settings.is_production），
    只有显式设了 ENVIRONMENT=development / dev / local / test 才降级为告警 ——
    忘配环境变量不再等于「自动进入无害的开发模式」。

    开发一个都不能少：
    1. JWT_SECRET 已配置且足够长（缺了连 token 都签不出来）；
    2. 人机校验已启用且凭证不是占位值（注册 / 找回 / 重置的公共闸门）；
    3. 邮件走真实 SMTP（否则重置链接只进库，用户永远收不到）；
    4. IP_HASH_SECRET 已配置（否则会话不记录任何来源，异常登录无法追溯）；
    5. 同源部署时 frontend_base_url 不能指向 127.0.0.1（邮件里的链接会打回本地）。
    """
    from src.core.security import MIN_SECRET_BYTES

    is_production = settings.is_production
    issues: list[str] = []

    def _fail_or_warn(message: str) -> None:
        # 收集而非立即抛：运维一次就能看到所有错配，不必反复改一项重启一次。
        issues.append(message)

    def _is_placeholder(value: str, prefixes: tuple[str, ...]) -> bool:
        low = (value or "").strip().lower()
        return (not low) or any(low.startswith(p) for p in prefixes)

    # ---- 1. JWT 密钥 ----
    secret = settings.jwt_secret or ""
    if len(secret.encode("utf-8")) < MIN_SECRET_BYTES:
        _fail_or_warn(
            f"JWT_SECRET 未配置或不足 {MIN_SECRET_BYTES} 字节（当前 {len(secret.encode('utf-8'))} 字节）。"
            "生成：python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )

    # ---- 2. 人机校验 ----
    provider = settings.captcha_provider.strip().lower()
    if provider == "vaptcha" and not (
        settings.vaptcha_vid and settings.vaptcha_key
    ):
        _fail_or_warn(
            "CAPTCHA_PROVIDER=vaptcha 但未配置 VAPTCHA_VID / VAPTCHA_KEY，"
            "人机校验无法执行。"
        )
        # 开发环境下模拟「已关闭」的行为，保持与既有用例一致；生产会在末尾统一抛错。
        if not is_production:
            settings.captcha_provider = "off"

    # 显式 off：生产一律拒绝（最隐蔽的误配 —— 没有任何告警，注册入口就是裸的）
    if not is_captcha_enabled():
        _fail_or_warn(
            "CAPTCHA_PROVIDER=off 不允许用于生产；请设置 CAPTCHA_PROVIDER=vaptcha "
            "并配置 VAPTCHA_VID / VAPTCHA_KEY。"
        )

    # 占位值检测：假凭证比空凭证更危险 —— 空值会被上面拦下，占位值却能让自检通过，
    # 然后在第一次注册时验签失败，把注册入口变成「谁也进不来」。
    if provider == "vaptcha":
        if _is_placeholder(
            settings.vaptcha_vid, ("your_", "id_xxx", "xxx", "placeholder", "changeme")
        ) or (
            settings.vaptcha_vid.strip().lower().startswith("id_")
            and len(settings.vaptcha_vid.strip()) < 24
        ):
            _fail_or_warn("VAPTCHA_VID 仍是占位值，请换成真实验证单元 ID。")
        if _is_placeholder(
            settings.vaptcha_key, ("your_", "key_xxx", "xxx", "placeholder", "changeme")
        ) or (
            settings.vaptcha_key.strip().lower().startswith("key_")
            and len(settings.vaptcha_key.strip()) < 32
        ):
            _fail_or_warn("VAPTCHA_KEY 仍是占位值，请换成真实密钥。")

    # ---- 3. 邮件投递 ----
    if settings.email_provider.strip().lower() == "console":
        _fail_or_warn(
            "EMAIL_PROVIDER=console 只把邮件写入数据库，不会真正投递；"
            "生产环境必须设 EMAIL_PROVIDER=smtp 并配置 SMTP_HOST / SMTP_USER / SMTP_PASSWORD / SMTP_FROM。"
        )
    else:
        for field, label in (
            (settings.smtp_host, "SMTP_HOST"),
            (settings.smtp_user, "SMTP_USER"),
            (settings.smtp_password, "SMTP_PASSWORD"),
            (settings.smtp_from, "SMTP_FROM"),
        ):
            if not (field or "").strip():
                _fail_or_warn(f"EMAIL_PROVIDER=smtp 但 {label} 未配置，邮件无法投递。")

    # ---- 4. Cookie Secure：生产不允许显式关掉 ----
    if is_production and settings.cookie_secure is False:
        _fail_or_warn(
            "生产环境 COOKIE_SECURE=false 会让长效 refresh token 经明文传输；"
            "HTTPS 部署请设 true 或留空让系统自动推导。"
        )

    # ---- 5. IP 脱敏密钥 ----
    if not (settings.ip_hash_secret or "").strip():
        _fail_or_warn(
            "IP_HASH_SECRET 未配置：会话与行为流水将不记录任何来源，"
            "异常登录无法追溯。生成：python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )

    # ---- 6. 邮件链接的回跳地址 ----
    base = (settings.frontend_base_url or "").strip().lower()
    if not base or "127.0.0.1" in base or "localhost" in base:
        _fail_or_warn(
            f"FRONTEND_BASE_URL={base or '(空)'} 指向本地地址；"
            "生产环境重置密码 / 邮箱确认邮件里的链接会把用户带回 127.0.0.1。"
        )

    # ---- 统一收口：生产一次性抛全部问题，开发只逐条告警 ----
    if not issues:
        logger.info("[安全自检] 生产安全配置检查通过")
        return
    if is_production:
        detail = "\n  ".join(f"{i + 1}. {msg}" for i, msg in enumerate(issues))
        raise RuntimeError(
            f"[安全自检] 生产环境有 {len(issues)} 项安全配置不合规，拒绝启动：\n  {detail}"
        )
    for msg in issues:
        logger.warning(f"[WARN] [安全自检] {msg}（开发环境放行，生产会拒绝启动）")


__all__ = [
    "CaptchaError",
    "CaptchaVerifier",
    "NullVerifier",
    "VaptchaVerifier",
    "assert_security_config",
    "get_captcha_verifier",
    "is_captcha_enabled",
    "verify_captcha",
]
