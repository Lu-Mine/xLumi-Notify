"""Unit tests for signed mobile GitHub Actions run detail view (/r/<token>)."""

from __future__ import annotations

import threading
import unittest
import urllib.error
import urllib.request

from xlumi_notify.clock import FakeClock
from xlumi_notify.dingtalk import render_card_params
from xlumi_notify.models import AppConfig, DingTalkConfig, GitHubRepoRule, NormalizedEvent
from xlumi_notify.run_view import (
    build_mobile_run_url,
    extract_error_excerpt,
    render_run_detail_html,
    sign_run_token,
    verify_run_token,
)
from xlumi_notify.server import NotifyHTTPServer
from xlumi_notify.worker import NotifyEngine


class _FakeRunClient:
    def __init__(self, detail: dict) -> None:
        self.is_configured = True
        self._detail = detail

    def fetch_run_detail(self, repo: str, run_id: int, attempt: int = 1) -> dict:
        return dict(self._detail, repo=repo, run_id=run_id, attempt=attempt)


class TestRunView(unittest.TestCase):
    def test_token_sign_verify_and_tamper_rejection(self) -> None:
        secret = "test-webhook-secret"
        token = sign_run_token(secret, "Lu-Mine/xLumi", 47689773228, 2)
        self.assertEqual(verify_run_token(secret, token), ("Lu-Mine/xLumi", 47689773228, 2))
        self.assertIsNone(verify_run_token("wrong-secret", token))
        self.assertIsNone(verify_run_token(secret, token[:-1] + ("A" if token[-1] != "A" else "B")))
        self.assertIsNone(verify_run_token(secret, "not-a-valid-token"))

    def test_extract_error_excerpt_strips_ansi_and_timestamps(self) -> None:
        raw = "\n".join(
            [
                "2026-12-06T19:00:01.1234567Z \x1b[32mStep 1 ok\x1b[0m",
                "2026-12-06T19:00:02.1234567Z Building Next.js app...",
                "2026-12-06T19:00:03.1234567Z ##[error]Process completed with exit code 1.",
                "2026-12-06T19:00:04.1234567Z Done.",
            ]
        )
        excerpt = extract_error_excerpt(raw)
        self.assertNotIn("\x1b[", excerpt)
        self.assertNotIn("2026-12-06T19:00:01", excerpt)
        self.assertIn("[error] Process completed with exit code 1.", excerpt)

    def test_render_card_params_splits_pc_and_mobile_run_url(self) -> None:
        ev = NormalizedEvent(
            source_id="github-deploy",
            event_key="workflow_run:lu-mine/xlumi:12345:attempt:1",
            event_type="deploy.succeeded",
            environment="prod",
            severity="info",
            title="xLumi (main)",
            summary="feat: test",
            occurred_at="2026-12-06T20:00:00Z",
            url="https://xlumi.cn",
            secondary_url="https://github.com/Lu-Mine/xLumi/actions/runs/12345",
            meta={
                "repo": "Lu-Mine/xLumi",
                "display_name": "xLumi",
                "branch": "main",
                "run_id": 12345,
                "run_attempt": 1,
                "commit_sha": "abc1234",
                "commit_message": "feat: test",
                "actor": "Lu-Mine",
                "duration_seconds": 30,
            },
        )
        card = render_card_params(
            ev,
            summary_title="[部署成功] xLumi",
            public_base_url="https://n0t1fy.xlumi.cn",
            run_view_secret="sec-123",
        )
        params = card["cardParamMap"]
        self.assertEqual(params["btn1_url"], "https://xlumi.cn")
        self.assertEqual(params["btn1_mobile_url"], "https://xlumi.cn")
        self.assertEqual(params["btn2_url"], "https://github.com/Lu-Mine/xLumi/actions/runs/12345")
        self.assertTrue(params["btn2_mobile_url"].startswith("https://n0t1fy.xlumi.cn/r/"))
        tok = params["btn2_mobile_url"].split("/r/", 1)[1]
        self.assertEqual(verify_run_token("sec-123", tok), ("Lu-Mine/xLumi", 12345, 1))

    def test_http_route_renders_html_and_rejects_bad_token(self) -> None:
        secret = "sec-http-test"
        rule = GitHubRepoRule(
            repo="Lu-Mine/xLumi",
            display_name="xLumi",
            branch="main",
            site_url="https://xlumi.cn",
        )
        cfg = AppConfig(
            db_path=":memory:",
            github_webhook_secret=secret,
            github_repos=(rule,),
            public_base_url="https://n0t1fy.xlumi.cn",
            dingtalk=DingTalkConfig(mode="mock"),
        )
        fake_detail = {
            "workflow_name": "Deploy xLumi",
            "status": "completed",
            "conclusion": "failure",
            "branch": "main",
            "commit_sha": "9a2b3c4",
            "commit_message": "fix: <script>alert(1)</script> deploy check",
            "actor": "Lu-Mine",
            "event": "push",
            "started_at": "2026-12-06T19:00:00Z",
            "updated_at": "2026-12-06T19:01:12Z",
            "duration": 72,
            "html_url": "https://github.com/Lu-Mine/xLumi/actions/runs/998877",
            "jobs": [
                {
                    "id": 1,
                    "name": "deploy",
                    "conclusion": "failure",
                    "duration": 70,
                    "steps": [
                        {"number": 1, "name": "Checkout", "conclusion": "success", "duration": 4},
                        {"number": 2, "name": "Build & Push", "conclusion": "failure", "duration": 66},
                    ],
                    "error_excerpt": "[error] npm run build failed with code 1",
                }
            ],
        }
        engine = NotifyEngine(cfg, clock=FakeClock("2026-12-06T20:00:00Z"), run_client=_FakeRunClient(fake_detail))
        httpd = NotifyHTTPServer(("127.0.0.1", 0), engine)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            url = build_mobile_run_url(f"http://127.0.0.1:{port}", secret, "Lu-Mine/xLumi", 998877, 1)
            assert url is not None
            with urllib.request.urlopen(url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                self.assertEqual(resp.headers.get("X-Robots-Tag"), "noindex, nofollow")
                body = resp.read().decode("utf-8")
                self.assertIn("xLumi · 部署失败", body)
                self.assertIn("Build &amp; Push", body)
                self.assertIn("npm run build failed with code 1", body)
                self.assertNotIn("<script>alert(1)</script>", body)
                self.assertIn("复制链接", body)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/r/invalid.token", timeout=5)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()
            engine.close()

    def test_render_run_detail_html_handles_empty_jobs(self) -> None:
        html_out = render_run_detail_html(
            {
                "repo": "Lu-Mine/xLumi",
                "run_id": 1,
                "attempt": 1,
                "workflow_name": "Deploy",
                "conclusion": "success",
                "branch": "main",
                "commit_sha": "1111111",
                "commit_message": "ok",
                "actor": "Lu-Mine",
                "updated_at": "2026-12-06T19:00:00Z",
                "duration": 10,
                "html_url": "https://github.com/Lu-Mine/xLumi/actions/runs/1",
                "jobs": [],
            }
        )
        self.assertIn("暂无步骤明细", html_out)


if __name__ == "__main__":
    unittest.main()
