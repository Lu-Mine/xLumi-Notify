"""new-api 中转站额度提醒入口：签名鉴权、跨版本 payload、冷却去重。"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import unittest
import urllib.error
import urllib.request

from xlumi_notify.clock import FakeClock
from xlumi_notify.dingtalk import render_card_params
from xlumi_notify.events import ForbiddenError, parse_newapi_alert
from xlumi_notify.models import AppConfig, DingTalkConfig, SourceConfig
from xlumi_notify.server import NotifyHTTPServer
from xlumi_notify.worker import NotifyEngine

SECRET = "routek-webhook-secret"
WALLET_URL = "https://routek.ai/wallet"


def _payload(**overrides) -> dict:
    payload = {
        "type": "quota_exceed",
        "title": "您的额度即将用尽",
        "content": (
            "您的额度即将用尽，当前剩余额度为 $0.12，为了不影响您的使用，请及时充值。"
            f"<br/>充值链接：<a href='{WALLET_URL}'>{WALLET_URL}</a>"
        ),
        "values": ["您的额度即将用尽", "$0.12", WALLET_URL, WALLET_URL],
        "timestamp": 1765000000,
    }
    payload.update(overrides)
    return payload


def _source(*, secret: str = SECRET, allowed: tuple[str, ...] = ("service.balance_low",)) -> SourceConfig:
    return SourceConfig(
        source_id="routek",
        token="tok-routek",
        allowed_event_types=allowed,
        webhook_secret=secret,
    )


class TestNewapiParsing(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-12T05:00:00Z")

    def test_quota_exceed_becomes_balance_card_data(self) -> None:
        event = parse_newapi_alert(_payload(), _source(), self.clock)
        self.assertEqual(event.event_type, "service.balance_low")
        self.assertEqual(event.severity, "warning")
        self.assertEqual(event.title, "您的额度即将用尽")
        self.assertEqual(event.summary, "当前剩余额度 $0.12")
        self.assertEqual(event.url, WALLET_URL)
        self.assertEqual(event.meta["site"], "routek.ai")
        self.assertEqual(event.meta["balance"], "$0.12")
        self.assertEqual(event.meta["kind"], "额度")
        self.assertTrue(event.event_key.startswith("newapi:routek:quota_exceed:"))
        self.assertEqual(event.occurred_at, "2025-12-06T05:46:40Z")

    def test_same_window_dedupes_and_next_window_does_not(self) -> None:
        first = parse_newapi_alert(_payload(), _source(), self.clock)
        again = parse_newapi_alert(_payload(timestamp=1765000600), _source(), self.clock)
        later = parse_newapi_alert(_payload(timestamp=1765001800), _source(), self.clock)
        self.assertEqual(first.event_key, again.event_key)
        self.assertNotEqual(first.event_key, later.event_key)

    def test_subscription_alert_is_labelled(self) -> None:
        event = parse_newapi_alert(
            _payload(title="您的订阅额度即将用尽"), _source(), self.clock
        )
        self.assertEqual(event.meta["kind"], "订阅额度")

    def test_legacy_content_with_placeholders_still_reads_values(self) -> None:
        legacy = _payload(
            content=(
                "{{value}}，当前剩余额度为 {{value}}，为了不影响您的使用，请及时充值。"
                "<br/>充值链接：<a href='{{value}}'>{{value}}</a>"
                "%!(EXTRA string=您的额度即将用尽, string=$0.12, string=" + WALLET_URL + ")"
            ),
        )
        event = parse_newapi_alert(legacy, _source(), self.clock)
        self.assertEqual(event.summary, "当前剩余额度 $0.12")
        self.assertEqual(event.url, WALLET_URL)

    def test_missing_values_falls_back_to_content(self) -> None:
        event = parse_newapi_alert(
            {"type": "quota_exceed", "title": "Your quota is running low", "content": (
                "Your quota is running low. Your remaining quota is $0.31. Top up soon."
                f"<br/>Top-up link: <a href='{WALLET_URL}'>{WALLET_URL}</a>"
            )},
            _source(),
            self.clock,
        )
        self.assertEqual(event.meta["balance"], "$0.31")
        self.assertEqual(event.url, WALLET_URL)
        self.assertEqual(event.summary, "当前剩余额度 $0.31")

    def test_unsupported_notify_type_is_forbidden(self) -> None:
        with self.assertRaises(ForbiddenError):
            parse_newapi_alert(_payload(type="channel_update"), _source(), self.clock)

    def test_source_without_the_type_is_forbidden(self) -> None:
        with self.assertRaises(ForbiddenError):
            parse_newapi_alert(_payload(), _source(allowed=("app.*",)), self.clock)

    def test_card_shows_site_balance_and_topup_button(self) -> None:
        event = parse_newapi_alert(_payload(), _source(), self.clock)
        card = render_card_params(event, summary_title="summary")["cardParamMap"]
        self.assertEqual(card["header_color"], "orange")
        self.assertIn("/status-warn-light.png", card["type_icon_light"])
        self.assertEqual(card["header_title"], "余额提醒 routek.ai")
        self.assertEqual((card["k1"], card["v1"]), ("余额", "$0.12"))
        self.assertEqual((card["k2"], card["v2"]), ("类型", "额度"))
        self.assertEqual((card["k3"], card["v3"]), ("站点", "routek.ai"))
        self.assertEqual(card["btn1_url"], WALLET_URL)


class TestNewapiEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-12T05:00:00Z")
        self.cfg = AppConfig(
            db_path=":memory:",
            admin_token="admin-token",
            sources={"routek": _source()},
            dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-newapi-ignored.jsonl"),
        )
        self.engine = NotifyEngine(self.cfg, clock=self.clock)
        self.httpd = NotifyHTTPServer(("127.0.0.1", 0), self.engine)
        self.base = "http://%s:%d" % self.httpd.server_address
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.engine.close()

    def _post(
        self,
        payload: dict,
        *,
        path: str = "/api/v1/newapi/routek",
        signature: str | None = None,
        authorization: str | None = None,
    ) -> tuple[int, dict]:
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if signature is not None:
            headers["X-Webhook-Signature"] = signature
        else:
            headers["X-Webhook-Signature"] = hmac.new(
                SECRET.encode("utf-8"), body, hashlib.sha256
            ).hexdigest()
        if authorization:
            headers["Authorization"] = authorization
        request = urllib.request.Request(
            f"{self.base}{path}", data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_signed_alert_enqueues_and_duplicate_is_deduped(self) -> None:
        status, body = self._post(_payload())
        self.assertEqual(status, 202)
        self.assertEqual(body["status"], "enqueued")
        self.assertEqual(len(self.engine.store.list_deliveries()), 1)

        status2, body2 = self._post(_payload())
        self.assertEqual(status2, 200)
        self.assertEqual(body2["status"], "duplicate")
        self.assertEqual(len(self.engine.store.list_deliveries()), 1)

    def test_bad_signature_and_missing_signature_are_401(self) -> None:
        self.assertEqual(self._post(_payload(), signature="deadbeef")[0], 401)
        self.assertEqual(self._post(_payload(), signature="")[0], 401)

    def test_unknown_source_is_404(self) -> None:
        status, body = self._post(_payload(), path="/api/v1/newapi/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "unknown_source")

    def test_non_json_body_is_400(self) -> None:
        request = urllib.request.Request(
            f"{self.base}/api/v1/newapi/routek",
            data=b"not json",
            headers={"X-Webhook-Signature": "x", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)


class TestNewapiTokenFallback(unittest.TestCase):
    def test_source_without_secret_uses_source_token(self) -> None:
        clock = FakeClock("2026-12-12T05:00:00Z")
        cfg = AppConfig(
            db_path=":memory:",
            sources={"routek": _source(secret="")},
            dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-newapi-ignored.jsonl"),
        )
        engine = NotifyEngine(cfg, clock=clock)
        httpd = NotifyHTTPServer(("127.0.0.1", 0), engine)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps(_payload()).encode("utf-8")
            request = urllib.request.Request(
                f"http://{httpd.server_address[0]}:{httpd.server_address[1]}/api/v1/newapi/routek",
                data=body,
                headers={"Authorization": "Bearer tok-routek", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 202)
        finally:
            httpd.shutdown()
            httpd.server_close()
            engine.close()


if __name__ == "__main__":
    unittest.main()
