# xLumi Notify

个人实时工作通知服务：把生产事件统一送达同一钉钉会话，在 Windows、Android、iPhone 可见。首版基于 Python 3 标准库 + SQLite（零第三方运行时依赖，内存约 20MB），无 UI、无 Redis。

## 已实现能力（首版）

1. **GitHub 生产站部署 (`POST /webhooks/github`)**
   - 校验 `X-Hub-Signature-256`（HMAC-SHA256 常量时间比较）。
   - 仅处理 `workflow_run.completed`，按 `config/sources.json` 白名单过滤生产仓库、对应分支（`main` / `master`）及 `.github/workflows/deploy.yml`。
   - 部署成功和失败均生成带可点击链接（站点链接 + 双端分流 Actions 运行记录，移动端支持 `/r/<token>` 原生详情页）的钉钉卡片/Markdown 消息。
   - 幂等键为 `workflow_run:<repo>:<run_id>:attempt:<run_attempt>`：GitHub 重送自动去重，同一 run 的新 attempt（手动重跑）正常触发。
   - tag 触发的部署 run 在载荷里 `head_branch` 为空，按 `tag` 归档出卡，不因分支比对被丢弃。
2. **Windows → LumiNAS 备份与服务心跳监控 (`POST /api/v1/events` + 独立看门狗)**
   - Restic 保存快照后上报 `backup.succeeded`，出错上报 `backup.failed`；仓库内提供现成脚本 [scripts/report-backup-event.ps1](scripts/report-backup-event.ps1)（不持有钉钉凭据）。
   - 看门狗独立运行在服务端，状态持久化到 SQLite：
     - 新上线处于 `initializing` 启动宽限期（默认 42h），避免无历史记录误报。
     - 正常心跳与关机后在宽限窗口内（默认 `24h + 18h = 42h`）完成的登录补跑静默更新，不逐条推。
     - 脚本未启动导致逾期或脚本显式报错时仅在异常入口告警一次；首次恢复发一条恢复消息（注明仅确认最新快照写入，不含恢复演练校验）；服务重启保留状态不重复告警。
3. **自有项目统一事件接口 (`POST /api/v1/events`)**
   - 来源使用 `Authorization: Bearer <token>` 或 `X-Source-Token` 认证，按 `allowed_event_types` / `allowed_monitors` 隔离权限，业务项目不接触钉钉凭据。
   - 严格拒绝携带 `body`、`raw_log`、`otp`、`password`、`cookie` 等敏感字段或超大请求体（64KB 上限）。
   - DSM 这类只能发自己模板体的来源走 `POST /api/v1/dsm`：JSON 与纯文本都收，按告警正文哈希去重，出 `service.dsm_alert` 卡片（`{"text":"@@TEXT@@"}` 即 DSM 自定义 Webhook 的默认主体）。
   - new-api 类中转站（如 routek.ai）的额度提醒走 `POST /api/v1/newapi/<source_id>`：鉴权用站点自己的 Webhook Secret 验 `X-Webhook-Signature`（hex HMAC-SHA256，Worker 模式另带 `Authorization: Bearer <secret>`），密钥不进 URL；只认 `quota_exceed`，出 `service.balance_low` 橙卡（站点 / 余额 / 类型 / 时间 + 去充值按钮），按 `source_id + 类型` 30 分钟冷却去重，`values` 缺失或旧版 `{{value}}` 残留时从 `content` 兜底。
4. **先持久化再投递与钉钉适配**
   - 所有事件与渲染后的钉钉报文先写入 SQLite WAL（仅保留 `events`、`deliveries`、`delivery_attempts`、`monitors`、`card_states` 运维高频状态），再由后台 worker 按 18 条/分钟滑窗限流投递。
   - 区分可重试错误（网络异常、HTTP 5xx/429、钉钉 `errcode` `130101`/`-1`/`88`）与永久业务错误（如 `310000` 签名/关键词不匹配、`300001` token 无效）。
   - 支持普通消息与故障 `@` 区分（`DINGTALK_AT_ON_ERROR=none|all|mobiles|user_ids`），成功与恢复始终为普通消息。
5. **Lumi 单聊机器人（零依赖 Stream 长连接）**
   - 通过 `/v1.0/gateway/connections/open` 维持原生 WebSocket 长连接，无需额外公网回调入口即可在钉钉单聊对话。
   - 接入 OpenAI 兼容模型与工具调用：本地直读 SQLite 查询运维与监控状态，云端复用 `DINGTALK_APP_KEY`/`SECRET` 直调钉钉 AI 表格（项目清单读写）与钉钉待办（查询/创建/完成）。
