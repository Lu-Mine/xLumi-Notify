"""Tests for unified /api/v1/events authentication, authorization, hygiene guardrails, and dedupe."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from xlumi_notify.clock import FakeClock
from xlumi_notify.models import AppConfig, DingTalkConfig, MonitorConfig, SourceConfig
from xlumi_notify.server import NotifyHTTPServer
from xlumi_notify.worker import NotifyEngine


class TestUnifiedEventsAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-06T12:00:00Z")
        self.cfg = AppConfig(
            db_path=":memory:",
            admin_token="secret-admin",
            sources={
                "windows-backup": SourceConfig(
                    source_id="windows-backup",
                    token="tok-backup",
                    allowed_event_types=("backup.succeeded", "backup.failed"),
                    allowed_monitors=("windows-luminas-backup",),
                ),
                "xlumi-apps": SourceConfig(
                    source_id="xlumi-apps",
                    token="tok-apps",
                    allowed_event_types=("review.*", "app.*"),
                    allowed_monitors=(),
                ),
            },
            monitors=(
                MonitorConfig(
                    id="windows-luminas-backup",
                    name="Windows -> LumiNAS 备份",
                    source_id="windows-backup",
                ),
            ),
            dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-api-ignored.jsonl"),
        )
        self.engine = NotifyEngine(self.cfg, clock=self.clock)
        self.httpd = NotifyHTTPServer(("127.0.0.1", 0), self.engine)
        host, port = self.httpd.server_address
        self.base_url = f"http://{host}:{port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.engine.close()

    def _request(self, method: str, path: str, body: bytes | dict | None = None, headers: dict[str, str] | None = None):
        data = None
        req_headers = dict(headers or {})
        if isinstance(body, dict):
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            data = body
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return int(exc.code), json.loads(exc.read().decode("utf-8"))

    def test_auth_and_authorization_boundaries(self) -> None:
        # Missing token
        code, _ = self._request("POST", "/api/v1/events", {"event_id": "e1", "event_type": "app.ping", "summary": "hi"})
        self.assertEqual(code, 401)

        # Wrong token
        code, _ = self._request(
            "POST",
            "/api/v1/events",
            {"event_id": "e1", "event_type": "app.ping", "summary": "hi"},
            headers={"Authorization": "Bearer wrong"},
        )
        self.assertEqual(code, 401)

        # xlumi-apps cannot emit backup.succeeded or touch backup monitor
        code, resp = self._request(
            "POST",
            "/api/v1/events",
            {
                "event_id": "e2",
                "event_type": "backup.succeeded",
                "monitor_id": "windows-luminas-backup",
                "summary": "spoof",
            },
            headers={"Authorization": "Bearer tok-apps"},
        )
        self.assertEqual(code, 403)
        self.assertEqual(resp["error"], "forbidden")

    def test_payload_hygiene_rejects_secrets_logs_and_bad_urls(self) -> None:
        bad_payloads = [
            {"event_id": "e1", "event_type": "app.msg", "summary": "ok", "otp": "998877"},
            {"event_id": "e2", "event_type": "app.msg", "summary": "ok", "raw_log": "traceback..."},
            {"event_id": "e3", "event_type": "app.msg", "summary": "ok", "meta": {"password": "abc"}},
            {"event_id": "e4", "event_type": "app.msg", "summary": "ok", "url": "javascript:alert(1)"},
        ]
        for payload in bad_payloads:
            with self.subTest(event_id=payload["event_id"]):
                code, resp = self._request(
                    "POST",
                    "/api/v1/events",
                    payload,
                    headers={"Authorization": "Bearer tok-apps"},
                )
                self.assertEqual(code, 400)
                self.assertEqual(resp["error"], "validation_error")

    def test_oversized_payload_rejected_with_413(self) -> None:
        big = b"{" + b" " * (70 * 1024) + b"}"
        code, resp = self._request(
            "POST",
            "/api/v1/events",
            big,
            headers={"Authorization": "Bearer tok-apps", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 413)
        self.assertEqual(resp["error"], "payload_too_large")

    def test_direct_business_event_and_dedupe(self) -> None:
        payload = {
            "event_id": "polumix-review-100",
            "event_type": "review.pending",
            "environment": "prod",
            "title": "新投稿待审核",
            "summary": "1 条待审",
            "url": "https://xlumi.cn",
        }
        c1, r1 = self._request("POST", "/api/v1/events", payload, headers={"X-Source-Token": "tok-apps"})
        self.assertEqual((c1, r1["status"]), (202, "enqueued"))

        c2, r2 = self._request("POST", "/api/v1/events", payload, headers={"X-Source-Token": "tok-apps"})
        self.assertEqual((c2, r2["status"]), (200, "duplicate"))

    def test_healthz_and_admin_status(self) -> None:
        code, health = self._request("GET", "/healthz")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])

        c_unauth, _ = self._request("GET", "/api/v1/status")
        self.assertEqual(c_unauth, 401)

        c_ok, status = self._request("GET", "/api/v1/status", headers={"Authorization": "Bearer secret-admin"})
        self.assertEqual(c_ok, 200)
        self.assertEqual(len(status["monitors"]), 1)


if __name__ == "__main__":
    unittest.main()
