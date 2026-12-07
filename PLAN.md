# xLumi Notify 后续计划（定稿 v2）

定稿时间：2026-12-07。本文件是唯一行动依据——删掉 SOURCES.md 和 FEASIBILITY 报告后，只看本文件 + README.md 就能走到落地。

已选定：1B（小卡片 + 详情）· 2A（GitHub App 装全部仓库）· 3B（自建 MCP 读出口）· 4（B 类写回也进 MCP）· 5A（删两份文档，但先保本文件可落地）· 6（验证待办——已完成并删除，闭环）。

v2 变更：主线程已完成移动端运行详情页（`/r/<token>`），选项 1B 的「看详情」部分已由该页面实现，不再走回调原地展开；卡片模板已迭代到 6022311。

---

## 一、基线事实（原散落在 SOURCES.md / 报告 / 主线程回执，在此固化）

### 已落地进展（2026-12-07）
- **步骤 0 已完成**：6 条通知纪律已写入 `README.md`，已删除 `SOURCES.md` 和 `FEASIBILITY-truth-and-todo.md`。
- **步骤 1（3B MCP 读出口）与步骤 2（选项 4 项目写回）已完成并发布**：
  - MCP 服务：`mcpId = 11177`，`serverName = xlumi-notify-ops`（「xLumi Notify 运维」），鉴权 `SIGNATURE`（header `X-Admin-Token`），已绑定凭证 `credentialId = 7265001`（`xLumi Notify admin`，来自 ECS `.env`，未落代码/文档）。
  - 线上 4 个已发布工具（`dws mcp published tools 11177` 验通）：`get_notify_status`（`G-ACT-103D1C93D673213F4A32000U`）、`create_project`（`G-ACT-103D1C9C9C6621334FE8000R`）、`list_projects`（`G-ACT-103D1C9CA50D2104FB15000U`）、`update_project_progress`（`G-ACT-103D1C9CAE8721365E58000T`）。
  - 服务端已部署 `projects` 表及 `POST /api/v1/projects`、`GET /api/v1/projects`、`POST /api/v1/projects/{id}/touch`（Nginx 已放行 `^~ /api/v1/projects`）。
- **步骤 3（1B 卡片原地展开回调）已全部完成并上线**：
  - 服务端已部署 `POST /card/callback`（`card_callback.py` + `card_states` 表，验 `x-ddpaas-signature` HMAC-SHA256，按 `outTrackId` 解析 `event_id` 原地切换 `detail_expanded` / `detail_body` / `expand_btn_text`），Nginx 已放行 `= /card/callback`。
  - 已在钉钉注册 `callbackRouteKey = xlumi-notify-card-cb` → `https://n0t1fy.xlumi.cn/card/callback`（`POST /v1.0/card/callbacks/register` 返回 `200 success=true`），实测未签名 `401`、签名后展开/收起均 `200`。
  - 模板侧配对已完成并发布：模板 `3f9d5b11-2018-4b0d-879e-65b6ad392350.schema` 已新增 `detail_expanded` / `detail_body` / `expand_btn_text` 变量、展开详情容器 `node_xlumi_detail_box`（`detail_body` 非空时显示）与回传请求按钮 `node_xlumi_expand_btn`（`actionId = toggle_detail`），线上版本升级至 **6026145**。
  - 卡片图标高清化：全部 48 张 Lucide 静态 PNG 图标（含新增 `btn-expand-light/dark.png`）由 48×48 升级为 192×192 矢量渲染 PNG，`dingtalk.py` 追加 `?v=2` 绕过 Nginx `immutable` 缓存，已部署上线。
- **步骤 4（2A GitHub 全仓授权）已完成**：Installation `189794565` 已改为全仓授权，服务端按 `sources.json` 白名单过滤。
- **单测**：本地全量 `42/42` 通过。