6. **通知类型注册表与主动探活**
   - `dingtalk.py` 的 `TYPE_STYLES` 按事件类型最长前缀匹配出整套卡片版式：`deploy.*`、`monitor.*`、`backup.*`、`heartbeat.*`、`service.*`（含 `service.cert_expiring`）、`task.*`、`review.pending`、`app.notice` 各有专属配色、图标、四格字段与按钮；未登记的类型按 `severity` 兜底，兜底也不再拿原始 `event_type` 字符串充当字段值。
   - 心跳成功默认静默；`alert_on_success`（或全局 `XLUMI_NOTIFY_ALERT_ON_SUCCESS`）打开后每次成功出绿卡。
   - `kind: "probe"` 的 monitor 主动 GET 白名单地址并按 `probe_interval_seconds` 节流：连续失败达 `failure_threshold` 才报 `service.down`，恢复报 `service.up`，证书剩余 ≤ `cert_expiry_days` 报 `service.cert_expiring`（stdlib `ssl` 读 `notAfter`）。
7. **ECS 备份与证书到期**
   - [scripts/report-ecs-backup.sh](scripts/report-ecs-backup.sh) 通用上报器（`--best-effort` 时上报失败不影响备份本身），配套 [scripts/xlumi-pg-backup.sh](scripts/xlumi-pg-backup.sh)（PG 仍以 `postgres` 身份 dump，失败删半成品）与 [scripts/lumine-sqlite-backup](scripts/lumine-sqlite-backup)（修掉 `.backup` 失败被吞、进而产出 0 字节「成功」备份的缺陷）。
   - [scripts/check-tls-expiry.py](scripts/check-tls-expiry.py) 每日检查白名单域名证书，剩余 ≤14 天推 `service.cert_expiring`。
   - 业务仓库接入同一组变量（`XLUMI_NOTIFY_TOKEN` + `XLUMI_NOTIFY_URL`，缺 token 静默跳过）：ETScaper 报 `task.finished`/`task.failed`（出锁投递），Polumix 报 `review.pending`，xLumi 报 `app.notice`（只发摘要，不含留言正文与联系方式）。

8. **Magpie 网关失败聚合**
   - [xlumi_notify/magpie.py](xlumi_notify/magpie.py) 每 `poll_seconds`（默认 300s）读一次 `/v1/magpie/usage` 的滚动累计量，与上一轮相减得到本窗口增量：取消（`canceled`，典型是 499 主动打断）不计入失败率，增量为负说明滚动窗口滑走旧数据，只重设基线不判定。
   - 失败数 ≥ `min_errors`（默认 20）且失败率 ≥ `error_rate_threshold`（默认 5%）才出一次 `magpie.degraded`（橙卡：失败 / 窗口调用 / 窗口 / 主要来源），持续降级不重复报；回到阈值以下出一次 `magpie.recovered`。
   - 基线与事故标记存在 SQLite `internal_state`，重启不丢窗口；网关侧只要一个能读用量的 caller key（`MAGPIE_USAGE_TOKEN`），没配就整个采集器不启动。

9. **Lumi 查 wb2api 积分与用量（只读）**
   - [xlumi_notify/wb2api.py](xlumi_notify/wb2api.py) 用面板自己的 `api_key`（`Authorization: Bearer`）读四个只读接口：`/panel/api/overview`、`/panel/api/credit_history`、`/panel/api/usage`、`/panel/api/request_metrics`。签到、任务领取、余额刷新、重启一律不碰。
   - 单聊机器人新增工具 `get_wb2api_status`，`scope` 三选一：
     - `credits`（默认）：账号数、总积分与按域拆分、每号余额、最近的到期批次与 `WB2API_EXPIRY_WARN_DAYS` 内到期积分、低于 `WB2API_LOW_CREDIT_THRESHOLD` 的账号、今日消耗/入账（本地时区当日流水）、池健康（healthy/cooling/disabled/paused）与余额快照年龄；`account` 参数可按昵称片段或 uid 前缀只看一个号。
     - `usage`：默认统计本地时区「今日」，给 `hours` 则改为滚动窗口；请求数、失败数与失败率、token（含 prompt/completion/缓存命中率）、积分与每百万 token 单价、平均耗时与 TPS、按模型/账号/域的积分分摊、近 6 个时段与峰值小时。
     - `health`：请求成功率、失败数、近期失败明细、账号池水位、模型锁、代理出口状态与延迟。
   - 每份视图都带一句由代码算好的 `summary`，模型只转述不估数；面板不可达或密钥不匹配时返回 `wb2api_unavailable` 与原因，未配置时返回 `wb2api_not_configured`，不会让机器人拿旧印象报数。
   - 面板响应带 15s 进程内缓存，连续追问不会反复打面板；只读能力，不产生任何推送。

