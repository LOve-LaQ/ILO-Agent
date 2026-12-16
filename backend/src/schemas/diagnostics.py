# Diagnostics Schemas - 运行环境自检契约
"""管理端「代理是否可用」自检的对外契约。

【为什么 status 用 str 而不是 Literal】合法状态集合与文案的唯一真相源在
`services/diagnostics.py`（STATUS_* / STATUS_LABELS）。schema 里再写一遍
Literal，等于把同一份名单维护两次，将来加一个 `degraded` 就会在 422 层
报一句 pydantic 的原始文案，而不是我们设计好的提示。
"""

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field


class ProxyCandidate(BaseModel):
    """一个被探测过的端口"""

    port: int
    ok: bool = Field(..., description="容器视角是否可用（已过复验）—— 线上链路以它为准")
    local_ok: Optional[bool] = Field(
        None,
        description="本机视角是否可用；容器内探测时无此概念，为 null",
    )
    elapsed_ms: int = Field(..., description="单次探测耗时（毫秒）")
    detail: str = Field("", description="成功时是响应大小，失败时是错误类型")
    current: bool = Field(False, description="是否是 .env 当前配置的那个端口")


class ProxyDiagnosticResponse(BaseModel):
    """POST /admin/diagnostics/proxy 响应

    判定口径（status）：
    - ok             当前配置在容器视角可用
    - misconfigured  当前配置不可用，但扫到了容器可用的替代端口
    - loopback_only  代理只监听回环：本机能连、容器连不上（需开 Allow LAN）
    - unreachable    两个视角都取不到 README
    - unconfigured   压根没配置代理
    """

    checked_at: datetime
    environment: str = Field(..., description="container | host：探测发生在哪一侧")
    probe_host: str = Field(..., description="容器视角的探测地址（宿主机局域网地址）")
    local_host: Optional[str] = Field(
        None, description="本机视角的探测地址；容器内为 null"
    )
    configured: Optional[str] = Field(None, description="当前生效的代理地址（已脱敏）")
    configured_source: str = Field("", description="配置来自哪个环境变量或哪个文件")
    configured_port: Optional[int] = None
    status: str
    status_label: str = Field(..., description="状态的中文说明，可直接展示")
    elapsed_ms: int = Field(..., description="整次自检耗时（毫秒）")
    candidates: List[ProxyCandidate] = Field(default_factory=list, description="可用的排在前面")
    skipped_loopback: int = Field(
        0, description="监听中只绑回环的端口数（容器访问不到，仅作说明）"
    )
    suggested_port: Optional[int] = Field(None, description="建议改用的端口，无可用端口时为 null")
    suggested_url: Optional[str] = Field(None, description="建议写回 .env 的完整地址")
    advice: List[str] = Field(default_factory=list, description="下一步动作，逐条可直接执行")


class ProxyHistoryItem(BaseModel):
    """一次历史自检记录（logs/proxy-diagnostics.jsonl 的一行）"""

    # 历史文件可能被手工编辑过，宽容一点：多出来的字段忽略，缺的可选字段留空
    model_config = ConfigDict(extra="ignore")

    checked_at: datetime
    environment: str = ""
    status: str = ""
    status_label: str = ""
    configured_port: Optional[int] = None
    suggested_port: Optional[int] = None
    elapsed_ms: int = 0
    triggered_by: str = Field("", description="触发者的用户 id")


class ProxyHistoryListResponse(BaseModel):
    """GET /admin/diagnostics/proxy/history 响应（最新在前）"""

    items: List[ProxyHistoryItem]
    count: int
    file: str = Field("", description="历史文件路径，便于管理员直接去翻原始记录")
