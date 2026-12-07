"""DSM 自定义 Webhook 入口：纯文本/JSON 都能收、同一条告警去重、越权类型被拒。"""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from xlumi_notify.clock import FakeClock
from xlumi_notify.events import (
    ForbiddenError,
    ValidationError,
    parse_dsm_alert,
)
from xlumi_notify.models import AppConfig, DingTalkConfig, SourceConfig
from xlumi_notify.server import NotifyHTTPServer
from xlumi_notify.worker import NotifyEngine

DSM_TEXT = "存储空间 1 已进入只读模式，请检查磁盘状态"


def _config(*, allowed: tuple[str, ...] = ("service.dsm_alert",)) -> AppConfig:
    return AppConfig(
        db_path=":memory:",
        admin_token="admin-token",
        sources={
            "xlumi-apps": SourceConfig(
                source_id="xlumi-apps",
                token="tok-apps",
                allowed_event_types=allowed,
            ),
            "windows-backup": SourceConfig(
                source_id="windows-backup",
                token="tok-backup",
                allowed_event_types=("backup.succeeded",),
            ),
        },
        dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-dsm-ignored.jsonl"),
    )


class TestDsmParsing(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-08T05:00:00Z")
        self.source = _config().sources["xlumi-apps"]

    def test_json_body_becomes_one_warning_event(self) -> None:
        event = parse_dsm_alert({"text": DSM_TEXT}, self.source, self.clock)
        self.assertEqual(event.event_type, "service.dsm_alert")
        self.assertEqual(event.severity, "warning")
        self.assertEqual(event.summary, DSM_TEXT)
        self.assertEqual(event.title, "NAS 告警")
        self.assertEqual(event.meta["project_id"], "nas")
        self.assertTrue(event.event_key.startswith("dsm:"))

    def test_same_text_dedupes_and_new_text_does_not(self) -> None:
        first = parse_dsm_alert({"text": DSM_TEXT}, self.source, self.clock)
        again = parse_dsm_alert({"text": f"  {DSM_TEXT}  "}, self.source, self.clock)
        other = parse_dsm_alert({"text": "系统温度过高"}, self.source, self.clock)
        self.assertEqual(first.event_key, again.event_key)
        self.assertNotEqual(first.event_key, other.event_key)

    def test_multiline_text_is_flattened_and_capped(self) -> None:
        body = "line one\nline two\t\tline three " + "x" * 600
        event = parse_dsm_alert({"text": body}, self.source, self.clock)
        self.assertNotIn("\n", event.summary)
        self.assertLessEqual(len(event.summary), 500)

    def test_title_and_source_are_optional(self) -> None:
        event = parse_dsm_alert(
            {"content": DSM_TEXT, "title": "Hyper Backup 失败", "source": "HyperBackup"},
            self.source,
            self.clock,
        )
        self.assertEqual(event.title, "Hyper Backup 失败")
        self.assertEqual(event.meta["source"], "HyperBackup")

    def test_missing_text_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            parse_dsm_alert({"title": "只有标题"}, self.source, self.clock)
        with self.assertRaises(ValidationError):
            parse_dsm_alert("plain string", self.source, self.clock)

    def test_source_without_the_type_is_forbidden(self) -> None:
        backup = _config().sources["windows-backup"]
        with self.assertRaises(ForbiddenError):
            parse_dsm_alert({"text": DSM_TEXT}, backup, self.clock)


class TestDsmEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-08T05:00:00Z")
        self.cfg = _config()
        self.engine = NotifyEngine(self.cfg, clock=self.clock)
        self.httpd = NotifyHTTPServer(("127.0.0.1", 0), self.engine)
        self.base = "http://%s:%d" % self.httpd.server_address
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.engine.close()

    def _post(self, body: bytes, *, token: str = "tok-apps") -> tuple[int, dict]:
        request = urllib.request.Request(
            f"{self.base}/api/v1/dsm",
            data=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_json_alert_enqueues_and_duplicate_is_deduped(self) -> None:
        status, body = self._post(json.dumps({"text": DSM_TEXT}).encode("utf-8"))
        self.assertEqual(status, 202)
        self.assertEqual(body["status"], "enqueued")
        self.assertEqual(len(self.engine.store.list_deliveries()), 1)

        status2, body2 = self._post(json.dumps({"text": DSM_TEXT}).encode("utf-8"))
        self.assertEqual(status2, 200)
        self.assertEqual(body2["status"], "duplicate")
        self.assertEqual(len(self.engine.store.list_deliveries()), 1)

    def test_plain_text_body_is_accepted(self) -> None:
        status, body = self._post("磁盘 3 出现坏扇区".encode("utf-8"))
        self.assertEqual(status, 202)
        self.assertEqual(body["status"], "enqueued")

    def test_bad_token_is_401(self) -> None:
        status, _ = self._post(json.dumps({"text": DSM_TEXT}).encode("utf-8"), token="nope")
        self.assertEqual(status, 401)

    def test_empty_body_is_400(self) -> None:
        status, body = self._post(b"")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "validation_error")


if __name__ == "__main__":
    unittest.main()
