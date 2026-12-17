"""部署前配置自检：在 `docker compose up` 之前把缺失/错配一次性列全。

【为什么需要它】
compose 的 `${POSTGRES_PASSWORD:?}` 只能拦「根 .env 没填口令」这一项；
backend/.env 里缺 JWT_SECRET / IP_HASH_SECRET / CAPTCHA / SMTP 时，容器会先被
建起来，再由应用的启动自检抛 RuntimeError 退出，变成反复重启的 crash loop，
运维要翻 `docker compose logs` 才能看到原因。这个脚本把同一套检查提到启动前：
缺什么、去哪填、怎么生成，一次打印完，退出码非 0。

【检查口径】
- 错误（ERROR）：缺了服务就起不来，或生产形态下会 fail-closed 拒绝启动。
- 警告（WARN）：能起但能力会降级（如没配 LLM Key），或仅是提示性差异。
- 可与 `docker-compose.demo.yml` 搭配：演示覆盖会强制关闭自检，此时加 `--demo` 跳过生产项。

用法（项目根目录）：
    python check_deploy_env.py            # 按 compose 默认生产形态检查
    python check_deploy_env.py --demo     # 用 docker-compose.demo.yml 覆盖时的检查
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
ROOT_ENV = ROOT / ".env"
APP_ENV = ROOT / "backend" / ".env"
MIN_JWT_BYTES = 32

PLACEHOLDER_PREFIXES = ("your_", "id_xxx", "key_xxx", "xxx", "placeholder", "changeme")


def _read_env(path: Path) -> dict[str, str]:
    """极简 KEY=VALUE 解析：忽略注释与空行，剥掉成对引号，不展开变量。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def _is_placeholder(value: str) -> bool:
    low = (value or "").strip().lower()
    return (not low) or any(low.startswith(p) for p in PLACEHOLDER_PREFIXES)


def main() -> int:
    parser = argparse.ArgumentParser(description="部署前配置自检")
    parser.add_argument("--demo", action="store_true", help="按 docker-compose.demo.yml 覆盖形态检查")
    args = parser.parse_args()

    errors: list[str] = []
    warns: list[str] = []

    def err(msg: str) -> None:
        errors.append(msg)

    def warn(msg: str) -> None:
        warns.append(msg)

    # ---------- 1. 两个 env 文件本身（compose 硬门槛） ----------
    root_env = _read_env(ROOT_ENV)
    if not ROOT_ENV.is_file():
        err(
            "缺少项目根 .env（compose 的 ${POSTGRES_PASSWORD:?} 只读它）。"
            "执行：cp .env.compose.example .env 并填入 POSTGRES_PASSWORD"
        )
    elif not (root_env.get("POSTGRES_PASSWORD") or "").strip():
        err("项目根 .env 的 POSTGRES_PASSWORD 为空；compose 会直接拒绝启动。")

    if not APP_ENV.is_file():
        err(
            "缺少 backend/.env（compose 的 env_file 已设为 required: true，缺文件直接拒绝启动）。"
            "执行：cp backend/.env.example backend/.env 并按注释填写"
        )
    app_env = _read_env(APP_ENV)

    def get(key: str) -> str:
        return (app_env.get(key) or "").strip()

    # ---------- 2. 应用启动必需（与 captcha_service.assert_security_config 对齐） ----------
    jwt = get("JWT_SECRET")
    if len(jwt.encode("utf-8")) < MIN_JWT_BYTES:
        err(
            f"backend/.env 的 JWT_SECRET 未配置或不足 {MIN_JWT_BYTES} 字节"
            f"（当前 {len(jwt.encode('utf-8'))} 字节）。"
            '生成：python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )

    if not get("IP_HASH_SECRET"):
        err(
            "backend/.env 的 IP_HASH_SECRET 未配置（会话来源无法追溯）。"
            '生成：python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )

    # ---------- 3. 生产形态才必需的项（--demo 时跳过） ----------
    if not args.demo:
        provider = get("CAPTCHA_PROVIDER").lower()
        if provider != "vaptcha":
            err("CAPTCHA_PROVIDER 不是 vaptcha：生产环境会拒绝启动（注册入口无人机校验）。")
        else:
            if _is_placeholder(get("VAPTCHA_VID")):
                err("VAPTCHA_VID 未配置或仍是占位值。")
            if _is_placeholder(get("VAPTCHA_KEY")):
                err("VAPTCHA_KEY 未配置或仍是占位值。")

        email_provider = get("EMAIL_PROVIDER").lower()
        if email_provider != "smtp":
            err("EMAIL_PROVIDER 不是 smtp：生产环境会拒绝启动（验证/重置邮件发不出去）。")
        else:
            for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM"):
                if not get(key):
                    err(f"EMAIL_PROVIDER=smtp 但 {key} 未配置。")

        if (get("COOKIE_SECURE") or "").lower() == "false":
            err("COOKIE_SECURE=false 会让长效 refresh token 走明文，生产环境拒绝启动。")

        base = get("FRONTEND_BASE_URL").lower()
        if not base or "127.0.0.1" in base or "localhost" in base:
            err(
                f"FRONTEND_BASE_URL={(base or '(空)')} 指向本地或为空：生产自检会拒绝启动"
                "（邮件里的重置/确认链接会打回本机）。设成真实域名，如 https://你的域名"
            )

    # ---------- 4. 路由/依赖一致性（提示级） ----------
    if not get("REDIS_URL") or not get("QDRANT_URL"):
        warn("backend/.env 未显式设置 REDIS_URL / QDRANT_URL：容器内由 compose 注入，本机开发会落回 127.0.0.1 默认值。")

    db_url = get("DATABASE_URL")
    if db_url:
        try:
            db_password = urlparse(db_url).password or ""
            root_pw = (root_env.get("POSTGRES_PASSWORD") or "").strip()
            if root_pw and db_password and db_password != root_pw:
                warn(
                    "backend/.env 的 DATABASE_URL 口令与根 .env 的 POSTGRES_PASSWORD 不同："
                    "容器部署不受影响（compose 会覆盖 DATABASE_URL），但本机开发与容器会连到不同口令的库。"
                )
        except Exception:  # noqa: BLE001 - 解析失败不该阻断自检
            warn("DATABASE_URL 无法解析，请检查格式。")

    # ---------- 5. 可选能力（仅告警） ----------
    if not (get("DEEPSEEK_API_KEY") or get("OPENAI_API_KEY")):
        warn("未配置 LLM Key（DEEPSEEK_API_KEY / OPENAI_API_KEY）：服务能起，但摘要/对话/解读全部降级。")

    # ---------- 输出 ----------
    for msg in errors:
        print(f"[ERROR] {msg}")
    for msg in warns:
        print(f"[WARN]  {msg}")
    if errors:
        print(f"\n自检未通过：{len(errors)} 项错误、{len(warns)} 项警告。请修正后重新运行。")
        return 1
    print(f"配置自检通过（{len(warns)} 项警告）。可以执行 docker compose up -d --build")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 控制台默认 GBK 会误伤中文
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main())