### 服务端
- ECS：`LumineECS`（47.102.223.31，root），代码 `/opt/xlumi-notify`，systemd 服务 `xlumi-notify.service`（~14MB RSS）。
- 配置与密钥：`/var/lib/xlumi-notify/.env`（0600），含 `GITHUB_WEBHOOK_SECRET`、`ADMIN_TOKEN`、`DINGTALK_APP_KEY/SECRET`、`SOURCE_TOKEN_*`、`GITHUB_APP_ID`、`GITHUB_INSTALLATION_ID`、`GITHUB_PRIVATE_KEY_PATH`。GitHub App 私钥 `/var/lib/xlumi-notify/github-app.pem`（0600，deploy:deploy，仅 ECS，未落本机）。来源清单 `/var/lib/xlumi-notify/sources.json`。
- 公网入口：`https://n0t1fy.xlumi.cn`。`GET /api/v1/status` 公网可达，返回 401（需 admin token，header `X-Admin-Token`）。`GET /healthz` 返回 ok。
- Nginx：`/etc/nginx/vhost/custom/xlumi-notify.conf`，新增 `location ^~ /r/` 反代到本服务（移动端详情页）。
- 状态机：`monitors` 表；备份 monitor `windows-luminas-backup`，`expected_interval_seconds=86400`、`grace_seconds=64800`、`startup_grace_seconds=151200`，已 healthy。

### 钉钉出口
- `DINGTALK_MODE=app_oto`，单聊机器人「Lumi」，无群。
- 卡片模板 v5：`3f9d5b11-2018-4b0d-879e-65b6ad392350.schema`，线上版本 **6026145**（历经 6022307 挪图标+5 单行、6022309 按钮改灰底、6022311 双端分流链接、6026145 原地展开详情回调+高清图标）。
- 静态图标：`https://n0t1fy.xlumi.cn/icons/`。
- 卡片按钮双端分流：`btn*_url` → GitHub Actions 原页（PC）；`btn*_mobile_url` → `https://n0t1fy.xlumi.cn/r/<token>`（iOS/Android/iPad/安卓平板）。
- 卡片回调注册 API：`POST /v1.0/card/callbacks/register`，body `{callbackRouteKey, callbackUrl, apiSecret, forceUpdate}`；需 `x-acs-dingtalk-access-token`。
- 卡片更新 API：`/v1.0/card/instances/update`，按 `outTrackId` 定位；outTrackId 可复现格式 `xlumi-notify-d{delivery_id}-e{event_id}-u{idx}`（`dingtalk.py`）。

### GitHub
- App：`xLumi Notify`（App ID `6088341`，Installation ID `189794565`），@Lu-Mine 下，权限 `Actions: Read-only`（+强制 `Metadata: Read-only`），订阅 `workflow_run`。
- 当前装 5 个仓库：`Lu-Mine/xLumi`(main)、`xLumi-ID`、`IYKYK`(注意：`Deploy IYKYK` 当前 `disabled_manually`，未改动)、`polumix`、`Synconym`。
- Webhook URL：`https://n0t1fy.xlumi.cn/webhooks/github`。
- 过滤逻辑（`github.py`）：`_find_repo_rule` 按 `sources.json` 白名单匹配；新仓库不在名单 → `ignored:repo_not_configured`。

### 移动端详情页（主线程 run 6 新增，已完成）
- 文件：`xlumi_notify/run_view.py`、`tests/test_run_view.py`、`models.py`/`config.py`/`dingtalk.py`/`worker.py`/`server.py`/`.env.example` 已更新。
- 路由：`GET /r/<HMAC-SHA256 签名 token>`，无第三方依赖；用系统 `openssl dgst -sha256 -sign` 签 GitHub App RS256 JWT，缓存 installation token，拉取 workflow run 完整元数据 + 每个 Job/Step 状态与耗时；失败 Job 额外抓预签名日志并只提取报错摘要。
- 安全：token 受限 `sources.json` 五仓白名单；HTML 全内联 Lucide、深浅色主题、`X-Robots-Tag: noindex, nofollow`。
- 验证：本地 36 项单测通过；线上真实部署 `#47689773228` 详情 `HTTP 200`（16 步骤），篡改 token `404`；Playwright 390px 深浅色无横向溢出。
- 意义：这就是「卡片太大放不下、手机上打不开 GitHub PC 页」的最终解。详情页是移动端原生视图，不再是卡片的缩小版。

### Windows 备份
- 脚本 `C:\Users\Avenc\.restic\backup-projects.ps1` 已接入 `report-backup-event.ps1 -BestEffort`，UTF-8 BOM 兼容 PowerShell 5.1，保留日志与计划任务。
- 用户环境变量已设 `XLUMI_NOTIFY_URL`、`XLUMI_NOTIFY_BACKUP_TOKEN`。monitor 已 healthy。

### 待办（选项 6 闭环）
- 验证待办 `taskId=60081252920` 已 `isDone=true` 并于 2026-12-07 删除，`dws todo task delete` 返回 `success: true`。
- 钉钉待办 MCP：mcpId 2034，官方免费，29 工具（后续步骤 2 要用）。

