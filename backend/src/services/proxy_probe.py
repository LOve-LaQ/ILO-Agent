# Proxy Probe - 出网代理探测（服务层复用件）
"""判断「现在哪个代理端口能用」，供 CLI 与管理端自检按钮共用同一份逻辑。

【为什么要有这个模块，而不是各写一份】
`backend/check_proxy.py` 是排查采集故障时的手工脚本，管理端又需要一个「点一下
看看通不通」的按钮。两边各写一份探测逻辑，必然在某次调整（换探测域名、改超时、
补候选端口）后只改了一边 —— 于是出现「按钮说通、脚本说不通」这种最难解释的局面。
这里把纯逻辑沉下来，CLI 与 API 都只是它的壳。

【为什么本模块刻意不依赖 settings / loguru / 任何 src 内部模块】
它要在两种完全不同的环境里加载：容器内的 API 进程，以及宿主机上直接跑的运维脚本
（`python backend/check_proxy.py`）。后者没有初始化配置与日志系统，一旦牵连
`src.core.config` 就可能因 `.env` 缺失而抛错 —— 排查故障的工具本身不该先坏掉。
因此这里只用标准库 + httpx，代理地址由调用方传入，结果由调用方决定怎么展示。

【核心约定：探测必须等价于「容器的视角」】
容器访问宿主机代理走 `host.docker.internal`，它解析到宿主机的**局域网地址**，
不是 127.0.0.1。所以只绑回环的端口在宿主机上 curl 得通、容器里必然 ConnectError。
实测踩过：`127.0.0.1:49375` 返回 200，容器侧永远连不上。本模块一律用局域网地址
探测，并提前剔掉只绑回环的监听端口。
"""

from __future__ import annotations

import concurrent.futures
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import httpx

# 【探测端点为什么是 raw.githubusercontent.com】
# 这是 README 富化真正访问的域名（`_readme_via_raw`），「代理能取到它」等价于
# 「卡片点开有正文」，语义最准。
#
# 曾经用 `https://api.github.com/zen`，实测踩坑：采集链路自己大量调用
# api.github.com，未认证配额（60 次/小时/IP）早被打穿，探测因此恒定返回
# 403 "API rate limit exceeded" —— 一个完全正常的代理被判成故障。
# 自检工具的一次假阴性，比不自检更费时间：它会把人指向错误的方向。
PROBE_URL = "https://raw.githubusercontent.com/github/gitignore/main/README.md"
PROBE_UA = "ILO-Agent-Diagnostics/1.0"
# 光有 200 不够：代理软件在订阅到期等情况下会返回一个空内容的 200 页面。
# 要求拿到有实质内容的响应，才算「真的能取到文件」。
PROBE_MIN_BYTES = 32
# 2.0 秒：实测真实代理取这个 6KB 文件约 700 ms，而「端口在监听但不讲 HTTP」
# 的黑洞端口会一直等到超时。2 秒足以区分两者，又不会让一轮扫描拖太久。
PROBE_TIMEOUT = 2.0
# 12 而不是 24：Windows 上同时发起二三十个出站连接会被系统排队，实测 24 并发
# 反而比 12 并发慢一倍（单次 ConnectError 从毫秒级涨到 5 秒以上）。
MAX_WORKERS = 12

# 一次扫描的总预算（单个阶段）。24 端口 / 12 并发 = 2 轮 × 2 秒，
# 整次自检通常 5 秒内出结果。
SCAN_BUDGET_S = 6.0
PROBE_BUDGET_S = 10.0

# 候选端口上限：全量扫描没有意义（几百个无关端口 × 超时时间）。# 12 个 = 9 个常见端口 + 3 个高位监听，刚好在 12 并发下一轮跑完，
# 单个阶段的耗时上限就是一个探测超时（2 秒），而不是预算。
MAX_CANDIDATES = 12

# netstat 子进程的超时。**刻意不走 Settings**：本模块要在没有 `.env`、
# 没初始化配置的裸脚本环境里也能加载（排查故障的工具不该先依赖配置中心）。
# 集中成常量而非散落字面量，同样满足「超时可调」的初衷。
NETSTAT_TIMEOUT_S = 10.0

