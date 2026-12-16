#!/usr/bin/env python3
"""代理端口自检：告诉你现在该往 .env 里填哪个端口。

【这个脚本和管理端「环境自检」按钮是同一份逻辑】
真正的探测实现在 `src/services/proxy_probe.py`，这里只是命令行外壳。共用一份
是为了避免「按钮说通、脚本说不通」——那种局面比两端都不可用更难排查。

【这个脚本用的是「容器视角」】
它的存在理由是「线上容器的卡片为什么没有 README」，所以探测地址取宿主机的
局域网 IP（等价于容器里 `host.docker.internal` 解析到的地址），并且跳过只绑
回环的端口 —— 那些端口宿主机 curl 得通，容器必然 ConnectError。

【为什么端口会变】Clash / V2Ray 这类软件重启后监听端口可能改变。`.env` 里的
`ILO_HTTP_PROXY` 一旦指向死端口，表现是「采集成功、但 README 一张都没抓到」，
因为富化失败按设计不影响主流程，批次状态照样是 succeeded。

用法
----
宿主机（项目根目录，推荐）::

    backend\\ilo\\Scripts\\python.exe backend\\check_proxy.py

确认后自动改写 .env::

    ... check_proxy.py --write

容器内（扫不到宿主全部监听，只能试常见端口）::

    docker compose exec -T api python check_proxy.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 让 `python backend/check_proxy.py` 在任何工作目录下都能 import 到 src
sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.services.proxy_probe import (  # noqa: E402 - 必须在 sys.path 调整之后
    COMMON_PROXY_PORTS,
    candidate_ports,
    confirm_ports,
    container_view_host,
    in_container,
    parse_port,
    probe_port,
    probe_ports,
    skipped_loopback_count,
)

ENV_KEY = "ILO_HTTP_PROXY"


def project_root() -> Path:
    """backend/check_proxy.py -> 项目根"""
    return Path(__file__).resolve().parents[1]


def read_env_proxy() -> str | None:
    """读项目根 .env 里的 ILO_HTTP_PROXY（docker-compose 只认这一处）"""
    env_file = project_root() / ".env"
    if not env_file.exists():
        return None
    for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith(f"{ENV_KEY}="):
            return stripped.split("=", 1)[1].strip() or None
    return None


def write_env(port: int, host: str) -> Path:
    """把可用端口写回 .env（只改这一行，其余内容原样保留）"""
    env_file = project_root() / ".env"
    text = env_file.read_text(encoding="utf-8", errors="replace")
    new_line = f"{ENV_KEY}=http://{host}:{port}"
    lines = text.splitlines()
    replaced = False
    for index, line in enumerate(lines):
        if line.strip().startswith(f"{ENV_KEY}="):
            lines[index] = new_line
            replaced = True
            break
    if not replaced:
        lines.append(new_line)
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return env_file


def main() -> int:
    parser = argparse.ArgumentParser(description="检测容器出网代理端口是否可用")
    parser.add_argument("--write", action="store_true", help="找到可用端口后直接写回项目根 .env")
    parser.add_argument("--host", help="覆盖探测地址（默认自动取容器视角的宿主机地址）")
    args = parser.parse_args()

    container = in_container()
    configured = read_env_proxy()
    configured_port = parse_port(configured)
    host = args.host or container_view_host(configured)

    print(f"运行环境：{'容器内' if container else '宿主机'}")
    print(f"探测地址：{host}:<端口>（容器视角，host.docker.internal 解析到这里）")
    print(f"当前配置：{configured or '（.env 未设置 ' + ENV_KEY + '）'}")
    print()

    if configured_port:
        outcome = probe_port(configured_port, host)
        if outcome.ok:
            print(f"✅ 当前端口 {configured_port} 可用：{outcome.detail}（{outcome.elapsed_ms:.0f} ms）")
            print("   采集链路应当正常，不需要改配置。")
            return 0
        print(f"❌ 当前端口 {configured_port} 不可用：{outcome.detail}")
        print()

    # 候选：常见端口优先，再看本机实际监听了什么（容器视角，排除回环）
    candidates = candidate_ports(configured_port, exclude_loopback_only=True)
    if container:
        print("容器内扫不到宿主全部监听，只试常见端口（建议在宿主机跑这个脚本）")
    else:
        skipped = skipped_loopback_count(exclude_loopback_only=True)
        print(f"待探测 {len(candidates)} 个候选（{skipped} 个只绑回环的端口已跳过）")
    print()

    if not candidates:
        print("没有可试的端口。请确认代理软件已启动。")
        print(f"（常见端口：{', '.join(str(p) for p in COMMON_PROXY_PORTS)}）")
        return 1

    results = probe_ports(candidates, host)
    first_round = [item.port for item in results if item.ok]

    for item in results:
        mark = "·" if item.ok else " "
        print(f"  {mark} {item.port:<6} {item.detail:<26} {item.elapsed_ms:.0f} ms")

    if not first_round:
        print()
        print("❌ 没有找到可用代理端口。")
        print("   检查代理软件是否在运行、是否允许局域网连接（容器要靠局域网 IP 访问）。")
        return 1

    # 首轮成功不足为凭：TIME_WAIT 残影、刚断开的连接、一时的防火墙放行都能让
    # 死端口返回一次 200。配置是长期生效的，误报比漏报更贵。
    confirmed = confirm_ports(first_round, host)
    print()
    if not confirmed:
        print("❌ 首轮有端口返回 200，但复验全部失败（多半是瞬时连接或 TIME_WAIT 残影）。")
        print("   这通常意味着代理软件正在重启，稍等几秒再跑一次。")
        return 1

    best_port = min(confirmed, key=lambda port: confirmed[port])
    print(f"✅ 可用端口：{', '.join(str(p) for p in sorted(confirmed))}")
    print(f"   建议使用 {best_port}（最快，{confirmed[best_port]:.0f} ms）")
    print()
    print("下一步：")
    print(f"  {ENV_KEY}=http://host.docker.internal:{best_port}")
    if not container:
        print(
            "  docker compose -f docker-compose.yml -f docker-compose.demo.yml "
            "up -d --no-deps --force-recreate api"
        )

    if args.write:
        path = write_env(best_port, "host.docker.internal")
        print()
        print(f"已写入 {path}（注意：写的是 host.docker.internal，不是探测用的局域网 IP）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
