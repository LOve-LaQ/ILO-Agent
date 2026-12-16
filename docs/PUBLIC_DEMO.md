# 面试官演示：用 Cloudflare 隧道开一个固定公网链接

把本机网站通过 Cloudflare **命名隧道**暴露成一个固定域名，对方点链接就能访问。不用部署服务器、不用备案、不用买证书。

> 与 [内网部署](INTRANET_DEPLOY.md) 的区别：内网部署解决"内网里的人怎么访问"；本文解决"外网面试官怎么访问你本机的网站"。

**固定地址**：<https://iloknowledge.cn>（根域） / <https://demo.iloknowledge.cn>（子域）

两个地址指向同一个应用，随便发哪个。根域更短、更像正经产品；子域留着不冲突。
注意两者的登录态不互通（不同站点，Cookie 各自独立）。

现状（已配置完成）：域名托管在 Cloudflare、隧道 `ilo` 已建并挂了两个 hostname、开机自启已注册、前端和 API 同源、`FRONTEND_BASE_URL` 指向根域、演示账号已建好、验证码已关闭。**日常演示只需要预热 + 发链接**，见 §3。

---

## 0. 链路长什么样

```
面试官浏览器 ──https://demo.iloknowledge.cn──> Cloudflare 边缘
                                             └─加密隧道─> cloudflared（本机进程）─> localhost:8000（前端 + API）
```

三个关键点：

- **只暴露一个端口**：8000 同源提供前端与 API，登录 Cookie 不跨站。
- **别把 5173 也开隧道**：两个域名会变成跨站，Cookie 发不出去，面试官一刷新就掉登录。
- **隧道由本机主动向外连**：不需要公网 IP，不需要路由器端口映射。

---

## 1. 一次性配置（已完成，换域名时才重做）

### 1.1 域名托管到 Cloudflare

1. 注册商（腾讯云）买域名 → 提交**信息模板实名** → 域名状态变「正常」
   - `.cn` 额外有注册局 CNNIC 的**命名审核**，1~3 工作日，期间不能改 NS
2. Cloudflare → Add a domain → 输入**根域名** → 套餐选 **Free**
3. 回注册商改 DNS 服务器：选「自定义 DNS」，填 CF 给的两条 `*.ns.cloudflare.com`
4. 等 CF 状态 `Pending` → **Active**，验证：

```bash
nslookup -type=ns 你的域名.cn 223.5.5.5
```

返回 `*.ns.cloudflare.com` 才算生效。

> **空 zone 会卡激活**：CF 要求至少一条 DNS 记录才能激活站点。加一条占位
> `A @ 192.0.2.1`（橙云；192.0.2.1 是 RFC 5737 文档专用地址，全球无真实主机），激活后可删。
>
> **别把它留着**：它不会报错，只是把根域指向一个永远不应答的地址。占位记录后来被
> `cloudflared tunnel route dns ilo iloknowledge.cn` 直接替换成隧道 CNAME —— CF 对
> apex CNAME 自动做扁平化，所以根域查出来是 A 记录（CF 的边缘 IP），不是 CNAME。
> 根域因此也能访问应用，比「删掉后空着」更有用。

### 1.2 建隧道：用 CLI，不要走 Zero Trust 面板

Zero Trust 面板建隧道会**强制绑定支付方式**，即使 Free 套餐 $0/月，且银联单标卡填不进去。
CLI 本地配置路线完全不需要任何支付信息。

```powershell
cloudflared tunnel login                            # 弹浏览器 → 选域名 → Authorize，生成 cert.pem
cloudflared tunnel create ilo                       # 记下 UUID 与 credentials 路径
cloudflared tunnel route dns ilo demo.你的域名.cn    # 自动生成橙云 CNAME
```

`C:\Users\<你>\.cloudflared\config.yml`：

```yaml
tunnel: <隧道UUID>
credentials-file: C:\Users\<你>\.cloudflared\<隧道UUID>.json

ingress:
  - hostname: demo.你的域名.cn
    service: http://localhost:8000
  - hostname: 你的域名.cn          # 根域也要能访问就加这条，DNS 用 route dns 建 CNAME
    service: http://localhost:8000
  - service: http_status:404
```

> `cloudflared` 在 Windows 上不自动更新，偶尔手动跑一次 `cloudflared update`。

### 1.3 开机自启：任务计划程序，**不要用 Windows 服务**

`cloudflared service install` 以 LocalSystem 运行，读不到用户目录下的凭证文件，
`Start-Service` 会直接失败（`StartServiceFailed`，无明细）。改用自己的账号跑任务：

```powershell
$action  = New-ScheduledTaskAction -Execute "C:\Users\<你>\cloudflared.exe" -Argument "tunnel run ilo"
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0
Register-ScheduledTask -TaskName "CloudflaredILO" -Action $action -Trigger $trigger -Settings $settings -Force
Start-ScheduledTask -TaskName "CloudflaredILO"
Get-ScheduledTask -TaskName "CloudflaredILO" | Select-Object State    # 要 Running
```

