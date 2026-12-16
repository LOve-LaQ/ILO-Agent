# Diagnostics - 运行环境自检（管理员可见）
"""把「采集链路静默降级」这类故障变成一次可自助的检查。

【故障长什么样】
容器出网要靠宿主机上的代理软件（Clash / V2Ray 等），而这类软件重启后监听端口
会变。`.env` 里的 `ILO_HTTP_PROXY` 一旦指向死端口，表现是「采集成功、但 README
一张都没抓到」—— 因为富化失败按设计不影响主流程，批次状态照样是 succeeded。
没有这个自检之前，唯一的发现途径是几周后有人问「为什么卡片点开是空的」。

【为什么必须查两个视角】
同一台机器上，「本机能不能连代理」和「容器能不能连代理」是两个不同的问题：
代理软件默认只监听 127.0.0.1，此时本机一切正常，容器却必然 ConnectError。
只报一个结论会出现两种误导 —— 要么让本地开发的人以为代理坏了，要么让线上的人
以为一切正常。所以这里同时给出：
- **容器视角**（局域网地址 / `host.docker.internal`）：线上链路的真实路径，主口径
- **本机视角**（127.0.0.1）：只用来解释「为什么我本机觉得没问题」

【这里做的三件事】
1. **判定现在通不通**：先探当前生效配置，不通再扫候选端口找替代；
2. **留下痕迹**：结果写入 `logs/proxy-diagnostics.jsonl`（最近 200 次），并同步
   落一条 WARNING/INFO 到主日志 —— 出问题时能和当时的采集日志对上时间；
3. **给出下一步动作**：只说「代理挂了」等于没说，必须指出改哪个文件、填什么值、
   重建哪个容器。

【为什么不在后台定时跑】
定时探测会持续消耗代理流量、并制造大量「半夜代理软件休眠」的假告警。真正需要
定时看的是**采集结果**（批次 stats 已记录每次的富化成功率），而代理是否可用
是一个「我觉得不对了，帮我看看」的即时问题。
"""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from loguru import logger

from src.core.config import LOG_DIR
from src.services.proxy_probe import (
    DOCKER_HOST_ALIAS,
    SCAN_BUDGET_S,
    ProbeOutcome,
    candidate_ports,
    confirm_ports,
    container_view_host,
    in_container,
    local_view_host,
    parse_port,
    probe_port,
    probe_ports,
    skipped_loopback_count,
)

HISTORY_FILE = LOG_DIR / "proxy-diagnostics.jsonl"
HISTORY_MAX_LINES = 200

# 优先级（从高到低）—— 每一档都在解决一种「读到的值不是真正在用的值」：
#
# 1. 进程里的 `ILO_HTTP_PROXY`：容器内由 compose 注入，与运行态完全一致；
# 2. 项目根 `.env` 的 `ILO_HTTP_PROXY`：宿主机上的**项目权威配置**。
#    这一档必须排在系统代理之前 —— 否则会出现「系统里存着 Clash 的旧端口、
#    面板据此建议你把 .env 改成它已经是的值」这种自相矛盾的结论；
# 3. 系统 `HTTP(S)_PROXY`：本地 dev 时 httpx 实际走的就是它，作为最后兜底。
_EXPLICIT_ENV_KEY = "ILO_HTTP_PROXY"
_SYSTEM_PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
# 测试要把这些全部清空，集中成一份名单避免漏
_ENV_KEYS = (_EXPLICIT_ENV_KEY, *_SYSTEM_PROXY_KEYS)

STATUS_OK = "ok"
STATUS_MISCONFIGURED = "misconfigured"
STATUS_LOOPBACK_ONLY = "loopback_only"
STATUS_UNREACHABLE = "unreachable"
STATUS_UNCONFIGURED = "unconfigured"

# 文案在后端统一给，前端只负责配色 —— 两边各写一套说法必然出现
# 「按钮说端口失效、面板说代理不可用」这种自相矛盾
STATUS_LABELS = {
    STATUS_OK: "正常",
    STATUS_MISCONFIGURED: "端口已失效，但找到了可用替代",
    STATUS_LOOPBACK_ONLY: "代理只对本机开放，容器连不上",
    STATUS_UNREACHABLE: "代理不可用",
    STATUS_UNCONFIGURED: "未配置代理",
}


