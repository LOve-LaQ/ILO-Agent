# Core Configuration Module
"""
ILO-Agent Demo 核心配置
- 环境变量管理
- 日志系统初始化
"""

import os
import sys
from pathlib import Path
from typing import Optional

from pydantic_settings import BaseSettings
from loguru import logger

from src.core.context import get_request_id

# 全部路径锚定到 backend 目录，而非当前工作目录：
# 否则 `python backend/start_dev.py` / `python backend/src/api/main.py` 从项目根运行时，
# .env 会读不到（DATABASE_URL / JWT_SECRET 全空，认证静默失效），logs 也会落到项目根。
BACKEND_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = BACKEND_ROOT / ".env"
LOG_DIR = BACKEND_ROOT / "logs"


class Settings(BaseSettings):
    """应用配置项"""
    
    # API Keys
    # Optional - use DEEPSEEK_API_KEY in state_machine instead
    openai_api_key: str = ""
    redis_url: str = "redis://127.0.0.1:6379/0"
    qdrant_url: str = "http://127.0.0.1:6333"
    mem0_api_key: str = ""

    # GitHub（「学习先读原文」要抓仓库 README）
    # 匿名调用 GitHub API 只有 60 次/小时，预取 README 会迅速耗尽；配 token 后可到 5000/h。
    # 留空则自动降级到 raw CDN（不占 API 配额，但拿不到 blob sha）。
    github_token: str = ""
    
    # Application
    log_level: str = "INFO"
    environment: str = "development"

    # CORS 允许的来源（逗号分隔的白名单）。
    # 【为什么不给 "*"】allow_origins=["*"] 与 allow_credentials=True 同时开启是明确的
    # 纵深防御破口：浏览器规范虽然不会让该组合真正放行，但配置本身已失去意义。
    # 留空时回退到 frontend_base_url（开发期 vite proxy 走同源，本不需要跨域）。
    cors_allow_origins: str = ""

    # Database（阶段 2 用户体系 / 阶段 3 可追溯链路）
    # 形如 postgresql+psycopg2://<user>:<pwd>@127.0.0.1:5432/ilo_agent
    # 故意不给默认值：未配置时 core/db.py 会抛出可操作的错误，而不是静默连错库。
    database_url: str = ""
    db_echo: bool = False

    # Auth / JWT（阶段 2 权限边界）
    # jwt_secret 必须 >= 32 字节（PyJWT 对 HS256 有最短长度告警）
    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"

    # 管理员白名单（阶段 6）：逗号分隔的邮箱，命中即视为 admin（见 core/roles.py）。
    # 这是「部署者意志」的兜底通道 —— 万一管理员误把自己的角色改掉、或角色列被
    # 批量重置，配置里这个人依然能进后台把权限改回来。没有这条通道，一次误操作
    # 就会把管理入口永久锁死。
    admin_emails: str = ""
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 14
    refresh_cookie_name: str = "ilo_refresh"
    # None = 未显式配置 → 按环境自动推导（生产 True / 开发 False）。
    # 显式 true/false 仍可覆盖，用于「本地 HTTPS 调试」或「HTTP 内网演示」这类例外。
    # 只看 cookie_secure 布尔值无法区分「没配」与「显式 false」，故类型必须为 Optional。
    cookie_secure: Optional[bool] = None
    cookie_domain: str = ""

    # 生产模式判定：显式开发值，且**未开启单端口部署**时才是开发。
    # 【为什么反转默认值】旧实现是 `env in ("production","prod")` 才算生产 —— 忘了配
    # 环境变量就静默当开发，整套 fail-closed 自检全部失效。现在两条独立信号任一命中
    # 即按生产：(1) ENVIRONMENT 不是开发白名单值（空 / 拼错 / 大小写异常都算生产）；
    # (2) SERVE_FRONTEND=true —— 单端口同源只在真正部署时开启，就算 ENVIRONMENT
    # 忘了改成 production，部署形态本身也会把自检拉满。
    @property
    def is_development(self) -> bool:
        explicit_dev = (self.environment or "").strip().lower() in (
            "development", "dev", "local", "test", "testing"
        )
        return explicit_dev and not self.serve_frontend

    @property
    def is_production(self) -> bool:
        return not self.is_development

    @property
    def effective_cookie_secure(self) -> bool:
        """refresh Cookie 的 Secure 位：显式配置优先，否则按环境推导。

        生产默认 True —— 上线若是 HTTPS 却忘配，旧实现会静默下发无 Secure 的长效
        refresh cookie。开发默认 False，否则本地 http://127.0.0.1 根本收不到 cookie。
        """
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.is_production

    # 入口加固（阶段 5）：限流与登录失败锁定
    # 限额配 0 或负数表示「该规则不生效」，便于排查时临时放行
    #
    # 可信代理白名单（逗号分隔 IP）：只有直连方在名单里才采信 X-Forwarded-For。
    # 不设防的后果是实测过的 —— 同一个 IP 发第二个请求带一个不同的 XFF，
    # 就拿到全新的限流桶，任何配额都能无限绕过。默认只信本机：cpolar / cloudflared
    # 隧道客户端与 vite proxy 都跑在本机，注入的 XFF 才是真实来源；若服务在容器里、
    # 前面还挂了 nginx，需要把那一跳的地址/网段加进来（如 172.18.0.2 或 172.16.0.0/12）。
    # 支持单个 IP 与 CIDR，无效条目会被跳过。
    trusted_proxy_ips: str = "127.0.0.1,::1"
    rate_limit_enabled: bool = True
    register_rate_limit_per_hour: int = 5
    login_rate_limit_ip_per_15min: int = 20
    login_rate_limit_account_per_15min: int = 10
    refresh_rate_limit_per_hour: int = 60
    forgot_rate_limit_per_hour: int = 5
    forgot_email_rate_limit_per_hour: int = 3
    captcha_rate_limit_per_hour: int = 30
    # 确认邮件重发：注册后提示「邮箱未验证」时用户容易反复点重发，
    # 需要压住，否则等于给 SMTP 配额开了一个自助消耗口
    email_resend_rate_limit_per_hour: int = 3
    # 手动抓取（/discover/refresh*）：每次都会打外部 API + 付 LLM 摘要成本，
    # 且匿名可触发 —— 必须限流，否则等于给成本开了一个公开的放大口
    discover_refresh_rate_limit_per_hour: int = 20
    # 原文按需补抓（/discover/cards/{id}/content）：匿名可触发一次外部抓取并回写
    card_content_rate_limit_per_hour: int = 60
    # 中文导读（/discover/cards/{id}/digest）：每次未命中缓存都要真实调用 LLM 读
    # README 并生成导读，是明确的付费放大面 —— 配额比原文接口更紧
    card_digest_rate_limit_per_hour: int = 30
    # 重置密码：独立的 IP 维度配额，不与 captcha 校验共用一个桶（否则互相抢占）
    password_reset_rate_limit_per_hour: int = 10
    # 学习问答（/learning/chat）：每轮都真实调用 LLM，是成本最高的常规接口
    learning_chat_rate_limit_per_hour: int = 60
    # 首屏资讯（/discover/news）：本身是廉价读，但登录用户会走一次向量检索 +
    # 全量候选排序；不给额度就留下一个可脚本化放大的读口（每刷一次都扫全库）
    news_rate_limit_per_hour: int = 600
    # GitHub 榜单（/discover/rankings）：默认命中缓存几乎零成本，但缓存穿透时
    # 每次都要打一次 GitHub Search API。Search API 认证后限额是 30 次/分钟，
    # 必须有一个按 IP 的兜底配额，否则一个脚本就能把配额刷光、全站榜单一起降级
    ranking_rate_limit_per_hour: int = 240
    # 榜单新鲜缓存时长：GitHub 侧的 star 数变化本身就是分钟级噪声，
    # 30 分钟足够「看起来是实时的」，又能把 API 调用压到个位数
    ranking_cache_ttl_seconds: int = 1800
    # 过期缓存保留时长：GitHub 不可达（限流 / 5xx / 断网）时靠它兜底，
    # 宁可展示一份 6 小时前的榜单，也比整页「暂无数据」有用
    ranking_stale_ttl_seconds: int = 21600

    # GitHub Trending 官方日榜快照（/discover/rankings/trending）：
    # 每天抓一次页面存库，读取只查本地表、零外部请求。默认 UTC 00:20 抓
    # （换榜在 UTC 0 点附近，留 20 分钟缓冲），当天缺数据时每 retry 秒重试一次。
    trending_enabled: bool = True
    trending_cron_hour: int = 0
    trending_cron_minute: int = 20
    trending_retry_seconds: int = 1800
    trending_shutdown_timeout_seconds: float = 5.0

    # 仓库搜索（/discover/search）
    # 配额是有硬上限的：GitHub Search API 未认证只有 10 次/分钟、认证 30 次/分钟
    # （比普通 API 的 60 次/小时还紧）。所以这里和榜单的策略不同 —— 榜单是「预置
    # 24 个缓存键」，搜索的键由用户输入决定，只能靠「短键 + 较长 TTL + 严格限流」
    # 三条一起兜：缓存 15 分钟，并按 IP 限制每小时请求数。
    # 前端也因此不做输入即搜（as-you-type）：每敲一个字打一次 API，10 次/分钟的
    # 配额在一句话之内就烧完了，全站搜索会一起降级。
    search_rate_limit_per_hour: int = 120
    search_cache_ttl_seconds: int = 900
    search_stale_ttl_seconds: int = 3600

    # 相似仓库（/discover/cards/{id}/similar）
    # 纯读 Qdrant（一次 HNSW 检索，毫秒级），但 card_id 是路径参数、可任意枚举，
    # 不限流就等于提供一个「把全库向量挨个查一遍」的免费爬口。
    similar_rate_limit_per_hour: int = 600
    # 相似度下限：余弦低于这个值的结果和源卡片基本无关，宁可整块不显示。
    #
    # 这个值不是拍脑袋定的，是拿库里 32 张真实卡片（8 个方向 × 4）重新 embedding
    # 后实测出来的（text-embedding-v3，1536 维，共 496 个配对）：
    #   同方向配对：中位数 0.31，p90 0.47，p99 0.76
    #   跨方向配对：中位数 0.22，p90 0.36，p99 0.49
    # 取 0.50 意味着**过滤掉 99% 的跨方向配对**，同时放行真正同语义的那一小撮。
    # （原本想取 0.45，但实测跨方向 p99 就有 0.49，那等于让噪声全进。）
    similar_min_score: float = 0.50
    # 召回后参与的候选数：多取一些再按阈值与共享概念重排，避免刚好取满 limit
    # 却混进一堆跨方向的条目
    similar_recall_multiplier: int = 4
    # 撤销注销（/auth/account/delete/cancel）：未登录可调且要校验密码，
    # 不设防就会变成绕开登录锁定的口令爆破旁路
    account_cancel_rate_limit_per_hour: int = 10
    login_max_failures: int = 5
    login_lockout_minutes: int = 15

    # 人机校验（阶段 5）：VAPTCHA V4
    # provider 配 off 只允许在非生产环境，生产用 off 会在启动时直接报错
    captcha_provider: str = "vaptcha"
    vaptcha_vid: str = ""
    # 控制台里的 VKEY（保密，仅服务端使用；提交给 official 校验接口时字段名为 vkey）
    vaptcha_key: str = ""
    vaptcha_verify_url: str = "https://v41.vaptcha.com/api/verify"
    # 旧字段：VAPTCHA V4 已不再返回 score，当前不参与判定，仅为兼容旧配置保留
    vaptcha_min_score: int = 0

    # 会话（阶段 5）：refresh 轮换遇到「同一旧 token 被并发使用」时的宽限窗口。
    # 多标签页共享同一个 refresh Cookie，几乎同时刷新时会各带旧 token 发一次请求，
    # 没有宽限窗就会把正常并发误判成 token 盗用并踢掉所有会话。
    session_rotate_grace_seconds: int = 30

    # 邮件发信（阶段 5）
    # console 把邮件写进日志并落 email_outbox，仅限开发环境
    email_provider: str = "console"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_tls: bool = True
    frontend_base_url: str = "http://127.0.0.1:5173"

    # 单端口同源部署（演示 / 内网穿透）
    # 开启后由后端直接托管前端构建产物，整个站点只有一个对外端口：
    #   - 反代 / 隧道只需映射 8000，不需要再起 nginx 或第二条隧道
    #   - 前端与 API 同源，CORS 与 refresh cookie 的 SameSite 约束天然满足
    # 未开启时保持开发姿势（vite:5173 + 后端:8000 双端口）。
    serve_frontend: bool = False
    # dist 目录；留空默认取 BACKEND_ROOT/../frontend/dist
    frontend_dist: str = ""

    password_reset_expire_minutes: int = 30
    # 邮箱确认链接有效期。做得比重置密码长得多：确认邮箱不是安全敏感操作，
    # 只是让用户有机会发现「邮箱填错了」，有效期长些才不会一直提示未验证。
    email_verification_expire_hours: int = 72

    # 账号注销（阶段 5）：冷静期内可撤销，到期执行匿名化
    account_deletion_grace_days: int = 15
    # 数据生命周期清理的定时任务。默认开启，每天跑一次；缺 Redis 时退化为
    # 「每个进程各跑一次」——清理本身幂等（按时间戳筛选 + 匿名化有 deleted_at 哨兵），
    # 多跑不会重复删数据，因此这里也用 fail-open 而非阻断启动。
    cleanup_enabled: bool = True
    cleanup_cron_hour: int = 3
    cleanup_cron_minute: int = 0
    # 关闭时等待清理任务收尾的最长时间（秒）。任务本身是同步 DB IO，
    # 超时就 cancel 掉，避免服务关闭被慢查询拖住。
    cleanup_shutdown_timeout_seconds: float = 5.0
    # 启动期安全自检总开关。生产默认必须开；只在「明确知道这是测试替身」的场景
    # （如单端口静态托管的契约测试、不连真实依赖的 smoke test）才显式关掉。
    security_selfcheck_enabled: bool = True

    # 个人信息保护（阶段 5）
    # IP 落库前用该 secret 做 HMAC；留空则**不记录** IP（宁可不记，也不落明文）
    ip_hash_secret: str = ""
    activity_retention_days: int = 180
    session_retention_days: int = 90
    email_outbox_retention_days: int = 30
    # 过期的密码重置令牌保留 7 天（留一点窗口供排查，之后清掉）
    password_reset_retention_days: int = 7
    # 隐私政策 / 用户协议的版本号；写入 consent_records，改版后据此判断是否需要重新获取同意
    legal_document_version: str = "2026-01"

    # 兴趣向量个性化推送
    # enabled 是总开关：关掉后 /news 直接走原来的随机抽样，不读画像也不做排序
    interest_profile_enabled: bool = True
    # 行为时间衰减半衰期（天）：越久远的行为对画像贡献越小。
    # 取 14 天——技术兴趣的迁移周期大致是「两周换一批关注点」，再长会把旧兴趣拖进来
    interest_profile_half_life_days: int = 14
    # 参与构建画像的候选卡片上限（按信号权重取 top-N）
    # 既是成本闸门（每张要取向量），也避免「早期一次性浏览」长期主导画像
    interest_profile_max_candidates: int = 200
    # 个性化候选池（带向量的卡片集）在本进程内缓存多久（秒）。
    # 一次带向量 scroll 要拉 500×1536 个浮点（本机 ~450ms），而首页只要 3 张卡；
    # 缓存后排序只剩一次矩阵乘。置 0 表示不缓存（每次重新拉，仅排障时用）。
    # 写路径（upsert）会主动作废，TTL 只是绕过写路径时的保险。
    candidate_pool_ttl_seconds: int = 120

    # 检索增强生成（RAG）接进问答
    # 【为什么必须留一个总开关】实测命中率 hit@5 是 77.8%，且**是乐观上界**
    # （评测集是自己读原文出的题）—— 意味着大约每 4~5 个问题就有 1 个正确块
    # 不在候选里。**注入错误的上下文比不注入更糟**：模型会照着错块一本正经地编。
    # 有开关才能做「注入 vs 不注入」的对照，也才能在发现质量下降时一键回退。
    rag_chat_enabled: bool = True
    # 注入提示词的参考资料 token 预算。推导见 rag/chat_context.MAX_CONTEXT_TOKENS：
    # 5 条块约 4,000 字符 ≈ 2,000 token，取 1800 给对话历史和回答留余量。
    rag_chat_context_tokens: int = 1800

    # Agent Configuration
    max_tokens: int = 4096
    num_questions: int = 3

    # 下游 LLM 调用超时（秒）
    # 【为什么必须有】不配时走 openai SDK 默认值（量级为分钟），一次上游挂起就能把
    # async 路由的 worker 占死；超时的意义是「尽快失败并降级」，不是「等到底」。
    # 与 create_llm(max_retries=0) 配套使用 —— SDK 自带重试会把下面这些数字乘出好几倍。
    llm_chat_timeout: float = 50.0      # 对话 / 讲解（用户在等，必须有界）
    llm_summary_timeout: float = 95.0   # 批量摘要（batch_size=20，天然偏长但仍需有界）
    llm_judge_timeout: float = 35.0     # eval 裁判（仅 pytest -m eval 使用）

    # LLM 月度预算（元）：管理后台的成本面板据此给出「还剩几天」与超支提示。
    # 【为什么要有默认值】没有预算金额时，「预测本月 ¥12」只是个数，读者无法判断
    # 该不该紧张。给一个偏紧的默认值（30 元）让预警从第一天就有效；
    # 配 0 表示不设预算，面板只显示花费与预测，不做超支判断。
    llm_monthly_budget_cny: float = 30.0

    # 请求级超时预算（秒）：从入口往下传，约束「这一次请求总共能花多久」。
    # 【为什么需要】每层各拍一个固定值在链路一长就失效：Redis 1s + PG 3s +
    # LLM 50s = 最坏 54s，而且这是没算重试的数字。有预算后重试也受同一约束。
    # 配 0 或负数表示该接口不设预算（便于排查时临时放行）。
    deadline_discover_news_seconds: float = 5.0      # 只读缓存 + 向量排序
    deadline_card_digest_seconds: float = 40.0       # 含一次 LLM 导读生成
    deadline_learning_chat_seconds: float = 60.0     # LLM 50s + 余量
    deadline_learning_session_seconds: float = 15.0  # 只建会话，不该调 LLM
    deadline_learning_response_seconds: float = 60.0  # 含讲解 LLM 调用

    # 下游熔断（超时与韧性）
    # 连续失败达阈值 → 熔断：开放期内不再发起调用，避免每个请求都去撞一次已挂的下游。
    # 【为什么状态放 Redis】多实例部署时进程内变量会让每个实例各自熔断、各自半开，
    # 等于没有熔断 —— 下游已经挂了，实例 B 仍在每个请求上各等一个超时。
    # Redis 不可用时按「不熔断」处理：保护机制自身故障不该阻断主流程。
    # 配 0 或负数表示该下游不熔断，便于排查时临时放行。
    circuit_failure_threshold: int = 5   # 连续失败次数阈值
    circuit_open_seconds: int = 30       # 熔断开放期（秒）；到期进入半开，只放行 1 个探测

    # 各下游单次调用超时（秒）—— 对应任务书 2.1 超时预算表。
    # 【为什么要从字面量提成配置项】散在各模块里的 30 / 20 / 10 无法按环境调整：
    # Redis 挪到同机房可以把 1s 收到 0.3s，外网抓取遇到慢站点又可能要临时放宽。
    # 硬编码等于把「调参」变成「改代码 + 发版」，现场救火时根本来不及。
    redis_socket_timeout: float = 1.0        # connect 与 read 共用（Redis 是热缓存，宁可快速降级）
    db_statement_timeout_ms: int = 3000      # PostgreSQL 语句级上限（真相源，慢了就该报错）
    qdrant_timeout: float = 4.0              # 向量读取
    qdrant_write_timeout: float = 6.0        # 向量写入：写被掐断要重采，比读慢更贵
    qdrant_health_timeout: float = 2.0       # /health 的存活探测，要更快失败
    embedding_timeout: float = 20.0          # 从 30s 收紧
    fetch_timeout: float = 25.0              # 外网抓取，从 30s 收紧
    captcha_timeout: float = 5.0             # 人机校验（保持）
    smtp_timeout: float = 10.0               # 发信（保持）

    # Rate Limiting
    request_rate_limit: int = 100  # requests per minute
    
    class Config:
        env_file = str(ENV_FILE)
        env_file_encoding = "utf-8"
        extra = "ignore"


