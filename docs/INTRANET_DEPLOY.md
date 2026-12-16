# ILO-Agent 内网部署指南

面向**公司/实验室内网**、不公网备案的场景。单端口同源，对外只有 `8000`，前端 + API + 依赖服务全在 Docker 里。

> 与「内网穿透给外网访问」是两回事：穿透见 [README 内网穿透](../README.md#内网穿透)。本文解决的是「内网里的人怎么访问」。

---

## 0. 先决定：你的内网是哪种

这一步决定后面**唯一的必改配置**，先看表再动手。

| 你的访问方式 | 典型地址 | Cookie Secure | 操作复杂度 |
|---|---|---|---|
| **A. 内网 HTTPS**（有域名/证书，或自签） | `https://ilo.internal:8000` | `true`（默认，不用改） | 中 |
| **B. 内网纯 HTTP + IP** | `http://192.168.1.50:8000` | **必须 `false`**（否则登录即掉） | 低 |
| **C. 内网穿透给外网**（cpolar/frp） | `https://xxx.cpolar.cn` | `true`（默认） | 低，见 README |

**为什么 B 必须改**：单端口同源部署（`SERVE_FRONTEND=true`）被强制视为生产，refresh Cookie 默认带 `Secure`。浏览器在 `http://` 下不发送 Secure Cookie —— 表现是「登录成功、一刷新就掉登录」。这是内网部署最常踩的坑，不是 bug。

---

## 1. 需要什么

### 硬件 / 软件

| 项 | 要求 | 说明 |
|---|---|---|
| Docker | ≥ 24，含 `docker compose` v2 | `docker --version` + `docker compose version` 验证 |
| 内存 | ≥ 4 GB 可用 | 四个容器：api + postgres + redis + qdrant；Qdrant 最吃内存 |
| 磁盘 | ≥ 5 GB | 镜像约 2 GB + 数据卷（Qdrant 向量库会增长） |
| 端口 | 8000 未被占用 | `netstat -ano \| findstr :8000`（Windows） |
| 网络 | 镜像拉取需能访问 Docker Hub | 内网无外网时需提前 `docker save` 离线导入，见 §6 |

### 配置清单（`backend/.env`）

只有 3 项**内网必填**，其余有默认值。从模板复制后改：

```bash
cp backend/.env.example backend/.env
```

| 变量 | 内网怎么填 | 为什么 |
|---|---|---|
| `JWT_SECRET` | `python -c "import secrets;print(secrets.token_urlsafe(48))"` 生成 | 至少 32 字节，不配 token 签不出来 |
| `POSTGRES_PASSWORD` | 强口令 | 项目根 `.env` 也要填**同一个值**（compose 变量插值只读根 `.env`，不读 `backend/.env`） |
| `FRONTEND_BASE_URL` | 场景 A/C 填真实访问地址；场景 B 填 `http://192.168.1.50:8000` | 邮件里的重置/验证链接靠它拼；不能留 `127.0.0.1` |

**两个 `.env` 的分工**（高频混淆点）：

- 项目根 `.env`：只放 `POSTGRES_PASSWORD`，给 `docker compose` 做变量插值。
- `backend/.env`：应用运行配置（密钥、LLM Key、Cookie、验证码等），由 compose 的 `env_file` 注入容器。

---

## 2. 按场景配置 Cookie

### 场景 A / C（HTTPS）— 不用改

`COOKIE_SECURE` 留空或设 `true`，系统按生产自动推导为 `true`。

### 场景 B（纯 HTTP + IP）— 必改两处

`backend/.env`：

```ini
COOKIE_SECURE=false
SECURITY_SELFCHECK_ENABLED=false
```

**为什么还要关自检**：上一轮把配置改成「默认生产 + fail-closed」，生产自检里有一条「显式 `COOKIE_SECURE=false` 拒绝启动」。内网 HTTP 必须显式关 Secure，与自检冲突 —— 只能显式关掉自检。

**代价要说清楚**：关自检 = JWT 长度、验证码凭证、SMTP 完整性、IP 脱敏密钥这些检查全部不再拦截。内网可信环境下可接受，但**至少手工确认**：

- `JWT_SECRET` 已填且够长（否则登录直接报错）
- `CAPTCHA_PROVIDER=off`（内网通常连不上 VAPTCHA 云端 `v41.vaptcha.com`，只能关）
- `EMAIL_PROVIDER=console`（找回密码邮件只写库不投递；内网用户需管理员手动重置）

> 若内网能出网到 VAPTCHA 且有企业 SMTP，也可保持自检开启，走完整生产配置 —— 那样更安全，只是多配 6 个变量（见 `.env.example`）。

---

## 3. 启动

```bash
# 1) 填好两个 .env（见 §1 §2）

# 2) 一条命令起全套（首次会构建镜像，约 3-8 分钟）
docker compose up -d --build

# 3) 看状态：四个服务都 Up (healthy) 才算起好。
#    api 的 healthcheck 只探「进程能服务」；依赖是否真就绪看第 4 步或 curl /health
#    确认 checks 里 redis / postgres / qdrant 三项都是 ok。
docker compose ps

# 4) 看应用日志（等 10-20s，冷启动要初始化 LLM 客户端）
docker compose logs -f api
```

看到 `[entrypoint] 启动应用` 且无 `RuntimeError` 即成功。entrypoint 会自动等 PostgreSQL 就绪 → 跑 `alembic upgrade head` → 起 uvicorn，**不用手动建表**。

访问 `http://<内网IP>:8000`（或场景 A 的 HTTPS 域名）。

---

## 4. 验证清单

按顺序过一遍，全绿再交付给用户：

```bash
# 1) 健康检查：三依赖都 ok，status=healthy
curl http://<内网IP>:8000/health

# 2) 服务信息（单端口模式下 / 是前端，信息挪到这里）
curl http://<内网IP>:8000/api/v1/info

# 3) 前端页面 200
curl -I http://<内网IP>:8000/

# 4) API 200
curl http://<内网IP>:8000/api/v1/discover/news?limit=2

# 5) 登录链路（最关键）：浏览器实测
#    注册 → 登录 → 刷新页面 → 仍然登录 → 进会话
#    场景 B 若刷新掉登录 = Cookie Secure 没关干净，回 §2
```

`/health` 返回示例（Qdrant/Redis/Postgres 都应 `ok` 或 `not_configured`）：

```json
{"status":"healthy","service":"ILO-Agent Demo","checks":{"redis":"ok","postgres":"ok","qdrant":"ok"}}
```

手机连同一 WiFi 用内网 IP 打开再测一遍 —— 手机浏览器对 Cookie 更严格，能过就稳了。

---

## 5. 日常运维

```bash
# 重启 / 停止 / 彻底删除（含数据卷，谨慎）
docker compose restart
docker compose down              # 保留数据卷
docker compose down -v           # 删数据卷 = 清空所有用户和向量，不可逆

# 更新代码后重新构建
git pull && docker compose up -d --build

# 备份三个数据卷
docker run --rm -v ilo-agent-demo_postgres_data:/v -v "$PWD":/b alpine tar czf /b/pg.tgz -C /v .
docker run --rm -v ilo-agent-demo_qdrant_data:/v  -v "$PWD":/b alpine tar czf /b/qdrant.tgz -C /v .
docker run --rm -v ilo-agent-demo_redis_data:/v   -v "$PWD":/b alpine tar czf /b/redis.tgz -C /v .
```

卷名前缀 `ilo-agent-demo` 来自目录名；若项目放在别的目录，用 `docker volume ls` 查实际名字。

**回滚**：代码用 git tag，例如本文改动前的锚点 `backup-20261118-095940`：

```bash
git reset --hard backup-20261118-095940
docker compose up -d --build
```

---

## 6. 内网无外网怎么办

### 拉不到 Docker 镜像

在有外网的机器导出、内网机器导入：

最稳做法：在**外网机把镜像全部构建/拉好，打成 tar**，内网机导入后直接起（不带 `--build`）。

```bash
# ---- 外网机（能连 Docker Hub / npm / pip）----
# 1) 拉三个第三方依赖镜像
docker compose pull postgres redis qdrant
# 2) 构建 api 镜像（内部会跑 npm ci + pip install，这步离线做不了）
docker compose build api
# 3) 全部导出成一个包
docker save $(docker compose config --images | tr '\n' ' ') -o ilo-images.tar
# 4) 把 ilo-images.tar 和整个项目目录（含源码、两个 .env）拷到内网机

# ---- 内网机 ----
docker load -i ilo-images.tar
docker compose up -d          # 注意：不要加 --build，否则会尝试联网装依赖
```

`npm ci` / `pip install` 只发生在构建阶段，所以内网机**绝不能带 `--build`**。后续改代码需重新出包：外网机重建 `ilo-images.tar` 再导入。

### LLM 相关的降级

无外网时 DeepSeek / 通义千问都连不上，应用会降级：

- 中文摘要：AI 不可用时回退规则生成，页面仍可用但质量下降
- 向量化：embedding 失败用占位向量 → 个性化排序退化为近似随机（`interest_profile` 指纹取不到 API Key 时不构建画像，直接回退随机抽样）
- 这就是内网版「能用但不聪明」，不影响注册/登录/浏览主链路

---

## 7. 常见坑速查

| 现象 | 原因 | 解法 |
|---|---|---|
| 登录成功、刷新掉登录 | 场景 B 没关 Cookie Secure | `COOKIE_SECURE=false` + `SECURITY_SELFCHECK_ENABLED=false`，重启 |
| 启动报 `[安全自检] ... 拒绝启动` | 生产缺配置 | 场景 B 关自检；场景 A/C 按报错逐项补（一次列全） |
| `/health` 报 degraded | 某依赖没 healthy | `docker compose logs <服务名>` 查；Qdrant 版本必须 `v1.19.1` |
| `Can't handle RDB format version 15` | 旧 Redis 8 卷不兼容 `redis:7` | `docker compose down -v` 后重建（Redis 只存 1h 缓存，无持久数据） |
| Qdrant 启动 panic `InRamMmap` | 镜像版本回退到 ≤1.15 | 改回 `qdrant/qdrant:v1.19.1` |
| 构建报 `HTTPS proxy ... refused` | Docker daemon 配了失效代理 | Docker Desktop 里改代理或配国内镜像源 |
| 限流全站共用一个桶 | 反代/隧道的 XFF 被忽略 | 把反代 IP 加进 `TRUSTED_PROXY_IPS`（compose 已放行 Docker 网桥 `172.16.0.0/12`） |
| `POSTGRES_PASSWORD` 未设置拒绝启动 | 项目根 `.env` 缺这项 | 根 `.env` 和 `backend/.env` 填同一个值 |

---

## 8. 一页速查（场景 B 最小可用配置）

```bash
# 项目根 .env
POSTGRES_PASSWORD=<强口令>

# backend/.env 关键项
JWT_SECRET=<48字节随机串>
POSTGRES_PASSWORD=<同上>
FRONTEND_BASE_URL=http://192.168.1.50:8000
COOKIE_SECURE=false
SECURITY_SELFCHECK_ENABLED=false
CAPTCHA_PROVIDER=off
EMAIL_PROVIDER=console

# 启动
docker compose up -d --build
curl http://192.168.1.50:8000/health
```

浏览器打开 `http://192.168.1.50:8000` → 注册 → 登录 → 刷新不掉线 → 完成。
