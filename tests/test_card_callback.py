"""Tests for DingTalk interactive card HTTP callback (POST /card/callback) and in-place expand."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from xlumi_notify.card_callback import (
    build_card_callback_response,
    build_expanded_detail_text,
    compute_card_callback_signature,
    parse_out_track_id,
    verify_card_callback_signature,
)
from xlumi_notify.clock import FakeClock
from xlumi_notify.models import AppConfig, DingTalkConfig, SourceConfig
from xlumi_notify.server import NotifyHTTPServer
from xlumi_notify.worker import NotifyEngine


class TestCardCallback(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-07T10:00:00Z")
        self.secret = "cb-secret-test-123"
        self.cfg = AppConfig(
            db_path=":memory:",
            admin_token="secret-admin",
            sources={
                "xlumi-apps": SourceConfig(
                    source_id="xlumi-apps",
                    token="tok-apps",
                    allowed_event_types=("app.*", "review.*"),
                    allowed_monitors=(),
                ),
            },
            dingtalk=DingTalkConfig(
                mode="mock",
                mock_log_path="data/test-card-cb-ignored.jsonl",
                card_template_id="tpl-test.schema",
                card_callback_route_key="xlumi-notify-card-cb",
                card_callback_secret=self.secret,
            ),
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

    def _post(self, path: str, body: dict, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=req_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return int(exc.code), json.loads(exc.read().decode("utf-8"))

    def test_signature_and_track_id_helpers(self) -> None:
        sig = compute_card_callback_signature(self.secret, "1796600000000")
        self.assertTrue(verify_card_callback_signature(self.secret, "1796600000000", sig))
        self.assertFalse(verify_card_callback_signature(self.secret, "1796600000000", "wrong"))
        self.assertFalse(verify_card_callback_signature(self.secret, None, sig))
        self.assertEqual(parse_out_track_id("xlumi-notify-d12-e34-u0"), (12, 34, 0))
        self.assertIsNone(parse_out_track_id("unrelated-track-id"))

    def test_card_callback_rejects_invalid_signature(self) -> None:
        code, resp = self._post(
            "/card/callback",
            {"outTrackId": "xlumi-notify-d1-e1-u0", "content": "{}"},
            headers={"x-ddpaas-signature-timestamp": "1796600000000", "x-ddpaas-signature": "bad"},
        )
        self.assertEqual(code, 401)
        self.assertEqual(resp["error"], "invalid_signature")

    def test_card_callback_toggles_expand_and_collapse(self) -> None:
        # Ingest a business event so event_id=1 exists in SQLite
        c_ing, r_ing = self._post(
            "/api/v1/events",
            {
                "event_id": "review-42",
                "event_type": "review.pending",
                "title": "新投稿待审核",
                "summary": "Polumix 收到 3 条待审题目：" + "待审内容很长" * 60,
                "meta": {"queue": "math", "count": 3},
            },
            headers={"Authorization": "Bearer tok-apps"},
        )
        self.assertEqual(c_ing, 202)
        event_id = r_ing["event_id"]
        delivery_id = r_ing["delivery_id"]
        out_track = f"xlumi-notify-d{delivery_id}-e{event_id}-u0"

        ts = "1796600000000"
        sig = compute_card_callback_signature(self.secret, ts)
        cb_headers = {
            "x-ddpaas-signature-timestamp": ts,
            "x-ddpaas-signature": sig,
        }
        cb_body = {
            "corpId": "ding-test",
            "outTrackId": out_track,
            "userId": "u0",
            "content": json.dumps({"cardPrivateData": {"actionIds": ["toggle_detail"]}}),
        }

        # First click -> the template's detail box opens with the clipped text.
        code1, resp1 = self._post("/card/callback", cb_body, headers=cb_headers)
        self.assertEqual(code1, 200)
        self.assertEqual(resp1["cardTemplateId"], "tpl-test.schema")
        self.assertEqual(resp1["outTrackId"], out_track)
        pm1 = resp1["cardData"]["cardParamMap"]
        self.assertEqual(pm1["detail_expanded"], "true")
        self.assertIn("待审内容很长", pm1["detail_body"])
        self.assertIn("Polumix 收到 3 条待审题目", pm1["detail_body"])
        self.assertEqual(pm1["expand_btn_text"], "收起全文")
        self.assertEqual(pm1["headline"], pm1["headline"][:240])
        self.assertEqual(pm1["k1"], "状态")
        self.assertEqual(pm1["v1"], "待审")
        self.assertEqual(pm1["k4"], "数量")
        self.assertEqual(pm1["v4"], "3 条")
        self.assertNotIn("queue", json.dumps(pm1, ensure_ascii=False))

        # Second click -> collapses back to the truncated base card
        code2, resp2 = self._post("/card/callback", cb_body, headers=cb_headers)
        self.assertEqual(code2, 200)
        pm2 = resp2["cardData"]["cardParamMap"]
        self.assertEqual(pm2["detail_expanded"], "false")
        self.assertEqual(pm2["expand_btn_text"], "展开全文")
        self.assertEqual(pm2["detail_body"], "")


class TestExpandedDetailText(unittest.TestCase):
    """展开的契约：只把正面放不下的文本放进模板自带的详情框，不改动正面字段。"""

    def test_only_clipped_fields_are_repeated_in_the_detail_box(self) -> None:
        long_summary = "同步 " + "甲" * 60 + "，OCR 校验全部通过"
        long_target = "LumiNAS:/backups/" + "乙" * 30
        short_snapshot = "snap-1"
        row = {
            "source_id": "etscaper",
            "event_key": "backup-1",
            "event_type": "backup.succeeded",
            "environment": "prod",
            "severity": "info",
            "title": "ETScaper 试卷同步",
            "summary": long_summary,
            "occurred_at": "2026-12-07T10:00:00Z",
            "url": None,
            "secondary_url": None,
            "meta_json": json.dumps(
                {"target": long_target, "snapshot_id": short_snapshot, "size_bytes": 1572864}
            ),
            "monitor_id": None,
        }
        detail = build_expanded_detail_text(row)
        # 摘要超过两行、目标超过一行 -> 详情框给出全文；短值不重复。
        self.assertIn(long_summary, detail)
        self.assertIn(f"目标：{long_target}", detail)
        self.assertNotIn(short_snapshot, detail)
        self.assertNotIn("事件键", detail)
        self.assertNotIn("snapshot_id", detail)

    def test_nothing_clipped_returns_empty_detail(self) -> None:
        row = {
            "source_id": "etscaper",
            "event_key": "backup-2",
            "event_type": "backup.succeeded",
            "environment": "prod",
            "severity": "info",
            "title": "ETScaper 试卷同步",
            "summary": "同步 3 份试卷，全部通过",
            "occurred_at": "2026-12-07T10:00:00Z",
            "url": None,
            "secondary_url": None,
            "meta_json": json.dumps({"target": "NAS:/backups", "snapshot_id": "snap-2"}),
            "monitor_id": None,
        }
        self.assertEqual(build_expanded_detail_text(row), "")

    def test_missing_event_returns_empty_detail(self) -> None:
        self.assertEqual(build_expanded_detail_text(None), "")

    def test_collapse_restores_no_expand_button_when_card_has_nothing_to_expand(self) -> None:
        base = {"headline": "短摘要", "expand_btn_text": ""}
        resp = build_card_callback_response(
            card_template_id="tpl", out_track_id="xlumi-notify-d1-e1-u0",
            expanded=False, base_card_params=base,
        )
        pm = resp["cardData"]["cardParamMap"]
        self.assertEqual(pm["expand_btn_text"], "")
        self.assertEqual(pm["detail_body"], "")
        self.assertEqual(pm["detail_expanded"], "false")


if __name__ == "__main__":
    unittest.main()
