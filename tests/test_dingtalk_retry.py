"""Tests for DingTalk signing, HTTP 503 retry, errcode 130101/310000 handling, rate limit, @ rules, and crash recovery."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest

from xlumi_notify.clock import FakeClock
from xlumi_notify.demo import LocalMockDingTalkServer
from xlumi_notify.dingtalk import render_dingtalk_payload, sign_dingtalk_url
from xlumi_notify.models import AppConfig, DingTalkConfig, NormalizedEvent
from xlumi_notify.worker import NotifyEngine


def _event(event_key: str, *, severity: str = "info", event_type: str = "app.notice") -> NormalizedEvent:
    return NormalizedEvent(
        source_id="xlumi-apps",
        event_key=event_key,
        event_type=event_type,
        environment="prod",
        severity=severity,
        title="Test Notice",
        summary="short summary",
        occurred_at="2026-12-06T12:00:00Z",
        url="https://xlumi.cn",
    )


class TestDingTalkAndRetry(unittest.TestCase):
    def setUp(self) -> None:
        self.secret = "SEC-unit-test-secret"
        self.mock_dt = LocalMockDingTalkServer(secret=self.secret)

    def tearDown(self) -> None:
        self.mock_dt.close()

    def _make_engine(self, db_path: str, clock: FakeClock, *, max_per_minute: int = 18, secret: str | None = None):
        cfg = AppConfig(
            db_path=db_path,
            dingtalk=DingTalkConfig(
                mode="webhook",
                webhook_url=self.mock_dt.webhook_url,
                secret=self.secret if secret is None else secret,
                max_per_minute=max_per_minute,
            ),
            retry_base_seconds=10.0,
            retry_max_seconds=120.0,
            max_delivery_attempts=3,
        )
        return NotifyEngine(cfg, clock=clock)

    def test_sign_url_preserves_access_token(self) -> None:
        signed = sign_dingtalk_url(
            "https://oapi.dingtalk.com/robot/send?access_token=abc123",
            "SEC123",
            1700000000000,
        )
        self.assertIn("access_token=abc123", signed)
        self.assertIn("timestamp=1700000000000", signed)
        self.assertIn("sign=", signed)

    def test_http_503_and_errcode_130101_retry_then_succeed(self) -> None:
        clock = FakeClock("2026-12-06T12:00:00Z")
        engine = self._make_engine(":memory:", clock)
        try:
            engine.ingest_normalized_event(_event("ev-503"))
            self.mock_dt.fail_next_http_status = 503
            self.assertEqual(engine.drain_due_deliveries(), ["pending"])
            self.assertEqual(len(self.mock_dt.messages), 0)

            # Before backoff expires -> nothing due
            clock.advance(seconds=5)
            self.assertEqual(engine.drain_due_deliveries(), [])

            # Next attempt hits DingTalk business rate limit errcode 130101 (HTTP 200!)
            clock.advance(seconds=6)
            self.mock_dt.fail_next_errcode = (130101, "send too fast")
            self.assertEqual(engine.drain_due_deliveries(), ["pending"])

            # Rate limit enforces >= 60s backoff
            clock.advance(seconds=30)
            self.assertEqual(engine.drain_due_deliveries(), [])

            clock.advance(seconds=35)
            self.assertEqual(engine.drain_due_deliveries(), ["sent"])
            self.assertEqual(len(self.mock_dt.messages), 1)
            attempts = engine.store.list_delivery_attempts(1)
            self.assertEqual([a["outcome"] for a in attempts], ["retryable_error", "rate_limited", "ok"])
        finally:
            engine.close()

    def test_errcode_310000_marks_permanent_failure_without_retrying(self) -> None:
        clock = FakeClock("2026-12-06T12:00:00Z")
        # Wrong secret triggers errcode 310000 ("sign not match") on mock DingTalk
        engine = self._make_engine(":memory:", clock, secret="SEC-WRONG-SECRET")
        try:
            engine.ingest_normalized_event(_event("ev-bad-sign"))
            self.assertEqual(engine.drain_due_deliveries(), ["failed_permanent"])
            deliveries = engine.store.list_deliveries()
            self.assertEqual(deliveries[0]["status"], "failed_permanent")
            self.assertEqual(deliveries[0]["last_errcode"], 310000)
            self.assertEqual(deliveries[0]["attempts"], 1)
        finally:
            engine.close()

    def test_local_rate_limiter_defers_without_burning_attempts(self) -> None:
        clock = FakeClock("2026-12-06T12:00:00Z")
        engine = self._make_engine(":memory:", clock, max_per_minute=2)
        try:
            engine.ingest_normalized_event(_event("m-1"))
            engine.ingest_normalized_event(_event("m-2"))
            engine.ingest_normalized_event(_event("m-3"))

            statuses = engine.drain_due_deliveries()
            self.assertEqual(statuses, ["sent", "sent", "deferred"])
            self.assertEqual(len(self.mock_dt.messages), 2)

            # Third message still has attempts == 0 (deferred, not failed!)
            d3 = [d for d in engine.store.list_deliveries() if d["status"] == "pending"][0]
            self.assertEqual(d3["attempts"], 0)

            clock.advance(seconds=61)
            self.assertEqual(engine.drain_due_deliveries(), ["sent"])
            self.assertEqual(len(self.mock_dt.messages), 3)
        finally:
            engine.close()

    def test_inflight_delivery_recovers_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "crash.sqlite3")
            clock = FakeClock("2026-12-06T12:00:00Z")
            eng1 = self._make_engine(db_path, clock)
            eng1.ingest_normalized_event(_event("crash-1"))
            # Claim delivery so it is stuck in 'sending' when process crashes
            claimed = eng1.store.claim_next_due_delivery(clock.now())
            self.assertIsNotNone(claimed)
            eng1.close()

            # Restart resets 'sending' -> 'pending' and delivers
            eng2 = self._make_engine(db_path, clock)
            self.assertEqual(eng2.drain_due_deliveries(), ["sent"])
            self.assertEqual(len(self.mock_dt.messages), 1)
            eng2.close()

    def test_at_mention_and_keyword_differences(self) -> None:
        cfg_mobiles = DingTalkConfig(
            mode="webhook",
            keyword="[xLumi]",
            at_on_error="mobiles",
            at_mobiles=("13800000000",),
        )
        info_payload = render_dingtalk_payload(_event("i1", severity="info"), cfg_mobiles)
        self.assertFalse(info_payload["at"]["isAtAll"])
        self.assertEqual(info_payload["at"]["atMobiles"], [])
        self.assertNotIn("@13800000000", info_payload["markdown"]["text"])
        self.assertTrue(info_payload["markdown"]["text"].startswith("[xLumi]\n"))

        err_payload = render_dingtalk_payload(_event("e1", severity="error"), cfg_mobiles)
        self.assertEqual(err_payload["at"]["atMobiles"], ["13800000000"])
        self.assertIn("@13800000000", err_payload["markdown"]["text"])

        rec_payload = render_dingtalk_payload(_event("r1", severity="recovery"), cfg_mobiles)
        self.assertEqual(rec_payload["at"]["atMobiles"], [])
        self.assertFalse(rec_payload["at"]["isAtAll"])


class LocalMockDingTalkOpenAPIServer:
    """In-process mock for https://api.dingtalk.com/v1.0/oauth2/accessToken & robot/oToMessages/batchSend."""

    def __init__(self) -> None:
        self.token_requests = 0
        self.valid_token = "tok-v1"
        self.sent_bodies: list[dict] = []
        self.force_401_once = False
        self.next_oto_body: dict | None = None
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args) -> None:
                return

            def _reply(self, code: int, body: dict) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))

                if self.path == "/v1.0/oauth2/accessToken":
                    if body.get("appKey") != "ding-key" or body.get("appSecret") != "ding-secret":
                        self._reply(400, {"code": "InvalidClient", "message": "bad appKey/appSecret"})
                        return
                    parent.token_requests += 1
                    parent.valid_token = f"tok-v{parent.token_requests}"
                    self._reply(200, {"accessToken": parent.valid_token, "expireIn": 7200})
                    return

                if self.path == "/v1.0/robot/oToMessages/batchSend":
                    token = self.headers.get("x-acs-dingtalk-access-token")
                    if parent.force_401_once:
                        parent.force_401_once = False
                        self._reply(401, {"code": "InvalidAuthentication", "message": "token expired"})
                        return
                    if token != parent.valid_token:
                        self._reply(401, {"code": "InvalidAuthentication", "message": "invalid token"})
                        return
                    if parent.next_oto_body is not None:
                        override = parent.next_oto_body
                        parent.next_oto_body = None
                        self._reply(200, override)
                        return
                    parent.sent_bodies.append(body)
                    self._reply(200, {"processQueryKey": "pqk-123"})
                    return

                if self.path == "/v1.0/card/instances/createAndDeliver":
                    token = self.headers.get("x-acs-dingtalk-access-token")
                    if token != parent.valid_token:
                        self._reply(401, {"code": "InvalidAuthentication", "message": "invalid token"})
                        return
                    parent.sent_bodies.append(body)
                    self._reply(
                        200,
                        {
                            "success": True,
                            "result": {
                                "outTrackId": body.get("outTrackId"),
                                "deliverResults": [{"spaceType": "IM_ROBOT", "success": True}],
                            },
                        },
                    )
                    return

                self._reply(404, {"code": "NotFound"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def api_base(self) -> str:
        host, port = self._httpd.server_address
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class TestDingTalkAppOTo(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_api = LocalMockDingTalkOpenAPIServer()

    def tearDown(self) -> None:
        self.mock_api.close()

    def _make_engine(self, clock: FakeClock, *, user_ids: tuple[str, ...] = ("manager001",)) -> NotifyEngine:
        cfg = AppConfig(
            db_path=":memory:",
            dingtalk=DingTalkConfig(
                mode="app_oto",
                app_key="ding-key",
                app_secret="ding-secret",
                robot_code="ding-key",
                oto_user_ids=user_ids,
                api_base=self.mock_api.api_base,
            ),
            retry_base_seconds=10.0,
            retry_max_seconds=120.0,
            max_delivery_attempts=3,
        )
        return NotifyEngine(cfg, clock=clock)

    def test_token_caching_and_sample_markdown_payload(self) -> None:
        clock = FakeClock("2026-12-06T12:00:00Z")
        engine = self._make_engine(clock)
        try:
            engine.ingest_normalized_event(_event("oto-1"))
            engine.ingest_normalized_event(_event("oto-2"))
            self.assertEqual(engine.drain_due_deliveries(), ["sent", "sent"])
            self.assertEqual(self.mock_api.token_requests, 1)
            self.assertEqual(len(self.mock_api.sent_bodies), 2)

            first = self.mock_api.sent_bodies[0]
            self.assertEqual(first["robotCode"], "ding-key")
            self.assertEqual(first["userIds"], ["manager001"])
            self.assertEqual(first["msgKey"], "sampleMarkdown")
            msg_param = json.loads(first["msgParam"])
            self.assertIn("Test Notice", msg_param["title"])
            self.assertIn("https://xlumi.cn", msg_param["text"])
        finally:
            engine.close()

    def test_token_401_triggers_automatic_refresh(self) -> None:
        clock = FakeClock("2026-12-06T12:00:00Z")
        engine = self._make_engine(clock)
        try:
            engine.ingest_normalized_event(_event("oto-init"))
            self.assertEqual(engine.drain_due_deliveries(), ["sent"])
            self.assertEqual(self.mock_api.token_requests, 1)

            self.mock_api.force_401_once = True
            engine.ingest_normalized_event(_event("oto-after-401"))
            self.assertEqual(engine.drain_due_deliveries(), ["sent"])
            self.assertEqual(self.mock_api.token_requests, 2)
            self.assertEqual(len(self.mock_api.sent_bodies), 2)
        finally:
            engine.close()

    def test_flow_controlled_retries_and_invalid_staff_fails_permanently(self) -> None:
        clock = FakeClock("2026-12-06T12:00:00Z")
        engine = self._make_engine(clock, user_ids=("u1",))
        try:
            engine.ingest_normalized_event(_event("oto-flow"))
            self.mock_api.next_oto_body = {"processQueryKey": "pqk-f", "flowControlledStaffIdList": ["u1"]}
            self.assertEqual(engine.drain_due_deliveries(), ["pending"])

            clock.advance(seconds=65)
            self.assertEqual(engine.drain_due_deliveries(), ["sent"])
            self.assertEqual(len(self.mock_api.sent_bodies), 1)

            engine.ingest_normalized_event(_event("oto-bad-user"))
            self.mock_api.next_oto_body = {"processQueryKey": "pqk-bad", "invalidStaffIdList": ["u1"]}
            self.assertEqual(engine.drain_due_deliveries(), ["failed_permanent"])
        finally:
            engine.close()

    def test_card_template_uses_create_and_deliver(self) -> None:
        clock = FakeClock("2026-12-06T12:00:00Z")
        cfg = AppConfig(
            db_path=":memory:",
            dingtalk=DingTalkConfig(
                mode="app_oto",
                app_key="ding-key",
                app_secret="ding-secret",
                robot_code="ding-key",
                oto_user_ids=("manager001",),
                card_template_id="tpl-123.schema",
                api_base=self.mock_api.api_base,
            ),
        )
        engine = NotifyEngine(cfg, clock=clock)
        try:
            engine.ingest_normalized_event(_event("card-1", severity="error"))
            self.assertEqual(engine.drain_due_deliveries(), ["sent"])
            self.assertEqual(len(self.mock_api.sent_bodies), 1)
            sent = self.mock_api.sent_bodies[0]
            self.assertEqual(sent["cardTemplateId"], "tpl-123.schema")
            self.assertEqual(sent["openSpaceId"], "dtv1.card//IM_ROBOT.manager001")
            params = sent["cardData"]["cardParamMap"]
            self.assertEqual(params["header_color"], "red")
            self.assertEqual(params["header_bg_color"], "extended_red0_color")
            self.assertEqual(params["header_text_color"], "common_red1_color")
            self.assertEqual(params["btn1_url"], "https://xlumi.cn")
            self.assertIn("/btn-detail-light.png", params["btn1_i_l"])
            self.assertIn("/btn-detail-dark.png", params["btn1_i_d"])
            self.assertLessEqual(len(params["btn1_text"]), 4)
            self.assertNotIn("·", params["header_title"])
            self.assertNotIn("·", params["v1"])
        finally:
            engine.close()


if __name__ == "__main__":
    unittest.main()
