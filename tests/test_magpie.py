"""Magpie 用量聚合：基线、增量、取消排除、降级/恢复只报一次。"""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from xlumi_notify.clock import FakeClock
from xlumi_notify.db import NotifyStore
from xlumi_notify.magpie import (
    MagpieConfig,
    UsageSnapshot,
    fetch_usage,
    parse_usage,
    poll_magpie_usage,
)

CFG = MagpieConfig(
    base_url="http://127.0.0.1:9",
    token="usage-token",
    period="30d",
    poll_seconds=300,
    error_rate_threshold=0.05,
    min_errors=20,
)


def _snapshot(calls: int, errors: int, canceled: int = 0, cost: float = 0.0) -> UsageSnapshot:
    return UsageSnapshot(
        calls=calls,
        errors=errors,
        canceled=canceled,
        retried=0,
        cost=cost,
        providers={"wb2api#": errors} if errors else {},
        models={},
    )


class TestMagpieCollector(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-08T10:00:00Z")
        self.store = NotifyStore(":memory:")
        self._patched = None

    def tearDown(self) -> None:
        import xlumi_notify.magpie as magpie_module

        if self._patched is not None:
            magpie_module.fetch_usage = self._patched
        self.store.close()

    def _stub(self, snapshots: list[UsageSnapshot | None]) -> None:
        import xlumi_notify.magpie as magpie_module

        queue = list(snapshots)

        def _fake_fetch(cfg, timeout: float = 0.0):  # noqa: ARG001
            return queue.pop(0) if queue else None

        self._patched = magpie_module.fetch_usage
        magpie_module.fetch_usage = _fake_fetch

    def _poll(self) -> object:
        event = poll_magpie_usage(self.store, CFG, self.clock)
        self.clock.advance(seconds=CFG.poll_seconds)
        return event

    def test_first_poll_only_establishes_baseline(self) -> None:
        self._stub([_snapshot(1000, 0)])
        self.assertIsNone(self._poll())
        self.assertIsNotNone(self.store.get_state("magpie.usage.baseline"))

    def test_sustained_failures_emit_one_degraded_event(self) -> None:
        self._stub([_snapshot(1000, 0), _snapshot(1600, 45), _snapshot(2200, 95)])
        self._poll()  # baseline
        event = self._poll()
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.event_type, "magpie.degraded")
        self.assertEqual(event.severity, "error")
        self.assertEqual(event.meta["errors"], 45)
        self.assertAlmostEqual(event.meta["error_rate"], 0.075, places=4)
        self.assertIn("wb2api#", str(event.meta["top_sources"]))
        self.assertIn("7.5%", event.summary)
        # 降级期间继续失败不再重复上报
        self.assertIsNone(self._poll())

    def test_canceled_calls_are_excluded_from_failure_rate(self) -> None:
        # 600 次调用里 500 次是调用方取消，25 次失败落在 100 次有效调用上：超阈值
        self._stub([_snapshot(1000, 0, canceled=0), _snapshot(1600, 25, canceled=500)])
        self._poll()
        event = self._poll()
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.meta["effective_calls"], 100)
        self.assertAlmostEqual(event.meta["error_rate"], 0.25, places=4)

    def test_mostly_canceled_traffic_stays_quiet(self) -> None:
        # 同样 600 次调用、25 次失败，但有效调用 590：失败率 4.2%，低于 5% 阈值
        self._stub([_snapshot(1000, 0), _snapshot(1600, 25, canceled=10)])
        self._poll()
        self.assertIsNone(self._poll())

    def test_below_min_errors_stays_quiet(self) -> None:
        self._stub([_snapshot(1000, 0), _snapshot(1100, 19)])
        self._poll()
        self.assertIsNone(self._poll())

    def test_negative_delta_replaces_baseline_without_judging(self) -> None:
        self._stub([_snapshot(5000, 300), _snapshot(400, 12), _snapshot(1000, 45)])
        self._poll()  # baseline
        self.assertIsNone(self._poll())  # 窗口滑走，增量转负
        event = self._poll()  # 以新基线计算
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.meta["errors"], 33)
        self.assertEqual(event.meta["effective_calls"], 600)

    def test_recovery_emits_once_then_stays_quiet(self) -> None:
        self._stub(
            [
                _snapshot(1000, 0),
                _snapshot(1600, 45),
                _snapshot(2200, 48),
                _snapshot(2800, 49),
            ]
        )
        self._poll()
        self._poll()  # degraded
        event = self._poll()
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.event_type, "magpie.recovered")
        self.assertEqual(event.severity, "recovery")
        self.assertIsNone(self._poll())

    def test_poll_failure_does_not_clear_incident(self) -> None:
        self._stub([_snapshot(1000, 0), _snapshot(1600, 45), None, _snapshot(2800, 200)])
        self._poll()
        self._poll()  # degraded
        self.assertIsNone(self._poll())  # 采集失败
        self.assertEqual(self.store.get_state("magpie.incident"), "degraded")
        self.assertIsNone(self._poll())  # 仍在降级，不重复报

    def test_disabled_without_token(self) -> None:
        cfg = MagpieConfig(base_url="http://127.0.0.1:9", token="")
        self.assertFalse(cfg.enabled)
        self.assertIsNone(poll_magpie_usage(self.store, cfg, self.clock))

    def test_parse_usage_collapses_breakdowns(self) -> None:
        payload = {
            "calls": 120,
            "errors": 7,
            "canceled": 3,
            "retried": 1,
            "cost": 1.5,
            "providerKeys": [
                {"provider": "wb2api", "errors": 4},
                {"provider": "relay-hub", "errors": 3},
                {"provider": "idle", "errors": 0},
            ],
            "models": [{"id": "wb2api/deepseek-flash", "errors": 4}],
        }
        snapshot = parse_usage(payload)
        assert snapshot is not None
        self.assertEqual(snapshot.calls, 120)
        self.assertEqual(snapshot.providers, {"wb2api": 4, "relay-hub": 3})
        self.assertEqual(snapshot.models, {"wb2api/deepseek-flash": 4})
        self.assertIsNone(parse_usage({"calls": 0}))
        self.assertIsNone(parse_usage([]))


class TestUsageFetch(unittest.TestCase):
    def setUp(self) -> None:
        self.seen: list[str] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # noqa: ANN002
                return

            def do_GET(self) -> None:
                parent.seen.append(f"{self.path}|{self.headers.get('Authorization', '')}")
                body = json.dumps(
                    {"calls": 10, "errors": 2, "canceled": 1, "retried": 0, "cost": 0.25}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address
        self.cfg = MagpieConfig(base_url=f"http://{host}:{port}", token="usage-token", period="7d")

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_fetch_sends_bearer_and_period(self) -> None:
        snapshot = fetch_usage(self.cfg, timeout=5)
        assert snapshot is not None
        self.assertEqual(snapshot.calls, 10)
        self.assertEqual(snapshot.errors, 2)
        self.assertEqual(self.seen, ["/v1/magpie/usage?period=7d|Bearer usage-token"])

    def test_fetch_returns_none_on_unreachable_host(self) -> None:
        dead = MagpieConfig(base_url="http://127.0.0.1:9", token="usage-token")
        self.assertIsNone(fetch_usage(dead, timeout=1))


if __name__ == "__main__":
    unittest.main()
