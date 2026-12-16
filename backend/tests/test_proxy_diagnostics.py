# Tests - 代理自检（管理端环境诊断）
"""覆盖三块：

1. **权限边界**：普通用户 / 匿名一律进不来（自检会探测本机端口、写历史文件，
   不是只读接口）；
2. **四种判定**：ok / misconfigured / loopback_only / unreachable / unconfigured
   —— 判定逻辑是本功能的全部价值，错一个就会把人指向错误的排查方向；
3. **留痕**：历史文件环形截断、按时间倒序、坏行跳过。

所有网络探测都被替换成假实现：真实探测会打到 GitHub，在 CI 上既慢又不稳定，
而这里要验证的是「拿到探测结果之后怎么判断」，不是 httpx 会不会发请求。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from src.services import diagnostics as diag
from src.services.proxy_probe import ProbeOutcome

CONTAINER_HOST = "10.0.0.5"
LOCAL_HOST = "127.0.0.1"


# --------------------------------------------------------------------------
# 假探测
# --------------------------------------------------------------------------


def _outcome(port: int, ok: bool, detail: str) -> ProbeOutcome:
    return ProbeOutcome(port=port, ok=ok, elapsed_ms=12.0, detail=detail)


def _fake_probe(container_ok: dict, local_ok: dict):
    """按 host 区分视角的假探测：容器视角看 container_ok，本机视角看 local_ok"""

    def probe(port: int, host: str) -> ProbeOutcome:
        table = local_ok if host == LOCAL_HOST else container_ok
        ok, detail = table.get(port, (False, "ConnectError"))
        return _outcome(port, ok, detail)

    return probe


def _wire(monkeypatch, tmp_path, configured, container_ok, local_ok, *, container=False):
    """把诊断模块的外部依赖全部换成可控实现"""
    monkeypatch.setattr(diag, "HISTORY_FILE", tmp_path / "proxy-diagnostics.jsonl")
    monkeypatch.setattr(diag, "in_container", lambda: container)
    monkeypatch.setattr(diag, "container_view_host", lambda url=None: CONTAINER_HOST)
    monkeypatch.setattr(diag, "local_view_host", lambda: LOCAL_HOST)
    monkeypatch.setattr(diag, "skipped_loopback_count", lambda **kwargs: 0)
    monkeypatch.setattr(
        diag, "candidate_ports", lambda port=None, **kwargs: [7890, 65533]
    )
    for key in diag._ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(diag, "_read_env_proxy_file", lambda: configured)

    probe = _fake_probe(container_ok, local_ok)
    monkeypatch.setattr(diag, "probe_port", probe)
    monkeypatch.setattr(
        diag,
        "probe_ports",
        lambda ports, host, budget_s=0: [probe(port, host) for port in ports],
    )
    monkeypatch.setattr(
        diag,
        "confirm_ports",
        lambda ports, host: {p: 15.0 for p in ports if probe(p, host).ok},
    )
    return probe


# --------------------------------------------------------------------------
# 判定
# --------------------------------------------------------------------------


def test_status_ok_when_configured_port_works(monkeypatch, tmp_path):
    """当前配置在容器视角可用 → ok，且不去扫候选端口（省时间）"""
    _wire(
        monkeypatch,
        tmp_path,
        "http://host.docker.internal:7890",
        container_ok={7890: (True, "HTTP 200 · 5.7 KB")},
        local_ok={},
    )

    result = diag.run_proxy_diagnostic()

    assert result["status"] == diag.STATUS_OK
    assert result["suggested_port"] is None
    # 空 advice 会让前端留白，正常也要给一句话
    assert result["advice"]
    # 只应包含当前配置那一条，没有多余扫描结果
    assert [item["port"] for item in result["candidates"]] == [7890]
    assert result["candidates"][0]["current"] is True


def test_status_misconfigured_when_alternative_found(monkeypatch, tmp_path):
    """配置端口失效但扫到可用替代 → misconfigured，并给出可直接抄的地址"""
    _wire(
        monkeypatch,
        tmp_path,
        "http://host.docker.internal:7890",
        container_ok={65533: (True, "HTTP 200 · 5.7 KB")},
        local_ok={},
    )

    result = diag.run_proxy_diagnostic()

    assert result["status"] == diag.STATUS_MISCONFIGURED
    assert result["suggested_port"] == 65533
    # 必须写别名而不是探测用的局域网 IP：后者会随 DHCP 变化
    assert result["suggested_url"] == "http://host.docker.internal:65533"
    assert any("ILO_HTTP_PROXY" in line for line in result["advice"])


def test_status_loopback_only_when_local_but_not_container(monkeypatch, tmp_path):
    """代理只绑回环：本机可用、容器不可用 —— 最容易被误判成「一切正常」的情形"""
    _wire(
        monkeypatch,
        tmp_path,
        "http://127.0.0.1:7890",
        container_ok={},
        local_ok={7890: (True, "HTTP 200 · 5.7 KB")},
    )

    result = diag.run_proxy_diagnostic()

    assert result["status"] == diag.STATUS_LOOPBACK_ONLY
    assert result["candidates"][0]["local_ok"] is True
    assert result["candidates"][0]["ok"] is False
    assert any("Allow LAN" in line for line in result["advice"])


def test_status_unreachable_when_nothing_works(monkeypatch, tmp_path):
    """两个视角都不通 → unreachable，且不给出误导性的建议端口"""
    _wire(monkeypatch, tmp_path, "http://host.docker.internal:7890", {}, {})

    result = diag.run_proxy_diagnostic()

    assert result["status"] == diag.STATUS_UNREACHABLE
    assert result["suggested_port"] is None
    assert result["suggested_url"] is None
    assert result["advice"]


def test_status_unconfigured_when_no_proxy_at_all(monkeypatch, tmp_path):
    """完全没配代理 → unconfigured（与「配了但不通」必须分开，处置动作不同）"""
    _wire(monkeypatch, tmp_path, None, {}, {})

    result = diag.run_proxy_diagnostic()

    assert result["status"] == diag.STATUS_UNCONFIGURED
    assert result["configured"] is None
    assert result["configured_port"] is None


def test_container_only_probes_one_view(monkeypatch, tmp_path):
    """容器内没有「本机视角」这个概念，local_host 必须为 None"""
    _wire(
        monkeypatch,
        tmp_path,
        "http://host.docker.internal:7890",
        container_ok={7890: (True, "HTTP 200 · 5.7 KB")},
        local_ok={},
        container=True,
    )

    result = diag.run_proxy_diagnostic()

    assert result["environment"] == "container"
    assert result["local_host"] is None
    assert result["candidates"][0]["local_ok"] is None


# --------------------------------------------------------------------------
# 凭证脱敏
# --------------------------------------------------------------------------


def test_credentials_are_masked(monkeypatch, tmp_path):
    """带认证的代理地址回传前必须去掉账号密码（会显示在页面、写进日志）"""
    _wire(
        monkeypatch,
        tmp_path,
        "http://user:secret@host.docker.internal:7890",
        container_ok={7890: (True, "HTTP 200 · 5.7 KB")},
        local_ok={},
    )

    result = diag.run_proxy_diagnostic()

    assert "secret" not in (result["configured"] or "")
    assert "user" not in (result["configured"] or "").split("@")[0]
    assert "7890" in result["configured"]


# --------------------------------------------------------------------------
# 历史留痕
# --------------------------------------------------------------------------


def test_history_is_newest_first_and_skips_broken_lines(monkeypatch, tmp_path):
    """历史按时间倒序；单行损坏只跳过该行，不能让整个面板变红"""
    history = tmp_path / "proxy-diagnostics.jsonl"
    monkeypatch.setattr(diag, "HISTORY_FILE", history)
    history.write_text(
        "\n".join(
            [
                json.dumps({"checked_at": "2026-01-01T00:00:00+00:00", "status": "ok"}),
                "{ 这不是 JSON",
                json.dumps({"checked_at": "2026-01-02T00:00:00+00:00", "status": "unreachable"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    records = diag.read_history(limit=10)

    assert [item["status"] for item in records] == ["unreachable", "ok"]


def test_history_is_capped(monkeypatch, tmp_path):
    """超过上限时丢最旧的记录，文件不会无限增长"""
    history = tmp_path / "proxy-diagnostics.jsonl"
    monkeypatch.setattr(diag, "HISTORY_FILE", history)
    monkeypatch.setattr(diag, "HISTORY_MAX_LINES", 3)

    for index in range(6):
        diag._append_history({"checked_at": f"2026-01-0{index + 1}T00:00:00+00:00", "status": "ok"})

    lines = [line for line in history.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 3
    # 保留的应当是最后三次
    assert "2026-01-06" in lines[-1]
    assert "2026-01-01" not in "\n".join(lines)


def test_diagnostic_writes_one_history_entry(monkeypatch, tmp_path):
    """每跑一次就留一条痕迹：没有这个，事后无法和采集日志对时间轴"""
    _wire(
        monkeypatch,
        tmp_path,
        "http://host.docker.internal:7890",
        container_ok={7890: (True, "HTTP 200 · 5.7 KB")},
        local_ok={},
    )

    diag.run_proxy_diagnostic(triggered_by="admin-1")
    diag.run_proxy_diagnostic(triggered_by="admin-1")

    records = diag.read_history(limit=10)
    assert len(records) == 2
    assert records[0]["triggered_by"] == "admin-1"
    assert records[0]["status"] == diag.STATUS_OK


# --------------------------------------------------------------------------
# HTTP 层：权限边界
# --------------------------------------------------------------------------


def test_non_admin_gets_403(client):
    """普通用户调用自检 → 403（不是 404：后台路径本身是公开的）"""
    response = client.post("/api/v1/admin/diagnostics/proxy")

    assert response.status_code == 403
    assert response.json()["code"] == "ADMIN_REQUIRED"


def test_anonymous_gets_401(anonymous_client):
    """未登录 → 401"""
    response = anonymous_client.post("/api/v1/admin/diagnostics/proxy")

    assert response.status_code == 401


def test_admin_can_run_diagnostic(client, as_admin, monkeypatch):
    """管理员 → 200，响应字段与契约一致"""
    from src.api.routes import admin as admin_routes

    monkeypatch.setattr(
        admin_routes,
        "run_proxy_diagnostic",
        lambda triggered_by="": {
            "checked_at": datetime.now(timezone.utc),
            "environment": "container",
            "probe_host": CONTAINER_HOST,
            "local_host": None,
            "configured": "http://host.docker.internal:65533",
            "configured_source": "环境变量 HTTPS_PROXY",
            "configured_port": 65533,
            "status": diag.STATUS_OK,
            "status_label": diag.STATUS_LABELS[diag.STATUS_OK],
            "elapsed_ms": 700,
            "candidates": [
                {
                    "port": 65533,
                    "ok": True,
                    "local_ok": None,
                    "elapsed_ms": 690,
                    "detail": "HTTP 200 · 5.7 KB",
                    "current": True,
                }
            ],
            "skipped_loopback": 0,
            "suggested_port": None,
            "suggested_url": None,
            "advice": ["采集链路应当正常，不需要改配置。"],
        },
    )

    response = client.post("/api/v1/admin/diagnostics/proxy")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["candidates"][0]["port"] == 65533


def test_history_endpoint_requires_admin(client, as_admin, monkeypatch):
    """历史读接口同样是管理员专属"""
    from src.api.routes import admin as admin_routes

    monkeypatch.setattr(admin_routes, "read_history", lambda limit=10: [])

    response = client.get("/api/v1/admin/diagnostics/proxy/history?limit=5")

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 0
    assert body["items"] == []
    # 路径要回传给前端，管理员据此去翻原始文件
    assert body["file"].endswith("proxy-diagnostics.jsonl")


def test_history_endpoint_skips_invalid_rows(client, as_admin, monkeypatch):
    """历史里混入无法解析的字段时不整体 500，坏行跳过"""
    from src.api.routes import admin as admin_routes

    monkeypatch.setattr(
        admin_routes,
        "read_history",
        lambda limit=10: [
            {"checked_at": "2026-01-02T00:00:00+00:00", "status": "ok", "elapsed_ms": 12},
            {"status": "ok"},  # 缺 checked_at
        ],
    )

    response = client.get("/api/v1/admin/diagnostics/proxy/history")

    assert response.status_code == 200
    assert response.json()["count"] == 1