# 只对最快的几个端口做复验，避免「首轮全绿」时把预算耗在重复探测上。
MAX_CONFIRM = 5

# 常见代理软件的 HTTP 端口。先试这些，命中就不必扫全量监听。
COMMON_PROXY_PORTS: Tuple[int, ...] = (
    7890,  # Clash for Windows / Clash Verge 默认
    7897,  # Clash Verge Rev 默认混合端口
    7891,  # Clash 的 socks/http 分离配置
    1080,  # 通用 socks
    10808,  # v2rayN 默认 http
    10809,  # v2rayN 默认 socks
    2080,  # Mihomo Party
    8889,  # Surge
    6152,  # Surge
)

# 明确不是代理的本机服务：探测它们纯属浪费 3 秒超时，还会在输出里刷噪音。
IGNORED_PORTS = {
    22, 135, 139, 445, 1900, 5040, 5357, 5432, 6379, 6333, 6334,
    8000, 5173, 7680, 20241, 20242, 4173, 3000,
}

# 代理软件常用的最小/最大端口范围，用于从 netstat 结果里粗筛。
_MIN_PORT = 1024
_MAX_PORT = 65535

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}

DOCKER_HOST_ALIAS = "host.docker.internal"


@dataclass(frozen=True)
class ProbeOutcome:
    """单个端口的探测结果

    `detail` 成功时是 GitHub 返回的那句 zen 文案（能直观看出「真的通了」），
    失败时是 HTTP 状态码或异常类名。两者都**不含凭证**，可以安全回传前端。
    """

    port: int
    ok: bool
    elapsed_ms: float
    detail: str


# --------------------------------------------------------------------------
# 环境识别
# --------------------------------------------------------------------------


def in_container() -> bool:
    """是否跑在容器里

    容器内看不到宿主机进程表，扫不到全部监听端口，只能试常见端口 —— 这个差异
    必须提前告诉用户，否则「只探到 3 个端口」会被误读成「脚本坏了」。
    """
    from pathlib import Path

    return Path("/.dockerenv").exists()