---

## 二、必须保留的规则（删 SOURCES.md 前先搬进 README.md）

这些是约束，不是进度。落地时逐条写入 README.md「通知纪律」小节：

1. 三端（Windows / Android / iPhone）验通前不关闭任何现有邮件通知。
2. 验通后也不关闭 PR / 安全 / 验证码邮件。
3. GitHub 通知与邮件全部保留，不镜像整表到钉钉。
4. 备份「快照成功」不等于「验证可恢复」，恢复卡片须注明不含恢复演练校验。
5. 不纳入：本机 wb2api 调试、私人聊天、所有用户的业务消息。
6. 备案号不硬编码进公开仓库，靠构建/部署环境注入。

落地动作：删 SOURCES.md 和 FEASIBILITY-truth-and-todo.md 之前，先把上面 6 条写进 README.md，再删。

---

## 三、落地顺序与执行细案

### 步骤 0：保底（先做，是删文档的前置）
1. 把第二节 6 条规则写进 README.md「通知纪律」小节。
2. 确认本定稿（PLAN.md）在磁盘上。
3. 此时才可删 `SOURCES.md`、`FEASIBILITY-truth-and-todo.md`。PLAN.md 和 README.md 永久保留。

### 步骤 1：选项 3B — 自建 MCP 读出口（无生产副作用，先做）

目标：把 `GET /api/v1/status` 包成 MCP 工具，AI 在钉钉里能查线上状态。truth 仍是 SQLite，MCP 是只读出口。

已验证：`/api/v1/status` 公网可达（401 = 端点在，需 admin token）。MCP service create 的 dry-run 已通过。

**1a. 建服务**（dry-run 已过，确认后 --yes）
```
dws dev mcp service create --name "xLumi Notify 运维" --server-name "xlumi-notify-ops" --description "查询 xLumi Notify 线上运维状态与项目进度，供 AI 助手在安排工作和学习任务时使用" --yes --format json
```

**1b. 配鉴权**（SIGNATURE，静态 admin token 放 header）
```
dws dev mcp auth save --mcp-id <mcpId> --auth-type SIGNATURE --signature-auth-config '{"authFields":[{"dataId":"adminToken","description":"xLumi Notify admin token","type":"password","required":true}],"authHeaders":[{"key":"X-Admin-Token","type":"authField","value":"#(\"adminToken\")"}],"testRequest":{"method":"GET","url":"https://n0t1fy.xlumi.cn/api/v1/status?limit=1"}}' --dry-run --format json
```

**1c. 存凭证**（从 ECS 私密读取，不进聊天/代码/文档）
```
ssh LumineECS "grep '^ADMIN_TOKEN=' /var/lib/xlumi-notify/.env | sed 's/^ADMIN_TOKEN=//'"
# 组装 {"adminToken":"<值>"} 到临时文件，--content-file 喂给 dws，用完删除临时文件
dws dev mcp credential save --mcp-id <mcpId> --name "xLumi Notify admin" --content-file <临时文件> --dry-run --format json
# 确认后 --yes，拿 credentialId → credential debug → credential bind
```

**1d. 建工具 `get_notify_status`**（三段式，dry-run 展示后再 --yes）
- name `get_notify_status` / title 查询通知服务状态
- description: 查询 xLumi Notify 线上运行状态，返回各监控健康状态、最近事件与投递情况。当用户询问「现在有没有故障」「备份是否正常」「最近部署成功了吗」等时使用。只读，无副作用。
- httpInfo: `GET https://n0t1fy.xlumi.cn/api/v1/status`，auth SIGNATURE
- apiInputs: `{"query":[{"key":"limit","type":"integer","description":"返回条数1-100，默认20"}],"body":[],"path":[],"headers":[]}`
- toolInputs: `[{"key":"limit","type":"integer","required":false,"description":"返回最近 N 条事件与投递记录，1-100，示例 20"}]`
- inputMappings: `[{"type":"reference","source":"$.node_start.limit","target":"$.Query.limit"}]`
- apiOutputs: body 声明 `now`、`dingtalk_mode`、`summary`(object: deliveries_pending/sent/failed_permanent/monitors_unhealthy)、`monitors`(array items object)、`recent_events`(array items object)、`recent_deliveries`(array items object)
- toolOutputs `[]`（整体透传）
- outputMappings `[{"type":"reference","source":"$.node_service_activator.Body","target":"$"}]`

