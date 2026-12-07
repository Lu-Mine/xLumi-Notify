"""Tests for /api/v1/projects registration, listing, and touch endpoints."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from xlumi_notify.clock import FakeClock
from xlumi_notify.models import AppConfig, DingTalkConfig, SourceConfig
from xlumi_notify.server import NotifyHTTPServer
from xlumi_notify.worker import NotifyEngine


class TestProjectsAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-07T08:00:00Z")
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
                    allowed_event_types=("app.*", "task.*"),
                    allowed_monitors=(),
                ),
            },
            dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-projects-ignored.jsonl"),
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

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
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

    def test_auth_boundaries(self) -> None:
        # Missing token
        code, _ = self._request("GET", "/api/v1/projects")
        self.assertEqual(code, 401)

        # Wrong token
        code, _ = self._request("GET", "/api/v1/projects", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(code, 401)

        # windows-backup source is forbidden
        code, resp = self._request("GET", "/api/v1/projects", headers={"Authorization": "Bearer tok-backup"})
        self.assertEqual(code, 403)
        self.assertEqual(resp["error"], "forbidden")

        # xlumi-apps Bearer allowed
        code, resp = self._request("GET", "/api/v1/projects", headers={"Authorization": "Bearer tok-apps"})
        self.assertEqual(code, 200)
        self.assertEqual(resp["count"], 0)

        # X-Admin-Token allowed (for MCP SIGNATURE auth)
        code, resp = self._request("GET", "/api/v1/projects", headers={"X-Admin-Token": "secret-admin"})
        self.assertEqual(code, 200)
        self.assertEqual(resp["projects"], [])

    def test_register_upsert_list_and_touch(self) -> None:
        headers = {"Authorization": "Bearer tok-apps"}
        payload = {
            "project_id": "xlumi-notify",
            "name": "xLumi Notify",
            "path": "E:\\AgentProjects\\xLumi-Notify",
            "category": "工作",
            "truth_mode": "b",
            "todo_prefix": "[Notify]",
            "note": "初始接入",
        }
        code, resp = self._request("POST", "/api/v1/projects", payload, headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "created")
        self.assertEqual(resp["project"]["truth_mode"], "B")
        self.assertEqual(resp["project"]["status"], "active")
        self.assertEqual(resp["project"]["note"], "初始接入")

        # Idempotent upsert updates metadata and preserves existing note/status when omitted
        self.clock.advance(seconds=60)
        code, resp = self._request(
            "POST",
            "/api/v1/projects",
            {
                "project_id": "xlumi-notify",
                "name": "xLumi Notify 服务",
                "path": "E:\\AgentProjects\\xLumi-Notify",
                "category": "工作",
                "truth_mode": "B",
                "todo_prefix": "[Notify]",
            },
            headers=headers,
        )
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "updated")
        self.assertEqual(resp["project"]["name"], "xLumi Notify 服务")
        self.assertEqual(resp["project"]["note"], "初始接入")
        self.assertEqual(resp["project"]["status"], "active")

        # Register a second project in 学习 category
        self.clock.advance(seconds=60)
        code, _ = self._request(
            "POST",
            "/api/v1/projects",
            {
                "project_id": "gaokao-math",
                "name": "高考数学专题",
                "category": "学习",
                "truth_mode": "A",
            },
            headers={"X-Admin-Token": "secret-admin"},
        )
        self.assertEqual(code, 200)

        # List all (ordered by last_touched_at DESC)
        code, listed = self._request("GET", "/api/v1/projects", headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(listed["count"], 2)
        self.assertEqual(listed["projects"][0]["project_id"], "gaokao-math")

        # Touch xlumi-notify -> moves to top, updates note & status
        self.clock.advance(seconds=120)
        code, touched = self._request(
            "POST",
            "/api/v1/projects/xlumi-notify/touch",
            {"note": "MCP 读出口已上线", "status": "done"},
            headers={"X-Admin-Token": "secret-admin"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(touched["status"], "touched")
        self.assertEqual(touched["project"]["status"], "done")
        self.assertEqual(touched["project"]["note"], "MCP 读出口已上线")

        # Filter by status=done
        code, filtered = self._request("GET", "/api/v1/projects?status=done", headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["projects"][0]["project_id"], "xlumi-notify")

    def test_validation_and_not_found(self) -> None:
        headers = {"Authorization": "Bearer tok-apps"}
        # Invalid category
        code, resp = self._request(
            "POST",
            "/api/v1/projects",
            {"project_id": "p1", "name": "Test", "category": "其他", "truth_mode": "B"},
            headers=headers,
        )
        self.assertEqual(code, 400)
        self.assertEqual(resp["error"], "validation_error")

        # Forbidden key
        code, resp = self._request(
            "POST",
            "/api/v1/projects",
            {"project_id": "p1", "name": "Test", "category": "工作", "truth_mode": "B", "secret": "x"},
            headers=headers,
        )
        self.assertEqual(code, 400)
        self.assertEqual(resp["error"], "validation_error")

        # Touch unknown project
        code, resp = self._request(
            "POST",
            "/api/v1/projects/nonexistent/touch",
            {"note": "hi"},
            headers=headers,
        )
        self.assertEqual(code, 404)
        self.assertEqual(resp["error"], "project_not_found")


if __name__ == "__main__":
    unittest.main()