def primary_ipv4() -> Optional[str]:
    """本机出口 IPv4 —— 也就是容器里 `host.docker.internal` 解析到的地址

    用 UDP `connect` 做一次路由查找（不会真的发包），比解析 ipconfig 稳，
    也不用装 psutil。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("223.5.5.5", 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def parse_port(url: Optional[str]) -> Optional[int]:
    """从 `http://host.docker.internal:7897` 里取出端口"""
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
        if parsed.port:
            return parsed.port
    except ValueError:  # 端口不是数字
        pass
    # 兜底：有的配置写成 `host:7897` 没有 scheme，urlparse 会当成路径
    match = re.search(r":(\d{2,5})/?$", url.strip())
    return int(match.group(1)) if match else None


def local_view_host() -> str:
    """「本机进程视角」的探测地址：宿主机上就是回环

    只在宿主机上有意义。它的用途是解释一件事：**为什么本机觉得代理好好的，
    容器却连不上** —— 因为代理只绑了 127.0.0.1。把两个视角的结果摆在一起，
    「打开 Allow LAN」这个动作才会显得有依据，而不是一句凭空的建议。
    """
    return "127.0.0.1"


def container_view_host(configured_url: Optional[str] = None) -> str:
    """「容器视角」的探测地址：只关心容器能不能连上宿主机代理

    这是**主口径**。`check_proxy.py` 与自检按钮都以它为准 —— 线上卡片能不能
    拿到 README，取决于容器里的进程能不能出网，而不是宿主机自己能不能。
    宿主机上探测时用局域网 IP，等价于容器里 `host.docker.internal` 解析的结果。
    """
    container = in_container()
    host = None
    if configured_url:
        try:
            host = urlparse(configured_url.strip()).hostname
        except ValueError:
            host = None

    if host and host.lower() not in _LOOPBACK_HOSTS:
        if host.lower() == DOCKER_HOST_ALIAS and not container:
            return primary_ipv4() or "127.0.0.1"
        return host

    if container:
        return DOCKER_HOST_ALIAS
    return primary_ipv4() or "127.0.0.1"


# --------------------------------------------------------------------------
# 候选端口
# --------------------------------------------------------------------------


def listening_endpoints() -> List[Tuple[str, int]]:
    """本机正在监听的 TCP (地址, 端口)（仅宿主机可用）

    走 netstat 而不是 psutil：项目没装 psutil，为一个探测功能加依赖不值当。
    中文 Windows 的 netstat 输出是 GBK，解码失败时退回 replace ——
    系统语言不该让运维工具崩掉。
    """
    try:
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            timeout=NETSTAT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    text = proc.stdout.decode("gbk", errors="replace")
    endpoints = set()
    for line in text.splitlines():
        if "LISTENING" not in line.upper():
            continue
        # 形如 `  TCP    0.0.0.0:7897    0.0.0.0:0    LISTENING    1234`
        match = re.search(r"TCP\s+(\S+):(\d{2,5})\s", line)
        if match:
            endpoints.add((match.group(1), int(match.group(2))))
    return sorted(endpoints, key=lambda item: item[1])


def reachable_from_container(addr: str) -> bool:
    """只有绑在 0.0.0.0 / 局域网地址上的端口，容器才连得上

    只绑 127.0.0.1 的端口是本次踩过的坑：宿主机 curl 通，容器 ConnectError。
    提前剔掉能省下每个端口 3 秒的超时等待。
    """
    return not (addr.startswith("127.") or addr.startswith("[::1]"))


def candidate_ports(
    configured_port: Optional[int] = None, exclude_loopback_only: bool = False
) -> List[int]:
    """待探测端口：常见端口优先，再补本机实际监听（宿主机才有该信息）

    `exclude_loopback_only=True`（check_proxy.py 的容器视角扫描）：只绑
    127.0.0.1 的端口容器连不上，提前剔除，省下每个 3 秒的超时等待。

    `exclude_loopback_only=False`（默认、管理端自检）：全都留下 —— 自检要
    同时呈现「本机能不能用」和「容器能不能用」，提前剔掉就丢掉了前一半信息。
    """
    ports: List[int] = [p for p in COMMON_PROXY_PORTS if p != configured_port]

    if not in_container():
        endpoints = listening_endpoints()
        allowed = [
            port
            for addr, port in endpoints
            if not exclude_loopback_only or reachable_from_container(addr)
        ]
        # 【为什么按端口号降序】代理软件常用「随手指定的高位端口」（65533、52893
        # 这类），而系统服务多集中在 1xxxx–4xxxx 的中段。候选要被截断时，
        # 先砍中间那批系统端口、保住高位那批，命中率明显更高。
        # 曾经按升序截断，结果把用户 .env 里的 65533 直接截掉了 —— 自检因此
        # 报告「找不到可用端口」，而那个端口明明是好的。
        for port in sorted(set(allowed), reverse=True):
            if (
                _MIN_PORT < port <= _MAX_PORT
                and port not in IGNORED_PORTS
                and port not in ports
                and port != configured_port
            ):
                ports.append(port)

    return ports[:MAX_CANDIDATES]


def skipped_loopback_count(exclude_loopback_only: bool = False) -> int:
    """有多少监听端口因为只绑回环而被排除（用于给用户一句解释）"""
    if in_container() or not exclude_loopback_only:
        return 0
    endpoints = listening_endpoints()
    return sum(1 for addr, _port in endpoints if not reachable_from_container(addr))


# --------------------------------------------------------------------------
# 探测
# --------------------------------------------------------------------------


def _client(proxy: str) -> httpx.Client:
    """httpx 0.26 起 `proxy=` 取代 `proxies=`，两种都试以兼容环境"""
    try:
        return httpx.Client(
            proxy=proxy, timeout=PROBE_TIMEOUT, trust_env=False, follow_redirects=True
        )
    except TypeError:  # pragma: no cover - 老版本 httpx
        return httpx.Client(proxies=proxy, timeout=PROBE_TIMEOUT, trust_env=False)


def probe_port(port: int, host: str) -> ProbeOutcome:
    """经该端口取一个真实的 README 文件，判断它是否是一个可用的 HTTP 代理

    `trust_env=False` 是必须的：进程里通常已设了 HTTP_PROXY（容器内由 compose
    注入），不清掉的话 httpx 会拿「当前那个代理」去测别的端口，所有端口都返回成功。
    """
    proxy = f"http://{host}:{port}"
    started = time.monotonic()
    try:
        with _client(proxy) as client:
            resp = client.get(PROBE_URL, headers={"User-Agent": PROBE_UA})
        elapsed = (time.monotonic() - started) * 1000
        size = len(resp.content)
        if resp.status_code == 200 and size >= PROBE_MIN_BYTES:
            return ProbeOutcome(port, True, elapsed, f"HTTP 200 · {size / 1024:.1f} KB")
        if resp.status_code == 403 and "rate limit" in resp.text[:300].lower():
            # 代理本身是通的，是探测目标被限流了 —— 这种情况不能记成「代理挂了」
            return ProbeOutcome(port, False, elapsed, "HTTP 403（目标限流，代理可能正常）")
        return ProbeOutcome(port, False, elapsed, f"HTTP {resp.status_code}")
    except Exception as exc:  # noqa: BLE001 - 失败原因不重要，只需区分通/不通
        return ProbeOutcome(
            port, False, (time.monotonic() - started) * 1000, type(exc).__name__
        )


def probe_ports(
    ports: Sequence[int], host: str, budget_s: float = PROBE_BUDGET_S
) -> List[ProbeOutcome]:
    """并发探测一批端口，超出总预算的一律记为 timeout

    【为什么总预算必须真的能截断】单个端口已有超时，但「端口在监听却不讲
    HTTP」的黑洞端口会一路耗到超时；几十个串起来就是几十秒。管理端是个按钮，
    用户会一直盯着它转。

    【为什么手动 shutdown 而不是用 with】`with ThreadPoolExecutor` 退出时
    执行 `shutdown(wait=True)`，会把还没跑完的探测全部等完 —— 预算是设了，
    时间一分没省。这里显式 `wait=False, cancel_futures=True`，超预算就立刻
    返回，未完成的按 timeout 记。
    """
    if not ports:
        return []

    started = time.monotonic()
    outcomes: List[ProbeOutcome] = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
    futures = {pool.submit(probe_port, port, host): port for port in ports}
    try:
        for future in concurrent.futures.as_completed(futures, timeout=budget_s):
            outcomes.append(future.result())
    except (TimeoutError, concurrent.futures.TimeoutError):
        elapsed = (time.monotonic() - started) * 1000
        for future, port in futures.items():
            if future.done():
                continue
            future.cancel()
            outcomes.append(ProbeOutcome(port, False, elapsed, "探测超时"))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return sorted(outcomes, key=lambda item: item.port)


def confirm_ports(ports: Iterable[int], host: str) -> dict:
    """对首轮成功的端口再探一次，返回 {端口: 耗时 ms}

    单次成功不足为凭：Windows 的 TIME_WAIT 残影、刚断开的代理连接、防火墙上
    一时的放行，都能让一个死端口返回一次 200。配置是要写进 .env 长期生效的，
    误报会让人以为「已经修好了」然后继续排查别的地方。
    """
    confirmed = {}
    for port in ports:
        outcome = probe_port(port, host)
        if outcome.ok:
            confirmed[port] = outcome.elapsed_ms
    return confirmed


__all__ = [
    "DOCKER_HOST_ALIAS",
    "MAX_CANDIDATES",
    "MAX_CONFIRM",
    "PROBE_BUDGET_S",
    "PROBE_TIMEOUT",
    "PROBE_URL",
    "ProbeOutcome",
    "candidate_ports",
    "confirm_ports",
    "container_view_host",
    "in_container",
    "listening_endpoints",
    "local_view_host",
    "parse_port",
    "primary_ipv4",
    "probe_port",
    "probe_ports",
    "reachable_from_container",
    "skipped_loopback_count",
]