def project_env_file() -> Optional[Path]:
    """项目根 `.env`（docker compose 读的那一份）

    `src/services/diagnostics.py` -> parents[3] == 项目根。
    容器内的 `/app` 下没有这个文件，此时返回 None，只依赖进程环境变量。
    """
    candidate = Path(__file__).resolve().parents[3] / ".env"
    return candidate if candidate.exists() else None


def _read_env_proxy_file() -> Optional[str]:
    env_file = project_env_file()
    if env_file is None:
        return None
    try:
        text = env_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("ILO_HTTP_PROXY="):
            value = stripped.split("=", 1)[1].strip()
            return value or None
    return None


def configured_proxy() -> Tuple[Optional[str], str]:
    """当前生效的代理地址 + 它的来源（给用户看的一句话）

    【为什么连「来源」一起返回】同一个人可能改了 `.env` 却忘了重建容器，
    此时自检显示的值和他记忆里刚改的值不一样 —— 不说清来源，他会以为按钮读错了。
    """
    explicit = (os.environ.get(_EXPLICIT_ENV_KEY) or "").strip()
    if explicit:
        return explicit, f"环境变量 {_EXPLICIT_ENV_KEY}"

    # 项目根 .env 排在系统代理之前：那份文件才是「本项目要用的代理」，
    # 系统代理变量只是这台机器恰好装了某个代理软件。
    from_file = _read_env_proxy_file()
    if from_file:
        return from_file, "项目根 .env 的 ILO_HTTP_PROXY"

    for key in _SYSTEM_PROXY_KEYS:
        value = (os.environ.get(key) or "").strip()
        if value:
            # 容器内的 HTTP(S)_PROXY 是 compose 从项目 .env 注入的，那**就是**
            # 项目配置，不能加「系统代理」的暗示；只有宿主机上它才真的与项目无关。
            suffix = "" if in_container() else "（系统代理，不是项目配置）"
            return value, f"环境变量 {key}{suffix}"
    return None, "未配置"


def _mask(url: str) -> str:
    """回传前去掉 userinfo（`http://user:pass@host:port` 里的账号密码）

    代理带认证是常见配置，而自检结果会显示在页面、写进日志、落到 jsonl。
    这一层过滤是必须的。
    """
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    if not rest:
        return url
    _userinfo, _, hostpart = rest.rpartition("@")
    return f"{scheme}://***@{hostpart}"


def _suggested_url(port: int) -> str:
    """建议写回配置的地址

    一律写别名 `host.docker.internal`，因为项目根 `.env` 的唯一读者是
    docker compose，值会被注入容器；容器里那个别名解析到宿主机。
    写探测用的局域网 IP 会随 DHCP 变化，换台机器就失效 —— 那种「修好了但下次
    开机又坏」的配置比不改更糟。
    """
    return f"http://{DOCKER_HOST_ALIAS}:{port}"


def _advice_for(
    status: str,
    container: bool,
    suggested_port: Optional[int],
    configured_port: Optional[int],
    container_host: str,
    local_host: Optional[str],
) -> List[str]:
    """下一步动作。每条都必须是可执行的动词短语，不写「请检查网络」这种空话。"""
    if status == STATUS_OK:
        return ["采集链路应当正常，不需要改配置。"]

    if status == STATUS_MISCONFIGURED and suggested_port is not None:
        return [
            f"把项目根 .env 的 ILO_HTTP_PROXY 改成 {_suggested_url(suggested_port)}",
            "docker compose -f docker-compose.yml -f docker-compose.demo.yml "
            "up -d --no-deps --force-recreate api",
            "重建后回到这里再点一次自检，确认变成「正常」。",
        ]

    if status == STATUS_LOOPBACK_ONLY:
        return [
            f"端口 {configured_port} 在本机（{local_host}）可用，但容器连不上"
            f"（探测地址 {container_host}）。",
            "在代理软件里打开「允许局域网连接 / Allow LAN」，让它监听 0.0.0.0 而不是 127.0.0.1。",
            "改完不必改 .env，回到这里再点一次自检即可。",
        ]

    if status == STATUS_UNCONFIGURED:
        return [
            "项目没有配置出网代理：容器将直连 GitHub，多数网络环境下会超时。",
            "在项目根 .env 里加一行 ILO_HTTP_PROXY=http://host.docker.internal:<端口>，"
            "再重建 api 容器。",
        ]

    if container:
        return [
            f"容器内探测 {container_host}:<端口> 全部失败：先确认宿主机上的代理软件在运行。",
            "检查代理软件的「允许局域网连接 / Allow LAN」是否打开 —— 容器访问的是"
            "宿主机局域网地址，只监听回环的端口容器连不上。",
            "若刚重启过代理软件，端口通常会变；等它稳定后重新点一次自检。",
        ]

    return [
        f"在 {container_host}（容器视角）和 127.0.0.1（本机视角）上都没有端口能取到 README。",
        "先确认代理软件正在运行、订阅没有过期；能打开 https://raw.githubusercontent.com 再回来。",
        "若刚重启过代理软件，端口通常会变；等它稳定后重新点一次自检。",
    ]


