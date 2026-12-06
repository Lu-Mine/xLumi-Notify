# 通知清单

基线：2026-12-06 只读盘点。下表均**尚未接入 Notify、尚未实测钉钉送达**。状态从候选 → 本地验通 → 线上已接 → 设备已验；后续逐项补记目的群、是否保留旧出口和最后实测时间。不要存收件人、Webhook URL 或凭据。

| 来源 | 已核实的入口 / 原有出口 | 接入决定 |
|---|---|---|
| GitHub 生产部署 | Lu-Mine 下 xLumi、xLumi-ID、IYKYK 的 main；polumix、Synconym 的 master；均为 .github/workflows/deploy.yml。Synconym-blitz 是相同远端。Actions 通知已进 GitHub 收件箱，邮件偏好未核实。 | 首版：一个 App；成功和失败都发。不要只在服务器部署脚本报结果，会漏构建/SSH 失败。 |
| Windows → LumiNAS | 每日 03:00 和登录触发；本机 .restic/backup-projects.ps1，日志在 %LOCALAPPDATA%/restic/logs。盘点日 19:35 有 snapshot saved。 | 首版：失败、逾期、首次恢复；成功心跳不逐条推。快照成功不等于验证可恢复。 |
| NAS | DSM 已登记邮件目标；RAID 双盘在线，Hyper Backup 有任务，最近成功/真实投递未验。 | 阵列或磁盘故障、卷只读、重建恢复、备份失败、完整性检查失败；不要公开 DSM 管理口。 |
| ECS 备份 | PostgreSQL 每 6 小时；SQLite 03:15，当天查到 3 组产物。云备份客户端在线≠云作业成功。 | 按任务/库看失败、空产物与逾期。云平台作业及到期通知待另查。 |
| ECS 线上服务 | 两台 ECS；Sub2API 已停运，专用价格同步 timer/service 已于 2026-12-06 注销，不纳入监控。 | 只监控仍使用的任务；跨机探测生产 HTTPS、证书与恢复。投递服务宿主机失联须有独立告警路径。 |
| Magpie / wb2api | 线上 Magpie usage 有 status、tries、handed_on；24h 样本中多次尝试仍成功，唯一 502 标记 handed_on。线上 wb2api 自带 webhook 未启用。 | 只报生产：优先按 Magpie 最终影响聚合；不把每次尝试或已转交的请求当最终失败。暂不开 wb2api 双报。 |
| ETScaper | backend/app.py 的 _finish 管理终态 | 只推归属明确的本人长任务；锁外投递。 |
| Polumix | edits、upload 写管理员站内通知；另有面向用户的通知 | 提案、投稿待审；保留站内铃铛，不镜像整表。 |
| xLumi | 联系表单走 Resend；ID 验证码另有独立收件人 | 仅推个人站新留言/投递故障摘要，不转发验证码。 |
| 发版与协作 | Lumetry、PiOpt 有发布工作流；GitHub 亦有 PR/Issue 通知 | 发版成功按真实发布结果判定；后续订阅本人需处理的协作。 |
| T3 / Agent | Windows 留有 T3、Magpie 桌面弹窗；T3 外发事件钩子未确认 | 先核实原生出口，仅考虑等待审批/回答、长任务失败。 |

不纳入：LuMC 已停运；Orrery 暂缓；本机 wb2api 调试、私人聊天、所有用户的业务消息。
