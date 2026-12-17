"""健康检查告警：周期性探测 /health，异常时发邮件，恢复后发恢复邮件。

设计取舍：
- 只依赖标准库（urllib + smtplib），宿主机任意 python 可跑，不需要安装运维组件。
- 探测绕过系统代理（本机 Clash/V2Ray 代理会劫持 iloknowledge.cn 并吐出假 502），
  发信直连 smtpdm.aliyun.com:465。
- 只在「状态变化」时发信（正常→异常 / 异常→正常），持续异常每 6 小时提醒一次，
  避免邮件轰炸。
- SMTP 配置复用 backend/.env（SMTP_HOST/PORT/USER/PASSWORD/FROM），不新增配置项。
- 状态文件与日志放在 backend/logs/ 下，与容器外挂日志位于同一目录。

用法：
    python health_alert.py                 # 正常探测一轮
    python health_alert.py --dry-run       # 只打印判定结果，不发信、不写状态
    python health_alert.py --url http://127.0.0.1:8000/health
"""

from __future__ import annotations

import argparse
import json
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_ENV = ROOT / "backend" / ".env"
LOG_DIR = ROOT / "backend" / "logs"
STATE_FILE = LOG_DIR / "health_alert_state.json"
LOG_FILE = LOG_DIR / "health_alert.log"

DEFAULT_URL = "https://iloknowledge.cn/health"
DEFAULT_TO = "18814037416@163.com"
TIMEOUT_SECONDS = 12
REMIND_HOURS = 6


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _log(line: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(f"{_now_iso()} {line}\n")


def _read_env(path: Path) -> dict[str, str]:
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
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key.strip()] = val
    return values


def probe(url: str) -> tuple[str, dict]:
    """返回 (status, info)。status ∈ healthy | degraded | down"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": "ilo-health-alert/1.0"})
    try:
        with opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(body)
            except ValueError:
                return "degraded", {"http": resp.status, "error": "响应不是 JSON", "body": body[:200]}
            status = str(payload.get("status") or "").lower()
            if resp.status != 200:
                return "down", {"http": resp.status, "payload": payload}
            if status == "healthy":
                return "healthy", {"http": resp.status, "payload": payload}
            return "degraded", {"http": resp.status, "payload": payload}
    except urllib.error.HTTPError as e:
        return "down", {"http": e.code, "error": str(e)}
    except Exception as e:  # noqa: BLE001 - 网络/证书/超时都算不可用
        return "down", {"error": f"{type(e).__name__}: {e}"}


def send_mail(smtp: dict[str, str], to_addr: str, subject: str, body: str) -> None:
    host = smtp.get("SMTP_HOST", "")
    port = int(smtp.get("SMTP_PORT", "465") or 465)
    user = smtp.get("SMTP_USER", "")
    password = smtp.get("SMTP_PASSWORD", "")
    sender = smtp.get("SMTP_FROM") or user
    if not (host and user and password and sender):
        raise RuntimeError("SMTP 配置不完整（SMTP_HOST/USER/PASSWORD/FROM），见 backend/.env")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to_addr
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="iloknowledge.cn")
    msg.set_content(body)

    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) as client:
        client.login(user, password)
        client.send_message(msg)


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_state(state: dict) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="ILO-Agent 健康检查邮件告警")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--to", default=DEFAULT_TO)
    parser.add_argument("--dry-run", action="store_true", help="只打印判定结果，不发信、不写状态")
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 控制台默认 GBK 会误伤中文
    except Exception:  # noqa: BLE001
        pass

    started = time.time()
    status, info = probe(args.url)
    elapsed_ms = int((time.time() - started) * 1000)
    prev = _load_state()
    prev_status = prev.get("status") or "healthy"
    last_alert_ts = float(prev.get("last_alert_ts") or 0)

    should_alert = False
    recovered = False
    if status == "healthy":
        recovered = prev_status != "healthy"
    elif prev_status == "healthy" or (time.time() - last_alert_ts) >= REMIND_HOURS * 3600:
        should_alert = True

    label = {"healthy": "正常", "degraded": "降级", "down": "不可达"}[status]
    print(f"[{_now_iso()}] {args.url} -> {label} ({elapsed_ms}ms) {info}")

    if args.dry_run:
        print(f"dry-run: should_alert={should_alert} recovered={recovered}")
        return 0

    if should_alert or recovered:
        if status == "healthy":
            subject = "[ILO-Agent] 健康检查已恢复"
            body = (
                f"恢复时间：{_now_iso()}\n"
                f"探测地址：{args.url}\n"
                f"耗时：{elapsed_ms}ms\n"
                f"checks：{json.dumps((info.get('payload') or {}).get('checks'), ensure_ascii=False)}\n"
            )
        else:
            subject = f"[ILO-Agent] 健康检查异常：{label}"
            body = (
                f"告警时间：{_now_iso()}\n"
                f"探测地址：{args.url}\n"
                f"判定：{label}（HTTP {info.get('http', '-')}，{elapsed_ms}ms）\n"
                f"详情：{json.dumps(info, ensure_ascii=False, default=str)[:1500]}\n\n"
                "排查入口：docker compose ps / docker compose logs --tail=100 api\n"
                "健康检查：curl --noproxy '*' " + args.url + "\n"
            )
        try:
            smtp = _read_env(APP_ENV)
            send_mail(smtp, args.to, subject, body)
            _log(f"probe={status} action={'notify_recovered' if recovered else 'notify_alert'} to={args.to}")
            print(f"邮件已发送：{subject} -> {args.to}")
        except Exception as e:  # noqa: BLE001 - 发信失败只记日志，下一轮继续
            _log(f"probe={status} action=notify_failed err={type(e).__name__}: {e}")
            print(f"发信失败：{type(e).__name__}: {e}", file=sys.stderr)
            return 1

    _save_state(
        {
            "status": status,
            "last_alert_ts": time.time() if should_alert else last_alert_ts,
            "updated_at": _now_iso(),
            "url": args.url,
            "last_info": info,
        }
    )
    if not (should_alert or recovered):
        _log(f"probe={status} action=none")
    return 0


if __name__ == "__main__":
    sys.exit(main())