def _append_history(record: dict) -> None:
    """追加一条历史并做行数截断

    用 JSONL 而不是 SQLite：这份数据的唯一读者是「出事后想看看刚才几次怎么样」，
    为它单独建表、写迁移、加清理任务的成本远高于收益。
    """
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        lines: List[str] = []
        if HISTORY_FILE.exists():
            lines = HISTORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        lines = [line for line in lines if line.strip()][-(HISTORY_MAX_LINES - 1) :]
        lines.append(json.dumps(record, ensure_ascii=False))
        HISTORY_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as exc:  # pragma: no cover - 磁盘只读等极端情况
        # 自检结果本身不能因为「写不进历史」而变成失败，但必须留痕
        logger.warning(f"代理自检历史写入失败：{exc}")


def read_history(limit: int = 10) -> List[dict]:
    """最近的诊断记录（最新在前）

    单条解析失败直接跳过：文件可能被手工编辑过，一行坏数据不该让整个面板空白。
    """
    if not HISTORY_FILE.exists():
        return []
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:  # pragma: no cover
        return []

    records: List[dict] = []
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
        if len(records) >= limit:
            break
    return records


def _scan_candidates(
    configured_port: Optional[int], container_host: str
) -> Tuple[List[dict], Optional[int]]:
    """扫候选端口，返回 (明细列表, 建议端口)

    【为什么只按容器视角扫】容器视角是主口径 —— 线上卡片能不能拿到 README
    取决于它。给每个候选端口再补一次本机视角探测，等于把耗时翻倍去回答一个
    次要问题（「我本机为什么觉得没问题」），而那个问题只需要对**配置端口**
    回答一次就够了（见 run_proxy_diagnostic）。
    """
    ports = candidate_ports(configured_port)
    if not ports:
        return [], None

    outcomes = probe_ports(ports, container_host, budget_s=SCAN_BUDGET_S)
    details = [
        {
            "port": item.port,
            "ok": item.ok,
            "local_ok": None,
            "elapsed_ms": int(item.elapsed_ms),
            "detail": item.detail,
            "current": False,
        }
        for item in outcomes
    ]

    usable = sorted(
        (item for item in details if item["ok"]), key=lambda item: item["elapsed_ms"]
    )
    if not usable:
        return details, None

    # 只需要一个结论：给用户「最值得改成的那个端口」。对最快的那个做一次复验，
    # 而不是全部 —— 单个 200 可能只是 TIME_WAIT 残影，但复验 5 个只会让按钮
    # 多转十几秒，换来的信息增量接近于零。
    confirmed = confirm_ports([item["port"] for item in usable[:1]], container_host)
    if not confirmed:
        for item in details:
            item["ok"] = False
            item["detail"] = "复验未通过（可能是瞬时连接）"
        return details, None

    for item in details:
        if item["ok"] and item["port"] not in confirmed:
            item["ok"] = False
            item["detail"] = "复验未通过（可能是瞬时连接）"

    best = min(confirmed, key=lambda port: confirmed[port])
    return details, best


