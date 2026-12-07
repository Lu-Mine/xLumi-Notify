"""Self-contained zero-secret local demo exercising both chains, retries, restart, and dedupe."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .clock import FakeClock, format_iso_datetime
from .dingtalk import compute_dingtalk_signature
from .github import compute_github_signature
from .models import AppConfig, DingTalkConfig, GitHubRepoRule, MonitorConfig, SourceConfig
from .server import NotifyHTTPServer
from .worker import NotifyEngine


class LocalMockDingTalkServer:
    """In-process localhost HTTP server mimicking DingTalk custom robot webhook + HMAC check."""

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.messages: list[dict[str, Any]] = []
        self.fail_next_http_status: int | None = None
        self.fail_next_errcode: tuple[int, str] | None = None
        self.received_requests: int = 0
        self._lock = threading.Lock()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                parsed_url = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(parsed_url.query)

                with parent._lock:
                    parent.received_requests += 1
                    # Verify HMAC signature just like real DingTalk custom robot.
                    ts_list = qs.get("timestamp")
                    sign_list = qs.get("sign")
                    if not ts_list or not sign_list:
                        self._reply(200, {"errcode": 310000, "errmsg": "missing timestamp/sign"})
                        return
                    expected = urllib.parse.unquote_plus(
                        compute_dingtalk_signature(parent.secret, int(ts_list[0]))
                    )
                    if sign_list[0] != expected:
                        self._reply(200, {"errcode": 310000, "errmsg": "sign not match"})
                        return

                    if parent.fail_next_http_status is not None:
                        code = parent.fail_next_http_status
                        parent.fail_next_http_status = None
                        self._reply(code, {"error": f"simulated outage HTTP {code}"})
                        return

                    if parent.fail_next_errcode is not None:
                        errcode, errmsg = parent.fail_next_errcode
                        parent.fail_next_errcode = None
                        self._reply(200, {"errcode": errcode, "errmsg": errmsg})
                        return

                    body = json.loads(raw.decode("utf-8"))
                    parent.messages.append(body)
                    self._reply(200, {"errcode": 0, "errmsg": "ok"})

            def _reply(self, status: int, body: dict[str, Any]) -> None:
                encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def webhook_url(self) -> str:
        host, port = self._httpd.server_address
        return f"http://{host}:{port}/robot/send?access_token=demo-token"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class LocalProbeTargetServer:
    """In-process HTTP target with a switchable /healthz status code, for the probe monitor demo."""

    def __init__(self) -> None:
        self.status_code = 200
        self.hits = 0
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                with parent._lock:
                    parent.hits += 1
                    code = parent.status_code
                body = json.dumps({"status": "ok" if code == 200 else "error"}).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def health_url(self) -> str:
        host, port = self._httpd.server_address
        return f"http://{host}:{port}/healthz"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url=url, data=raw, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body}
        return int(exc.code), parsed


def _build_demo_config(db_path: str, webhook_url: str, dingtalk_secret: str) -> AppConfig:
    return AppConfig(
        host="127.0.0.1",
        port=0,
        db_path=db_path,
        display_tz_offset_hours=8,
        github_webhook_secret="demo-github-secret",
        github_repos=(
            GitHubRepoRule(
                repo="Lu-Mine/xLumi",
                display_name="xLumi",
                branch="main",
                workflow_path=".github/workflows/deploy.yml",
                site_url="https://xlumi.cn",
            ),
            GitHubRepoRule(
                repo="Lu-Mine/xLumi-ID",
                display_name="xLumi-ID",
                branch="main",
                workflow_path=".github/workflows/deploy.yml",
                site_url="https://id.xlumi.cn",
            ),
            GitHubRepoRule(
                repo="Lu-Mine/IYKYK",
                display_name="IYKYK",
                branch="main",
                workflow_path=".github/workflows/deploy.yml",
            ),
            GitHubRepoRule(
                repo="Lu-Mine/polumix",
                display_name="Polumix",
                branch="master",
                workflow_path=".github/workflows/deploy.yml",
            ),
            GitHubRepoRule(
                repo="Lu-Mine/Synconym",
                display_name="Synconym",
                branch="master",
                workflow_path=".github/workflows/deploy.yml",
            ),
        ),
        sources={
            "windows-backup": SourceConfig(
                source_id="windows-backup",
                token="demo-backup-token",
                allowed_event_types=("backup.succeeded", "backup.failed"),
                allowed_monitors=("windows-luminas-backup",),
            ),
            "xlumi-apps": SourceConfig(
                source_id="xlumi-apps",
                token="demo-apps-token",
                allowed_event_types=("review.*", "task.*", "app.*"),
                allowed_monitors=(),
            ),
        },
        monitors=(
            MonitorConfig(
                id="windows-luminas-backup",
                name="Windows -> LumiNAS 备份",
                source_id="windows-backup",
                environment="prod",
                expected_interval_seconds=86400,
                grace_seconds=64800,         # 24h + 18h = 42h total window
                startup_grace_seconds=151200,
                runbook_hint="检查 Windows 计划任务、开机补跑或 %LOCALAPPDATA%\\restic\\logs",
            ),
        ),
        dingtalk=DingTalkConfig(
            mode="webhook",
            webhook_url=webhook_url,
            secret=dingtalk_secret,
            max_per_minute=18,
            at_on_error="all",
        ),
        admin_token="demo-admin-token",
        retry_base_seconds=10.0,
        retry_max_seconds=120.0,
        max_delivery_attempts=5,
    )


def _build_probe_demo_config(db_path: str, dingtalk: DingTalkConfig, probe_url: str) -> AppConfig:
    """Isolated config for the active-probe segment: one probe monitor, no heartbeat monitors."""
    return AppConfig(
        host="127.0.0.1",
        port=0,
        db_path=db_path,
        display_tz_offset_hours=8,
        monitors=(
            MonitorConfig(
                id="xlumi-main-probe",
                name="xLumi 主站探活",
                source_id="monitor-probe",
                environment="prod",
                project_id="xlumi",
                kind="probe",
                probe_url=probe_url,
                probe_interval_seconds=120,
                failure_threshold=3,
                cert_expiry_days=14,
                alert_on_success=True,
                runbook_hint="检查 nginx 与 xLumi 容器状态",
            ),
        ),
        dingtalk=dingtalk,
    )


def _start_notify_http(engine: NotifyEngine) -> tuple[NotifyHTTPServer, str, threading.Thread]:
    httpd = NotifyHTTPServer(("127.0.0.1", 0), engine)
    host, port = httpd.server_address
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://{host}:{port}", thread


def _send_github_run(
    base_url: str,
    secret: str,
    *,
    repo: str,
    branch: str,
    run_id: int,
    run_attempt: int,
    conclusion: str,
    delivery_id: str,
    sha: str,
    commit_msg: str,
    started_at: str,
    updated_at: str,
) -> tuple[int, dict[str, Any]]:
    payload = {
        "action": "completed",
        "repository": {"full_name": repo},
        "workflow_run": {
            "id": run_id,
            "run_attempt": run_attempt,
            "head_branch": branch,
            "path": ".github/workflows/deploy.yml",
            "conclusion": conclusion,
            "html_url": f"https://github.com/{repo}/actions/runs/{run_id}/attempts/{run_attempt}",
            "head_sha": sha,
            "head_commit": {"message": commit_msg},
            "triggering_actor": {"login": "Lu-Mine"},
            "run_started_at": started_at,
            "updated_at": updated_at,
        },
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sig = compute_github_signature(secret, raw)
    req = urllib.request.Request(
        url=f"{base_url}/webhooks/github",
        data=raw,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-GitHub-Event": "workflow_run",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sig,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        return int(resp.status), json.loads(resp.read().decode("utf-8"))


def run_demo() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    dingtalk_secret = "SEC-demo-local-only-secret"
    mock_dt = LocalMockDingTalkServer(secret=dingtalk_secret)
    probe_target = LocalProbeTargetServer()

    with tempfile.TemporaryDirectory(prefix="xlumi-notify-demo-") as tmpdir:
        db_path = str(Path(tmpdir) / "demo.sqlite3")
        clock = FakeClock("2026-12-06T02:55:00+08:00")
        cfg = _build_demo_config(db_path, mock_dt.webhook_url, dingtalk_secret)

        engine = NotifyEngine(cfg, clock=clock)
        httpd, base_url, _ = _start_notify_http(engine)

        try:
            print("=== xLumi Notify 本地零密钥端到端演示 ===\n")

            # 1. Startup grace check (no false alarm on brand new monitor)
            overdue_on_boot = engine.run_monitor_check()
            assert overdue_on_boot == [], f"Unexpected boot overdue: {overdue_on_boot}"
            print("[1/10] 新上线备份监控处于 initializing 宽限期 -> 无误报")

            # 2. GitHub deploy succeeded (Lu-Mine/xLumi on main) + duplicate redelivery
            st, body = _send_github_run(
                base_url,
                cfg.github_webhook_secret,
                repo="Lu-Mine/xLumi",
                branch="main",
                run_id=900101,
                run_attempt=1,
                conclusion="success",
                delivery_id="gh-deliv-001",
                sha="a1b2c3d4e5f60000",
                commit_msg="feat: update homepage projects list",
                started_at="2026-12-06T02:54:10+08:00",
                updated_at="2026-12-06T02:55:00+08:00",
            )
            assert st == 202 and body["status"] == "enqueued", (st, body)
            st_dup, body_dup = _send_github_run(
                base_url,
                cfg.github_webhook_secret,
                repo="Lu-Mine/xLumi",
                branch="main",
                run_id=900101,
                run_attempt=1,
                conclusion="success",
                delivery_id="gh-deliv-001-redelivered",
                sha="a1b2c3d4e5f60000",
                commit_msg="feat: update homepage projects list",
                started_at="2026-12-06T02:54:10+08:00",
                updated_at="2026-12-06T02:55:00+08:00",
            )
            assert st_dup == 200 and body_dup["status"] == "duplicate", (st_dup, body_dup)
            engine.drain_due_deliveries()
            assert len(mock_dt.messages) == 1
            print("[2/10] GitHub 部署成功 (xLumi) 已送达；同 run 同 attempt 重送已去重")

            # 3. GitHub deploy failed (attempt 1) then re-run succeeded (attempt 2)
            st_f, body_f = _send_github_run(
                base_url,
                cfg.github_webhook_secret,
                repo="Lu-Mine/polumix",
                branch="master",
                run_id=900202,
                run_attempt=1,
                conclusion="failure",
                delivery_id="gh-deliv-002",
                sha="f0e1d2c3b4a50000",
                commit_msg="fix: drizzle sqlite migration",
                started_at="2026-12-06T02:54:00+08:00",
                updated_at="2026-12-06T02:55:00+08:00",
            )
            assert st_f == 202 and body_f["status"] == "enqueued"
            st_r2, body_r2 = _send_github_run(
                base_url,
                cfg.github_webhook_secret,
                repo="Lu-Mine/polumix",
                branch="master",
                run_id=900202,
                run_attempt=2,
                conclusion="success",
                delivery_id="gh-deliv-003",
                sha="f0e1d2c3b4a50000",
                commit_msg="fix: drizzle sqlite migration",
                started_at="2026-12-06T02:56:00+08:00",
                updated_at="2026-12-06T02:56:45+08:00",
            )
            assert st_r2 == 202 and body_r2["status"] == "enqueued"
            engine.drain_due_deliveries()
            assert len(mock_dt.messages) == 3
            assert mock_dt.messages[1]["at"]["isAtAll"] is True   # failure triggers @
            assert mock_dt.messages[2]["at"]["isAtAll"] is False  # success is normal message
            print("[3/10] GitHub 部署失败 (polumix attempt #1, 含@) 与重跑成功 (attempt #2, 普通消息) 分开送达")

            # 4. Windows -> LumiNAS initial heartbeat (03:00) + next day logon catch-up (19:35, within 42h)
            clock.set("2026-12-06T03:02:00+08:00")
            st_hb1, b_hb1 = _http_post_json(
                f"{base_url}/api/v1/events",
                {
                    "event_id": "restic-2026-12-06-0302",
                    "event_type": "backup.succeeded",
                    "environment": "prod",
                    "monitor_id": "windows-luminas-backup",
                    "summary": "snapshot 7a1c9e01 saved (32 files changed)",
                    "occurred_at": format_iso_datetime(clock.now()),
                },
                headers={"Authorization": "Bearer demo-backup-token"},
            )
            assert st_hb1 == 200 and b_hb1["status"] == "suppressed" and b_hb1["monitor_state"] == "healthy"

            # Next day 03:00 missed because PC was off; PC wakes up at 19:35 (40.55h < 42h)
            clock.set("2026-12-07T19:35:00+08:00")
            assert engine.run_monitor_check() == []
            st_hb2, b_hb2 = _http_post_json(
                f"{base_url}/api/v1/events",
                {
                    "event_id": "restic-2026-12-07-1935",
                    "event_type": "backup.succeeded",
                    "environment": "prod",
                    "monitor_id": "windows-luminas-backup",
                    "summary": "snapshot 9b4d2f18 saved (logon catch-up)",
                    "occurred_at": format_iso_datetime(clock.now()),
                },
                headers={"Authorization": "Bearer demo-backup-token"},
            )
            assert st_hb2 == 200 and b_hb2["status"] == "suppressed" and b_hb2["monitor_state"] == "healthy"
            engine.drain_due_deliveries()
            assert len(mock_dt.messages) == 3
            print("[4/10] Windows -> LumiNAS 正常心跳与关机后登录补跑（40.5h < 42h 宽限）均静默不误报")

            # 5. Backup script never starts -> overdue detected + DingTalk HTTP 503 outage + server restart
            clock.advance(hours=43)  # 2026-12-09 14:35 +08:00 (past 42h threshold)
            mock_dt.fail_next_http_status = 503
            overdue_res = engine.run_monitor_check()
            assert len(overdue_res) == 1 and overdue_res[0].status == "enqueued"
            first_try = engine.drain_due_deliveries()
            assert first_try == ["pending"], f"Expected retryable pending after 503, got {first_try}"
            assert len(mock_dt.messages) == 3  # not delivered yet during 503 outage

            # Simulate process restart on the same SQLite DB
            httpd.shutdown()
            httpd.server_close()
            engine.close()

            engine = NotifyEngine(cfg, clock=clock)
            httpd, base_url, _ = _start_notify_http(engine)

            # Monitor check after restart must NOT emit a duplicate overdue alert
            assert engine.run_monitor_check() == []
            # Advance past retry backoff (10s) -> pending overdue alert now delivers
            clock.advance(seconds=15)
            retry_res = engine.drain_due_deliveries()
            assert retry_res == ["sent"], f"Expected sent after retry, got {retry_res}"
            assert len(mock_dt.messages) == 4
            print("[5/10] 备份脚本未启动触发逾期；钉钉 503 故障 + 服务重启后不重复建单，重试补发成功")

            # 6. Backup recovers after PC boots + duplicate recovery event deduped
            clock.advance(hours=3, minutes=30)
            rec_payload = {
                "event_id": "restic-2026-12-09-1805",
                "event_type": "backup.succeeded",
                "environment": "prod",
                "monitor_id": "windows-luminas-backup",
                "summary": "snapshot c3e8a102 saved (142 files changed)",
                "occurred_at": format_iso_datetime(clock.now()),
            }
            st_rec, b_rec = _http_post_json(
                f"{base_url}/api/v1/events",
                rec_payload,
                headers={"Authorization": "Bearer demo-backup-token"},
            )
            assert st_rec == 202 and b_rec["status"] == "enqueued" and b_rec["monitor_state"] == "healthy"
            st_rec_dup, b_rec_dup = _http_post_json(
                f"{base_url}/api/v1/events",
                rec_payload,
                headers={"Authorization": "Bearer demo-backup-token"},
            )
            assert st_rec_dup == 200 and b_rec_dup["status"] == "duplicate"
            engine.drain_due_deliveries()
            assert len(mock_dt.messages) == 5
            print("[6/10] 备份恢复发单条恢复通知，重复投递已去重")

            # 7. Backup explicit failure + repeated failure suppression
            clock.advance(hours=12)
            st_bf1, b_bf1 = _http_post_json(
                f"{base_url}/api/v1/events",
                {
                    "event_id": "restic-fail-001",
                    "event_type": "backup.failed",
                    "environment": "prod",
                    "monitor_id": "windows-luminas-backup",
                    "summary": "restic exit 1: SMB share LumiNAS unreachable",
                    "occurred_at": format_iso_datetime(clock.now()),
                },
                headers={"Authorization": "Bearer demo-backup-token"},
            )
            assert st_bf1 == 202 and b_bf1["status"] == "enqueued" and b_bf1["monitor_state"] == "failing"
            st_bf2, b_bf2 = _http_post_json(
                f"{base_url}/api/v1/events",
                {
                    "event_id": "restic-fail-002",
                    "event_type": "backup.failed",
                    "environment": "prod",
                    "monitor_id": "windows-luminas-backup",
                    "summary": "restic exit 1: SMB share still unreachable",
                    "occurred_at": format_iso_datetime(clock.now()),
                },
                headers={"Authorization": "Bearer demo-backup-token"},
            )
            assert st_bf2 == 200 and b_bf2["status"] == "suppressed"
            engine.drain_due_deliveries()
            assert len(mock_dt.messages) == 6
            print("[7/10] 备份脚本显式报错已告警，持续失败期间不刷屏")

            # 8. Future own project unified event API + payload hygiene rejection
            st_app, b_app = _http_post_json(
                f"{base_url}/api/v1/events",
                {
                    "event_id": "polumix-proposal-42",
                    "event_type": "review.pending",
                    "environment": "prod",
                    "title": "Polumix 新投稿待审",
                    "summary": "收到 1 条化学笔记修订提案，等待管理员审核",
                    "url": "https://xlumi.cn",
                },
                headers={"Authorization": "Bearer demo-apps-token"},
            )
            assert st_app == 202 and b_app["status"] == "enqueued"
            st_bad, b_bad = _http_post_json(
                f"{base_url}/api/v1/events",
                {
                    "event_id": "bad-001",
                    "event_type": "app.notice",
                    "environment": "prod",
                    "summary": "should reject otp",
                    "otp": "123456",
                },
                headers={"Authorization": "Bearer demo-apps-token"},
            )
            assert st_bad == 400 and b_bad["error"] == "validation_error"
            engine.drain_due_deliveries()
            assert len(mock_dt.messages) == 7
            print("[8/10] 自有项目统一事件接口送达正常，且拒绝携带 otp/raw_log 等敏感字段")

            # 9. app.notice / task.finished dedicated card styles over the same unified event API
            st_notice, b_notice = _http_post_json(
                f"{base_url}/api/v1/events",
                {
                    "event_id": "iykyk-notice-2026-12-10",
                    "event_type": "app.notice",
                    "environment": "prod",
                    "title": "IYKYK 新谜题已发布",
                    "summary": "第 128 期谜题上线，答案将在 24 小时后公布",
                    "url": "https://iykyk.xlumi.cn",
                    "meta": {"project_id": "iykyk", "kind": "content"},
                },
                headers={"Authorization": "Bearer demo-apps-token"},
            )
            assert st_notice == 202 and b_notice["status"] == "enqueued", b_notice

            st_task, b_task = _http_post_json(
                f"{base_url}/api/v1/events",
                {
                    "event_id": "etscaper-task-2026-12-10",
                    "event_type": "task.finished",
                    "environment": "prod",
                    "title": "ETScaper 试卷同步",
                    "summary": "同步 3 份新试卷，OCR 校验全部通过",
                    "url": "https://etscaper.xlumi.cn",
                    "meta": {"project_id": "etscaper", "task_id": "sync-1284", "duration_seconds": 184},
                },
                headers={"Authorization": "Bearer demo-apps-token"},
            )
            assert st_task == 202 and b_task["status"] == "enqueued", b_task
            engine.drain_due_deliveries()
            assert len(mock_dt.messages) == 9
            print("[9/10] app.notice（蓝）与 task.finished（绿）按专属版式送达")

            # 10. Active probe monitor: ok card (alert_on_success) -> 3 consecutive failures -> recovery
            probe_target.status_code = 200
            probe_db = str(Path(tmpdir) / "probe-demo.sqlite3")
            probe_engine = NotifyEngine(
                _build_probe_demo_config(probe_db, cfg.dingtalk, probe_target.health_url),
                clock=clock,
            )
            try:
                first_probe = probe_engine.run_monitor_check()
                assert any(r.reason == "probe_ok_alert" for r in first_probe), first_probe
                assert probe_target.hits == 1, probe_target.hits
                probe_engine.drain_due_deliveries()
                assert len(mock_dt.messages) == 10

                probe_target.status_code = 500
                for _ in range(2):
                    clock.advance(minutes=3)
                    below_threshold = probe_engine.run_monitor_check()
                    assert all(r.status == "suppressed" for r in below_threshold), below_threshold
                clock.advance(minutes=3)
                third_failure = probe_engine.run_monitor_check()
                assert any(r.reason == "probe_down" for r in third_failure), third_failure
                probe_engine.drain_due_deliveries()
                assert len(mock_dt.messages) == 11

                probe_target.status_code = 200
                clock.advance(minutes=3)
                recovered = probe_engine.run_monitor_check()
                assert any(r.reason == "probe_recovered" for r in recovered), recovered
                probe_engine.drain_due_deliveries()
                assert len(mock_dt.messages) == 12
            finally:
                probe_engine.close()
            print("[10/10] 主动探活：正常卡 -> 连续 3 次失败才报不可达 -> 恢复卡")

            print(f"\n=== 共送达 {len(mock_dt.messages)} 条钉钉消息（已核验 HMAC 加签） ===")
            for idx, msg in enumerate(mock_dt.messages, start=1):
                md = msg["markdown"]
                at_flag = "isAtAll=True" if msg.get("at", {}).get("isAtAll") else "普通消息"
                print(f"\n--- 消息 #{idx} ({at_flag}) ---")
                print(f"Title: {md['title']}")
                print(md["text"])

            print("\nALL DEMO CHECKS PASSED.")
            return 0
        finally:
            httpd.shutdown()
            httpd.server_close()
            engine.close()
            probe_target.close()
            mock_dt.close()