# 全局配置实例
settings = Settings()


def _patch_record(record: dict) -> None:
    """给每条日志补上 request_id（阶段 3 请求链路可观测）"""
    record["extra"].setdefault("request_id", get_request_id() or "-")


def setup_logger():
    """初始化日志系统"""
    logger.remove()  # 移除默认处理器

    # patcher 是 logger.configure() 的参数，不是 logger.add() 的 ——
    # 传给 add() 会被当成文件 sink 的参数透传给 open()，启动即 TypeError。
    logger.configure(patcher=_patch_record)

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    log_format = (
        "{time:YYYY-MM-DD HH:mm:ss} | {level} | rid={extra[request_id]} | "
        "{name}:{function}:{line} - {message}"
    )

    # 默认 handler 已被 remove，这里显式补回控制台输出：
    # 否则应用日志只落文件，本地开发时控制台是全瞎的。
    logger.add(
        sys.stderr,
        level=settings.log_level,
        format=log_format,
        colorize=True,
    )

    # 保留 30 天而不是 7 天：静默降级类故障（如富化失败）往往几周后才被人发现，
    # 7 天等于「等你想起要查时，证据已经按计划删除了」。
    logger.add(
        LOG_DIR / "app_{time:YYYY-MM-DD_HH-mm-SS}.log",
        rotation="10 MB",
        retention="30 days",
        level=settings.log_level,
        format=log_format,
        encoding="utf-8",  # 日志里有 emoji，Windows 默认 GBK 会编码失败
    )
    
    logger.info(f"🚀 ILO-Agent Demo started in {settings.environment} mode")


__all__ = ["settings", "setup_logger"]