def _probe_configured(
    configured_port: int, container_host: str, local_host: Optional[str]
) -> Tuple[ProbeOutcome, Optional[bool]]:
    """探测当前配置端口，返回 (容器视角结果, 本机视角是否可用)

    【为什么两个视角并行】容器视角不通时才有必要看本机视角，但那时再补一次
    探测就多等一个超时（2 秒）。两个视角同时发出，主口径先回来的结论不变，
    只是省掉那 2 秒 —— 按钮的等待时间直接决定用户会不会以为它坏了。

    【为什么容器视角通了就不等本机视角】那时 `local_ok` 不影响任何结论，
    `shutdown(wait=False)` 让后台那次探测自生自灭即可。
    """
    if local_host is None:
        return probe_port(configured_port, container_host), None

    pool = ThreadPoolExecutor(max_workers=2)
    container_future = pool.submit(probe_port, configured_port, container_host)
    local_future = pool.submit(probe_port, configured_port, local_host)
    try:
        container_outcome = container_future.result()
        local_ok = None if container_outcome.ok else local_future.result().ok
        return container_outcome, local_ok
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def run_proxy_diagnostic(triggered_by: str = "") -> dict:
    """完整跑一次自检，返回可直接落库/回传的字典

    【为什么配置可用时立刻返回，不去扫候选端口】正常路径下这个按钮应该 1 秒内
    出结果。扫几十个端口是为了「配置坏了、帮我找新的」，配置好的时候扫它纯属
    让用户盯着转圈。
    """
    started = time.monotonic()
    configured, source = configured_proxy()
    configured_port = parse_port(configured)
    container = in_container()
    container_host = container_view_host(configured)
    local_host = None if container else local_view_host()

    configured_outcome = None
    configured_local_ok: Optional[bool] = None
    candidates: List[dict] = []

    if configured_port is not None:
        configured_outcome, configured_local_ok = _probe_configured(
            configured_port, container_host, local_host
        )

        candidates.append(
            {
                "port": configured_port,
                "ok": configured_outcome.ok,
                "local_ok": configured_local_ok,
                "elapsed_ms": int(configured_outcome.elapsed_ms),
                "detail": configured_outcome.detail,
                "current": True,
            }
        )

    suggested_port: Optional[int] = None
    if configured_outcome is not None and configured_outcome.ok:
        status = STATUS_OK
    else:
        scanned, suggested_port = _scan_candidates(configured_port, container_host)
        candidates.extend(scanned)

        if suggested_port is not None:
            status = STATUS_MISCONFIGURED
        elif configured_local_ok:
            # 本机能用、容器不能用 —— 最容易被误判成「代理没问题」的情形
            status = STATUS_LOOPBACK_ONLY
        elif configured_port is None:
            status = STATUS_UNCONFIGURED
        else:
            status = STATUS_UNREACHABLE

    # 通的排前面；同组里当前配置优先，然后按端口号稳定排序
    candidates.sort(key=lambda item: (not item["ok"], not item.get("current"), item["port"]))

    elapsed_ms = int((time.monotonic() - started) * 1000)
    now = datetime.now(timezone.utc)

    result = {
        "checked_at": now,
        "environment": "container" if container else "host",
        "probe_host": container_host,
        "local_host": local_host,
        "configured": _mask(configured) if configured else None,
        "configured_source": source,
        "configured_port": configured_port,
        "status": status,
        "status_label": STATUS_LABELS[status],
        "elapsed_ms": elapsed_ms,
        "candidates": candidates,
        "skipped_loopback": skipped_loopback_count(exclude_loopback_only=True),
        "suggested_port": suggested_port,
        "suggested_url": _suggested_url(suggested_port) if suggested_port else None,
        "advice": _advice_for(
            status, container, suggested_port, configured_port, container_host, local_host
        ),
    }

    # ---- 留痕：主日志 + 历史文件 ----
    if status == STATUS_OK:
        logger.info(
            f"代理自检通过：{_mask(configured or '')}（{elapsed_ms} ms，"
            f"{'容器' if container else '宿主机'}环境）"
        )
    else:
        # WARNING 级别是刻意的：这条要能和采集日志并排出现在同一次故障排查里
        logger.warning(
            f"代理自检未通过：status={status} configured_port={configured_port} "
            f"probe_host={container_host} suggested_port={suggested_port}（{elapsed_ms} ms）"
        )

    _append_history(
        {
            "checked_at": now.isoformat(),
            "environment": result["environment"],
            "status": status,
            "status_label": STATUS_LABELS[status],
            "configured_port": configured_port,
            "suggested_port": suggested_port,
            "elapsed_ms": elapsed_ms,
            "triggered_by": triggered_by,
        }
    )

    return result


__all__ = [
    "HISTORY_FILE",
    "STATUS_LABELS",
    "STATUS_LOOPBACK_ONLY",
    "STATUS_MISCONFIGURED",
    "STATUS_OK",
    "STATUS_UNCONFIGURED",
    "STATUS_UNREACHABLE",
    "configured_proxy",
    "read_history",
    "run_proxy_diagnostic",
]
