"""Unit tests for whitelisted ECS runtime probes, log redaction, GitHub activity, and controlled ops."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any

from xlumi_notify.models import (
    AppConfig,
    DockerContainerConfig,
    GitHubRepoRule,
    ProjectRuntimeConfig,
    SystemdUnitConfig,
)
from xlumi_notify.ops_probes import OpsProbeService, sanitize_log_text
from xlumi_notify.run_view import GitHubRunClient


class _MockGitHubRunClient(GitHubRunClient):
    """GitHubRunClient subclass that serves canned JSON/HTTP errors without network calls."""

    def __init__(self, responses: dict[str, Any]) -> None:
        super().__init__(app_id="123", private_key_path="/fake/key.pem", installation_id="456")
        self._responses = responses
        self.calls: list[tuple[str, str]] = []

    @property
    def is_configured(self) -> bool:
        return True

    def _get_installation_token(self, *, force_refresh: bool = False) -> str:
        return "ghs_test_token"

    def _gh_json(self, path: str, token: str, *, method: str = "GET") -> Any:
        self.calls.append((method, path))
        key = f"{method} {path}"
        if key not in self._responses:
            raise AssertionError(f"Unexpected GitHub API call: {key}")
        val = self._responses[key]
        if isinstance(val, Exception):
            raise val
        return val


def _http_error(code: int, message: str = "Forbidden") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://api.github.com/test",
        code=code,
        msg=message,
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(json.dumps({"message": message}).encode("utf-8")),
    )


class TestOpsProbes(unittest.TestCase):
    def _make_config(self, log_file: str = "/var/log/allowed.log") -> AppConfig:
        return AppConfig(
            github_repos=(
                GitHubRepoRule(
                    repo="Lu-Mine/xLumi",
                    display_name="xLumi",
                    branch="main",
                    site_url="https://xlumi.cn",
                ),
            ),
            projects=(
                ProjectRuntimeConfig(
                    project_id="etscaper",
                    name="ETScaper",
                    github_repo="Lu-Mine/ETScaper",
                    site_url="https://ets.xlumi.cn",
                    systemd_units=(
                        SystemdUnitConfig(unit="etscaper.service", allow_restart=True, description="ETScaper API"),
                    ),
                    health_urls=("http://127.0.0.1:8010/healthz", "https://ets.xlumi.cn/healthz"),
                    log_paths=(log_file,),
                ),
                ProjectRuntimeConfig(
                    project_id="infra",
                    name="基础设施与网关",
                    systemd_units=(
                        SystemdUnitConfig(unit="nginx.service", allow_restart=False, description="Nginx 反向代理"),
                    ),
                    docker_containers=(
                        DockerContainerConfig(name="magpie", allow_restart=True, description="Magpie 网关"),
                        DockerContainerConfig(name="readonly-box", allow_restart=False, description="只读容器"),
                    ),
                    health_urls=("http://127.0.0.1:8318/healthz",),
                ),
            ),
        )

    def test_sanitize_log_text_redacts_secrets(self) -> None:
        raw = "\n".join(
            [
                "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload.sig",
                "GET https://admin:superpass123@example.com/api?access_token=tok_abcdef123456&ok=1",
                '{"api_key": "sk-1234567890abcdef123456", "password": "MySecretPassword99"}',
                "ghp_abcdefghijklmnopqrstuvwxyz1234567890",
                "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
            ]
        )
        cleaned = sanitize_log_text(raw)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", cleaned)
        self.assertNotIn("superpass123", cleaned)
        self.assertNotIn("tok_abcdef123456", cleaned)
        self.assertNotIn("sk-1234567890abcdef123456", cleaned)
        self.assertNotIn("MySecretPassword99", cleaned)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz", cleaned)
        self.assertNotIn("MIIEowIBAAKCAQEA", cleaned)
        self.assertIn("[REDACTED]", cleaned)
        self.assertIn("[REDACTED_PRIVATE_KEY]", cleaned)

    def test_inspect_runtime_status_systemd_docker_and_host(self) -> None:
        cfg = self._make_config()
        cmds: list[list[str]] = []

        def fake_cmd(argv: list[str], timeout: float) -> tuple[int, str, str]:
            cmds.append(argv)
            if argv[0] == "systemctl":
                stdout = "\n".join(
                    [
                        "Id=etscaper.service",
                        "LoadState=loaded",
                        "ActiveState=active",
                        "SubState=running",
                        "MainPID=1482567",
                        "MemoryCurrent=67108864",
                        "ActiveEnterTimestamp=Mon 2026-12-07 22:00:00 CST",
                        "Result=success",
                        "NRestarts=0",
                        "",
                        "Id=nginx.service",
                        "LoadState=loaded",
                        "ActiveState=active",
                        "SubState=running",
                        "MainPID=991",
                        "MemoryCurrent=16777216",
                        "ActiveEnterTimestamp=Mon 2026-12-01 00:00:00 CST",
                        "Result=success",
                        "NRestarts=0",
                    ]
                )
                return (0, stdout, "")
            if argv[0] == "docker" and argv[1] == "inspect":
                data = [
                    {
                        "Name": "/magpie",
                        "RestartCount": 1,
                        "State": {
                            "Status": "running",
                            "Running": True,
                            "StartedAt": "2026-12-01T00:00:00Z",
                            "Health": {"Status": "healthy"},
                        },
                        "Config": {"Image": "ghcr.io/yetone/magpie:latest"},
                    }
                ]
                return (0, json.dumps(data), "")
            return (1, "", "unexpected")

        ops = OpsProbeService(
            cfg,
            cmd_runner=fake_cmd,
            host_metrics_fn=lambda: {"loadavg": {"1m": 0.25}, "memory": {"used_percent": 42.0}},
            docker_helper_path="/nonexistent/helper",
        )
        res = ops.inspect_runtime_status()
        self.assertEqual(res["scope"], "all")
        self.assertEqual(len(res["systemd_units"]), 2)
        self.assertEqual(res["systemd_units"][0]["unit"], "etscaper.service")
        self.assertEqual(res["systemd_units"][0]["memory_mb"], 64.0)
        self.assertEqual(res["systemd_units"][0]["pid"], 1482567)
        self.assertEqual(res["docker_containers"][0]["name"], "magpie")
        self.assertEqual(res["docker_containers"][0]["health"], "healthy")
        self.assertEqual(res["host"]["loadavg"]["1m"], 0.25)

        unknown = ops.inspect_runtime_status(project_id="not-exists")
        self.assertIn("project_not_whitelisted", unknown["error"])

    def test_probe_service_health_whitelist_and_ssrf_block(self) -> None:
        cfg = self._make_config()
        probed: list[str] = []

        def fake_probe(url: str, timeout: float) -> dict[str, Any]:
            probed.append(url)
            return {"url": url, "ok": True, "status_code": 200, "latency_ms": 15, "error": ""}

        ops = OpsProbeService(cfg, http_probe_fn=fake_probe)

        # Reject non-whitelisted URL (SSRF guard)
        blocked = ops.probe_service_health(url="http://169.254.169.254/latest/meta-data/")
        self.assertIn("url_not_whitelisted", blocked["error"])
        self.assertEqual(probed, [])

        # Probe project URLs
        ok_res = ops.probe_service_health(project_id="etscaper")
        self.assertEqual(ok_res["count"], 3)  # 2 health_urls + 1 site_url
        self.assertEqual(ok_res["healthy"], 3)
        self.assertIn("http://127.0.0.1:8010/healthz", probed)

    def test_read_service_logs_whitelist_filter_truncation_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = str(Path(td) / "etscaper-error.log")
            Path(log_path).write_text(
                "\n".join(
                    [
                        "2026-12-08 INFO startup ok",
                        "2026-12-08 ERROR failed with Bearer secret_token_1234567890",
                        "2026-12-08 ERROR " + ("X" * 500),
                    ]
                ),
                encoding="utf-8",
            )
            cfg = self._make_config(log_file=log_path)

            def fake_cmd(argv: list[str], timeout: float) -> tuple[int, str, str]:
                if argv[0] == "journalctl":
                    return (0, "2026-12-08 line1\n2026-12-08 token=my_secret_value_xyz\n", "")
                if argv[0] == "docker" and argv[1] == "logs":
                    return (0, "2026-12-08 magpie ready\n", "")
                return (1, "", "denied")

            ops = OpsProbeService(cfg, cmd_runner=fake_cmd, docker_helper_path="/nonexistent/helper")

            # Block non-whitelisted file and unit
            blocked_file = ops.read_service_logs(source="/etc/shadow")
            self.assertIn("log_source_not_whitelisted", blocked_file["error"])
            blocked_unit = ops.read_service_logs(source="sshd.service")
            self.assertIn("log_source_not_whitelisted", blocked_unit["error"])

            # Whitelisted file + keyword filter + redaction + truncation
            file_res = ops.read_service_logs(source=log_path, keyword="ERROR", max_chars=250)
            self.assertEqual(file_res["source_kind"], "file")
            self.assertEqual(file_res["matched_lines"], 2)
            self.assertTrue(file_res["truncated"])
            self.assertLessEqual(len(file_res["content"]), 250)
            self.assertNotIn("secret_token_1234567890", file_res["content"])

            # Whitelisted systemd unit redaction
            unit_res = ops.read_service_logs(source="etscaper.service")
            self.assertEqual(unit_res["source_kind"], "systemd")
            self.assertNotIn("my_secret_value_xyz", unit_res["content"])
            self.assertIn("[REDACTED]", unit_res["content"])

            # Whitelisted docker container logs
            docker_res = ops.read_service_logs(source="magpie")
            self.assertEqual(docker_res["source_kind"], "docker")
            self.assertIn("magpie ready", docker_res["content"])

    def test_restart_runtime_service_whitelist_readonly_and_confirm_gate(self) -> None:
        cfg = self._make_config()
        executed: list[list[str]] = []

        def fake_cmd(argv: list[str], timeout: float) -> tuple[int, str, str]:
            executed.append(argv)
            if argv[:2] == ["systemctl", "restart"]:
                return (0, "", "")
            if argv[:2] == ["systemctl", "show"]:
                return (0, "Id=etscaper.service\nLoadState=loaded\nActiveState=active\nSubState=running\nMainPID=42\n", "")
            if argv[:2] == ["docker", "restart"]:
                return (0, "magpie\n", "")
            if argv[:2] == ["docker", "inspect"]:
                return (0, json.dumps([{"Name": "/magpie", "State": {"Status": "running", "Running": True}}]), "")
            return (1, "", "unexpected")

        ops = OpsProbeService(
            cfg,
            cmd_runner=fake_cmd,
            http_probe_fn=lambda url, t: {"url": url, "ok": True, "status_code": 200, "latency_ms": 10, "error": ""},
            docker_helper_path="/nonexistent/helper",
            post_restart_delay_seconds=0.0,
        )

        # 1. Non-whitelisted target blocked
        r_unknown = ops.restart_runtime_service(target="sshd.service", confirm=True)
        self.assertIn("target_not_whitelisted", r_unknown["error"])
        self.assertEqual(executed, [])

        # 2. High-risk read-only target (nginx.service / readonly-box) blocked even with confirm=True
        r_nginx = ops.restart_runtime_service(target="nginx.service", confirm=True)
        self.assertEqual(r_nginx["error"], "restart_not_allowed")
        r_ro_docker = ops.restart_runtime_service(target="readonly-box", confirm=True)
        self.assertEqual(r_ro_docker["error"], "restart_not_allowed")
        self.assertEqual(executed, [])

        # 3. Allowed target without confirm=True returns confirmation_required without executing
        r_pre = ops.restart_runtime_service(target="etscaper.service", confirm=False)
        self.assertTrue(r_pre["confirmation_required"])
        self.assertEqual(executed, [])

        # 4. Allowed systemd target with confirm=True restarts and re-checks status + health
        r_ok = ops.restart_runtime_service(target="etscaper.service", confirm=True, reason="恢复响应")
        self.assertTrue(r_ok["ok"])
        self.assertTrue(r_ok["restarted"])
        self.assertEqual(r_ok["post_status"]["active_state"], "active")
        self.assertTrue(r_ok["health_probe"]["ok"])
        self.assertEqual(executed[0], ["systemctl", "restart", "etscaper.service"])

        # 5. Allowed docker container with confirm=True restarts and re-checks
        r_doc = ops.restart_runtime_service(target="magpie", confirm=True)
        self.assertTrue(r_doc["ok"])
        self.assertEqual(r_doc["post_status"]["status"], "running")

    def test_github_repo_activity_403_fallback_and_rerun(self) -> None:
        cfg = self._make_config()
        gh_mock = _MockGitHubRunClient(
            {
                # Public repo ETScaper: full access
                "GET /repos/Lu-Mine/ETScaper/actions/runs?per_page=3": {
                    "workflow_runs": [
                        {
                            "id": 9001,
                            "name": "Deploy",
                            "head_branch": "master",
                            "status": "completed",
                            "conclusion": "failure",
                            "head_sha": "abcdef1234567",
                            "head_commit": {"message": "fix: api timeout", "author": {"name": "Lu-Mine"}, "timestamp": "2026-12-08T01:00:00Z"},
                            "updated_at": "2026-12-08T01:02:00Z",
                            "html_url": "https://github.com/Lu-Mine/ETScaper/actions/runs/9001",
                        }
                    ]
                },
                "GET /repos/Lu-Mine/ETScaper/commits?per_page=3": [
                    {
                        "sha": "abcdef1234567",
                        "commit": {"message": "fix: api timeout\n\ndetail", "author": {"name": "Lu-Mine", "date": "2026-12-08T01:00:00Z"}},
                        "author": {"login": "Lu-Mine"},
                        "html_url": "https://github.com/Lu-Mine/ETScaper/commit/abcdef1",
                    }
                ],
                "GET /repos/Lu-Mine/ETScaper/pulls?state=open&per_page=3": [
                    {"number": 12, "title": "Add offline sync", "user": {"login": "Lu-Mine"}, "draft": False, "updated_at": "2026-12-08T00:30:00Z", "html_url": "https://github.com/Lu-Mine/ETScaper/pull/12"}
                ],
                "GET /repos/Lu-Mine/ETScaper/issues?state=open&per_page=6": [
                    {"number": 12, "title": "PR item filtered out", "pull_request": {}, "user": {"login": "Lu-Mine"}},
                    {"number": 15, "title": "Audio cache bug", "user": {"login": "Lu-Mine"}, "labels": [{"name": "bug"}], "updated_at": "2026-12-07T20:00:00Z", "html_url": "https://github.com/Lu-Mine/ETScaper/issues/15"},
                ],
                # Private repo xLumi: commits/PRs/issues return 403, falls back to workflow_runs head_commit
                "GET /repos/Lu-Mine/xLumi/actions/runs?per_page=5": {
                    "workflow_runs": [
                        {
                            "id": 8001,
                            "name": "Deploy xLumi",
                            "head_branch": "main",
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": "1122334455",
                            "head_commit": {"message": "feat: home refresh", "author": {"name": "Lu-Mine"}, "timestamp": "2026-12-07T18:00:00Z"},
                            "updated_at": "2026-12-07T18:01:00Z",
                            "html_url": "https://github.com/Lu-Mine/xLumi/actions/runs/8001",
                        }
                    ]
                },
                "GET /repos/Lu-Mine/xLumi/commits?per_page=5": _http_error(403),
                "GET /repos/Lu-Mine/xLumi/pulls?state=open&per_page=5": _http_error(403),
                "GET /repos/Lu-Mine/xLumi/issues?state=open&per_page=10": _http_error(403),
                # Rerun failed jobs -> 403 missing actions:write
                "POST /repos/Lu-Mine/ETScaper/actions/runs/9001/rerun-failed-jobs": _http_error(403),
            }
        )
        ops = OpsProbeService(cfg, run_client=gh_mock)

        # Reject non-whitelisted repo
        blocked = ops.get_repo_activity(repo="torvalds/linux")
        self.assertIn("repo_not_whitelisted", blocked["error"])

        # Public repo full summary
        act = ops.get_repo_activity(project_id="etscaper", limit=3)
        self.assertEqual(act["repo"], "Lu-Mine/ETScaper")
        self.assertEqual(act["commits_source"], "commits_api")
        self.assertEqual(act["commits"][0]["sha"], "abcdef1")
        self.assertEqual(len(act["open_prs"]), 1)
        self.assertEqual(len(act["open_issues"]), 1)
        self.assertEqual(act["open_issues"][0]["number"], 15)

        # Private repo 403 graceful degradation
        priv = ops.get_repo_activity(repo="Lu-Mine/xLumi", limit=5)
        self.assertEqual(priv["commits_source"], "workflow_runs_fallback")
        self.assertEqual(priv["commits"][0]["sha"], "1122334")
        self.assertTrue(any("contents:read" in w for w in priv["warnings"]))

        # Rerun confirmation gate & 403 permission handling
        pre_rerun = ops.rerun_failed_workflow(project_id="etscaper", run_id=9001, confirm=False)
        self.assertTrue(pre_rerun["confirmation_required"])
        denied_rerun = ops.rerun_failed_workflow(project_id="etscaper", run_id=9001, confirm=True)
        self.assertEqual(denied_rerun["error"], "missing_actions_write_permission")


if __name__ == "__main__":
    unittest.main()