10. **Lumi 操作 wb2api（写接口 + 本地调度表）**
    - [xlumi_notify/wb2api_ops.py](xlumi_notify/wb2api_ops.py) 是薄操作层：面板写接口（签到 / 旅行 / 活跃 / 保活 / 余额刷新 / 任务队列 / 暂停恢复 / 配置保存）都只做成原语，调度与确认策略在这一层。工具为 `operate_wb2api`，`action` 七选一，所有写动作默认 `confirm=false` 只出预检。
    - `automation`：依次触发签到 → 旅行 → 活跃 → 保活 → 成长任务（扫描 + 队列）→ 余额刷新。面板五个批量入口共用一把防重入闸门（409「已有全量任务在执行中」），所以串行跑、遇 409 退避重试到 `WB2API_AUTOMATION_GATE_WAIT_SECONDS`；整轮在后台线程执行，工具立刻返回 job，`automation_status` 随时查每步状态，单步失败只标该步。
    - `pause_account` / `resume_account`：面板的 pause 只关「参与选号」，签到 / 保活 / 余额刷新照常。面板没有「暂停几天」的语义，到期时间存在 SQLite `internal_state`，worker 每 `WB2API_OPS_TICK_SECONDS` 检查一次，到点自动 resume；服务重启不丢。
    - `burn_expiring`：先按到期窗口算要烧的账号（只算 `credits_expiry_buckets` 落在窗口内的剩余积分），再把面板里能动的键往「先烧这些号」调：`prefer_expiring`、按域的 `reserve_credits_by_realm` 压到 `WB2API_BURN_RESERVE_CREDITS`、按域日额度归零、`account_priority.<uid>=1`、有单号日额度覆盖的才清掉。原值（含「原本不存在」）整体快照进 SQLite，到期次日 03:00 自动还原，`revert` 也可手动立刻还原。
    - 阈值只改白名单键（`ALLOWED_CONFIG_PATTERNS`），读-改-写一次完成，面板 `api_key` 参与回写但不进任何返回、日志或模型上下文；改完回读实际值作为 `verified`。到期量低于 `WB2API_BURN_MIN_CREDITS`（默认 50）的号不进先烧层——每天签到攒下的零头也会在几天内到期，全塞进去等于把整个池都变成优先层。
    - 积分按域计费，跨域不能互烧：如果某个域当天 0 请求，`burn_expiring` 会在 plan 里明说「降阈值只保证有该域请求时优先烧这些号」，不假装能烧掉。

11. **Lumi 回答排版（交给模型自己）**
    - wb2api 三份视图都带 `markdown` 字段：手机端 ≤3 列、短行、数字由代码格式化；`operate_wb2api` 的预检与执行回执同样带 `markdown`（暂停/恢复/自动化/还原各有固定版式）。
    - 工具的 markdown 只是素材，随工具结果进模型上下文，由模型自己按用户问题组织语言回答；代码既不事后替换模型正文，也不往上下文里塞场景细则或输出约定，避免限制模型的表达。
    - `normalize_chat_markdown` 只做发布前的通用清洗：压缩连续空行（保留 1 行，表格前仍保证空行）、去掉行尾空格与首尾空行、把大标题压成加粗短句。
    - 机器人 system prompt 只留最核心的角色、硬边界和一句"事实问题先查工具"，其余让模型自己判断。

## 本地快速启动（无需真实密钥）

环境要求：Python 3.10+（无额外依赖）。

```powershell
# 1. 运行零密钥端到端演示（覆盖部署成功/失败/重送/重跑、备份宽限/漏跑/503重试/重启/恢复、统一事件接口）
python -m xlumi_notify demo

# 2. 运行全部单元测试
python -m unittest discover -s tests -v

# 3. 启动本地常驻开发服务（mock 钉钉出口，输出写入 data/dev-mock-dingtalk.jsonl）
python -m xlumi_notify serve --dev
```

`serve --dev` 默认监听 `http://127.0.0.1:8787`，可用如下命令实测接口：

```powershell
# 健康检查
Invoke-RestMethod http://127.0.0.1:8787/healthz

# 用自带脚本上报一次本地模拟备份心跳（无需改真实备份任务）
.\scripts\report-backup-event.ps1 `
  -Endpoint http://127.0.0.1:8787 `
  -Token dev-token-windows-backup `
  -Status succeeded `
  -Summary "snapshot local001 saved" `
  -SnapshotId local001
```