- **不要加 `-RunLevel Highest`**，会索要账户密码；普通权限够用。
- 触发条件是「登录时」，**重启后要登录进桌面它才起**。桌面机足够，服务器才需要服务模式。
- 别用 `schtasks /create`：在 PowerShell 里 `\"` 转义会被吃掉，`/tr` 与引号粘连会报「无效参数」。

---

## 2. 确认网站在跑

```bash
docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build
docker compose ps
```

`--build` 必须带：前端在镜像构建阶段打包，不重建就是旧版本。

全部返回 200 才算就绪：

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/     # 200
curl -s http://127.0.0.1:8000/health                                # 三项 ok
curl -s http://127.0.0.1:8000/api/v1/auth/captcha                    # enabled 必须为 false
```

> **最容易踩的坑**：`python backend/start_dev.py` 起服务时，`backend/.env` 里没有 `SERVE_FRONTEND`，
> 默认 false，**8000 只提供 API**，隧道打开是一坨 JSON `{"detail":"Not Found"}`。
> 对外演示必须走 docker（compose 里已写 `SERVE_FRONTEND: "true"`）。

> **另一个静默坑**：`docker-compose.demo.yml` 的 `FRONTEND_BASE_URL` 必须是真实域名。
> 漏配会落到默认值 `http://127.0.0.1:5173` —— 邮件里「重置密码 / 确认邮箱」的链接
> 会把收件人打回他自己的本机。本地开发看不出来（你本机恰好开着 5173），只有别人点了才发现。
> 改完要 `up -d` 重建容器，`restart` **不会**重读 `environment`。

---

## 3. 发给面试官前自验

用**手机流量**（不是连同一 WiFi）打开 <https://demo.iloknowledge.cn>：

1. 首页能打开，不是空白 / 502
2. 用演示账号登录：`ilo_demo` / `Demo@2026pass`
3. 登录后**刷新页面**仍保持登录（最容易出问题的一步）
4. 点几个功能：发现资讯、搜索仓库、看详情

全部正常再发链接。演示账号共享，别让多人同时登录（会互相踢下线）；面试官自己注册也行，验证码已关。

---

## 4. 演示话术里的可讲点

- **注册即登录**：注册完直接进登录态。
- **分层记忆 + 个性化**：收藏、学习、行为流水压成兴趣画像，影响资讯排序。
- **LLM 讲解 + 溯源**：每条内容有来源、中文摘要、digest。
- **安全设计**：JWT 双 token、refresh 轮换、改密踢会话——演示环境为省事关了验证码，正式版本是开的。
- **成本边界**：「抓取最新」是管理员专属入口（未登录 401 / 普通用户 403），因为一次抓取等于数十次 LLM 摘要。
- **外网链路本身也是可讲点**：固定域名 + 免费 HTTPS + 零公网端口暴露，成本只有一个域名钱。

---

## 5. 常见坑速查

| 现象 | 原因 | 解法 |
|---|---|---|
| 打开 502 | 本机 8000 没起 | `docker compose ... up -d --build` |
| 打开是 JSON 404 | 8000 只有 API | 用 docker 起，别用 `start_dev.py` |
| 1033 / 隧道未连接 | cloudflared 没跑 | `Get-ScheduledTask -TaskName CloudflaredILO \| Select State` |
| 证书错误 | Universal SSL 尚未签发 | 域名 Active 后等 15min~24h，别买证书 |
| 浏览器提示"不安全" | 记录被改成灰云 | CF → DNS 切回橙云（Proxied） |
| 昨天能用今天打不开 | 电脑睡眠 / 关机 | 关睡眠；任务在登录后才启动 |
| 手机能开电脑不能 | 本地 DNS 缓存 | 换网络重试，或把 DNS 改成 `223.5.5.5` |
| 首屏 1~3 秒 | 隧道走美西 lax 节点 | 演示前提前访问预热，静态资源会被 CF 缓存 |

---

## 6. 备选：cpolar

Cloudflare 不可用时兜底。**免费版域名每次重启都变，24 小时有效**，只适合临时应急。

```powershell
cpolar http 8000
```

- cpolar 若被装成开机自启服务，命令会被服务接管，只出状态页不出 Forwarding 行。
  管理员执行 `Stop-Service cpolar` + `Set-Service cpolar -StartupType Manual` 后改前台模式。
- 仍然只开 8000 一条隧道，别开 5173。
- 卡在 `Dial:current try times 0` / `Non-200 response from proxy server: 502`，说明它的接入点
  `cpolard.cpolar.com:4443` 不通，与你的服务无关。先清 `HTTP_PROXY` / `HTTPS_PROXY` 再试，
  仍不通就直接用 Cloudflare，别在 cpolar 上耗时间。

---

## 7. 演示结束

什么都不用关，隧道常驻。要停演示容器（保留数据）：

```bash
docker compose -f docker-compose.yml -f docker-compose.demo.yml down
```

要临时停隧道：

```powershell
Stop-ScheduledTask -TaskName "CloudflaredILO"
```

`docker-compose.demo.yml` 只是覆盖文件，不删也行——只有显式带 `-f` 加载时才生效。
正式上线按 [README](../README.md) 用默认 `docker compose up -d` 启动，防护自动拉满。