**1e. 验证与发布**
```
dws dev mcp tool get --mcp-id <mcpId> --tool-id <toolId> --format json
dws dev mcp tool debug --mcp-id <mcpId> --tool-id <toolId> --value '{"limit":5}' --credential-id <credentialId> --format json
dws dev mcp tool publish --mcp-id <mcpId> --tool-id <toolId> --dry-run --format json   # 确认后 --yes
dws mcp published tools <mcpId> --format json
```

### 步骤 2：选项 4 — B 类写回也进 MCP

用户要的是「AI 拿到工具就知道如何在计划工作、安排学习任务时用」。写回也做成 MCP 工具，底层写回同一 truth（SQLite），不另起一份。

notify 服务新增 `projects` 表和 3 个 API（本地代码改动，验证后再部署）：
- `projects` 表：`project_id`(唯一键)、`name`、`path`、`category`(工作/学习/生活)、`truth_mode`(A/B)、`status`、`todo_prefix`、`last_touched_at`、`note`。
- `POST /api/v1/projects`（注册，按 project_id 幂等 upsert）、`GET /api/v1/projects`、`POST /api/v1/projects/{id}/touch`（写回进度）。
- 复用 `authenticate_source` 的 Bearer token 机制，source 用 `SOURCE_TOKEN_XLUMI_APPS`。

MCP 工具（挂同一 `xlumi-notify-ops` 服务）：
- `register_project`：project_id/name/path/category/truth_mode/todo_prefix → POST /api/v1/projects
- `list_projects`：无入参 → GET /api/v1/projects
- `touch_project`：project_id/note/status → POST /api/v1/projects/{id}/touch
- 联动：注册后调钉钉待办 MCP `create_personal_todo` 建首条待办；完成时调 `update_todo_done_status` 关待办。

逐个 dry-run → 确认 → --yes → tool get → tool debug → publish。

### 步骤 3：选项 1B — 详情能力已由 `/r/<token>` 落地，回调部分待定

**已实现**：移动端运行详情页解决了「卡片看不全 + 手机打不开 GitHub PC 页」；PC 仍直开 GitHub 原页，双端分流已上线（模板 6022311）。这一步实际已完成，无需再做回调原地展开。

**待你三端确认后决定**：是否还需要「卡片按钮原地回调展开」这种更强的交互（确认处理 / 静默 24h / 重跑）。若要，才做：
1. `POST /card/callback` 端点（验 apiSecret、幂等、按 outTrackId 解析）。
2. 模板按钮改 callback 并绑 callbackRouteKey。
3. 注册回调地址（callbackUrl=`https://n0t1fy.xlumi.cn/card/callback`，apiSecret 新生成）。
4. 部署 + 验证。
有回滚路径，放最后。默认不做。

### 步骤 4：选项 2A — GitHub App 装全部仓库（生产配置）

前置：你确认授权范围扩大到账号全部仓库可接受。

1. GitHub 后台 App → Install Permissions → `All repositories`（一次性）。
2. 之后每个新项目：在 `/var/lib/xlumi-notify/sources.json` 的 `github_repos` 加一条 `{repo, display_name, branch, site_url, workflow_path}`，重启服务或热加载。
3. 不改任何 `.github/workflows/deploy.yml`。新仓库 push 即自动进通知。
4. 验证：新仓库触发一次 workflow_run，确认卡片送达。

回滚：改回 `Only select repositories` 并重新勾选 5 个。

### 步骤 5：三端验收 + 回填
- Windows / Android / iPhone 核对：弹窗、卡片、移动端详情页（含深浅色、按钮分流）。
- 确认后按阶段整理本地 commit（当前工作区有未提交的 v1 代码 + 文档 + run_view 等）。
- README.md 保留为唯一 md；本 PLAN.md 保留。

---

## 四、落地口诀
1. 先保规则、再删文档（第二节 → 步骤 0）。
2. 先只读、后写入（步骤 1 → 2）。
3. 先本地、后生产（步骤 2、3 代码先本地验证）。
4. 模板与 GitHub 授权放最后（步骤 3、4），都有回滚路径。
5. 每个钉钉写操作：dry-run 展示 → 用户确认 → --yes。

## 五、未纳入
酷应用、网页应用、小程序——个人单聊场景不匹配，不做。