## 钉钉机器人选型说明

- **企业内部应用机器人单聊（`DINGTALK_MODE=app_oto`，个人首选，无需建群）**：通过 `/v1.0/oauth2/accessToken` 缓存凭证，调 `/v1.0/robot/oToMessages/batchSend` 以 `sampleMarkdown` 直接私聊推送给你本人；不占群聊位置，不受自定义机器人下线影响，自动处理 token 401 刷新、`flowControlledStaffIdList` 限流退避与 `invalidStaffIdList` 永久失败标记。
- **群自定义机器人（`DINGTALK_MODE=webhook`）**：只需 Webhook URL + 加签密钥（`SEC...`），无 OAuth 刷新；限流 20 条/分钟，返回 HTTP 200 时检查 `errcode == 0`；Markdown 消息使用 `@` 需同时在正文包含 `@手机号/@userId` 或设 `isAtAll`。

## 通知纪律

1. 三端（Windows / Android / iPhone）验通前不关闭任何现有邮件通知。
2. 验通后也不关闭 PR / 安全 / 验证码邮件。
3. GitHub 通知与邮件全部保留，不镜像整表到钉钉。
4. 备份「快照成功」不等于「验证可恢复」，恢复卡片须注明不含恢复演练校验。
5. 不纳入自动推送：本机 wb2api 调试、私人聊天、所有用户的业务消息；wb2api 的积分与用量只在单聊里按需查询（见上方第 9 条），不主动推。
6. 备案号不硬编码进公开仓库，靠构建/部署环境注入。

## 最小上线步骤（涉及外部动作前先确认）

以下每一步都涉及外部平台、真实群或生产配置，执行前需明确确认；**三端（Windows / Android / iPhone）实测收件前不关闭现有邮件**，验通后也不要顺带关 PR、安全或验证码邮件。

1. **准备配置（不进 Git）**
   - 复制 [config/sources.example.json](config/sources.example.json) 为 `config/sources.json`，补全 `polumix`、`Synconym` 的真实 `site_url`（未填时消息只显示运行记录链接）。
   - 复制 [.env.example](.env.example) 为生产环境文件，生成独立随机密钥填入 `GITHUB_WEBHOOK_SECRET`、`SOURCE_TOKEN_WINDOWS_BACKUP`、`SOURCE_TOKEN_XLUMI_APPS`、`ADMIN_TOKEN`、`NEWAPI_ROUTEK_WEBHOOK_SECRET`。
2. **创建钉钉个人告警群与自定义机器人（需确认）**
   - 安全设置选**加签**，将 Webhook URL 与 `SEC...` 填入生产 env（切勿进代码或聊天记录），将 `DINGTALK_MODE=webhook`。
   - 先发一条模拟测试事件，验证群内收到且区分普通消息与 `@`，并在 Windows、Android、iPhone 三端核对弹窗与免打扰设置。
3. **部署服务到独立于 Windows 的宿主机（ECS / Docker，需确认）**
   - 可用 [deploy/Dockerfile](deploy/Dockerfile) 或 [deploy/xlumi-notify.service](deploy/xlumi-notify.service) 启动，持久化 `/data` 或 `/var/lib/xlumi-notify` 下的 SQLite 文件。
   - Nginx 仅反代 `POST /webhooks/github` 与 `POST /api/v1/events`（可按需加 HTTPS、IP/TLS 限制），不暴露未认证的状态接口。
   - 先执行 `python -m xlumi_notify check-config` 验证配置完整。
4. **创建并安装单一 GitHub App（需确认）**
   - Webhook URL 指向 `https://<your-notify-host>/webhooks/github`，填入相同 `GITHUB_WEBHOOK_SECRET`。
   - 权限仅需 `Actions: Read-only`（接收 `workflow_run` 事件），安装到 `Lu-Mine` 下的 5 个目标仓库即可，不修改五份 `.github/workflows/deploy.yml`。
5. **接入 Windows → LumiNAS 备份上报（需确认）**
   - 在 Windows 用户环境变量或私密配置中设置 `XLUMI_NOTIFY_URL` 与 `XLUMI_NOTIFY_BACKUP_TOKEN`。
   - 在 `.restic/backup-projects.ps1` 保存快照后与 catch 分支末尾调用 `report-backup-event.ps1 -BestEffort`（上报失败不影响备份本身）。
