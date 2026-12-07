"""Tests for probe-kind monitors: interval pacing, failure threshold, recovery, certificate expiry, success cards."""

from __future__ import annotations

import json
import unittest

from xlumi_notify.clock import FakeClock
from xlumi_notify.models import AppConfig, DingTalkConfig, MonitorConfig, SourceConfig
from xlumi_notify.monitor import (
    ProbeResult,
    UnsupportedMonitorEventError,
    evaluate_monitors,
)
from xlumi_notify.worker import NotifyEngine


PROBE_MONITOR_ID = "xlumi-main-probe"


class FakeProber:
    """Deterministic probe stub: returns queued results and records every call."""

    def __init__(self, results: list[ProbeResult] | None = None) -> None:
        self.results: list[ProbeResult] = list(results or [])
        self.calls: list[tuple[str, float]] = []

    def probe(self, url: str, *, timeout: float) -> ProbeResult:
        self.calls.append((url, timeout))
        if self.results:
            return self.results.pop(0)
        return ProbeResult(ok=True, status_code=200, latency_ms=10)


def _make_config(db_path: str = ":memory:", **overrides) -> AppConfig:
    monitor_kwargs = {
        "id": PROBE_MONITOR_ID,
        "name": "xLumi 主站探活",
        "source_id": "monitor-probe",
        "environment": "prod",
        "project_id": "xlumi",
        "kind": "probe",
        "probe_url": "https://xlumi.cn/healthz",
        "probe_interval_seconds": 60,
        "probe_timeout_seconds": 5.0,
        "failure_threshold": 3,
        "cert_expiry_days": 14,
        "runbook_hint": "检查 nginx 与 xLumi 容器",
    }
    monitor_kwargs.update(overrides)
    return AppConfig(
        db_path=db_path,
        sources={
            "monitor-probe": SourceConfig(
                source_id="monitor-probe",
                token="probe-token",
                allowed_event_types=("backup.*",),
                allowed_monitors=(PROBE_MONITOR_ID,),
            )
        },
        monitors=(MonitorConfig(**monitor_kwargs),),
        dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-probe-ignored.jsonl"),
    )


def _delivery_payloads(engine: NotifyEngine) -> list[dict]:
    rows = list(reversed(engine.store.list_deliveries()))
    return [json.loads(row["payload_json"]) for row in rows]


class TestProbeMonitor(unittest.TestCase):
    def test_probe_ok_is_silent_by_default_and_paced_by_interval(self) -> None:
        clock = FakeClock("2026-12-10T06:00:00Z")
        config = _make_config()
        engine = NotifyEngine(config, clock=clock)
        prober = FakeProber()
        try:
            first = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in first], ["probe_ok_silent"])
            self.assertEqual(len(prober.calls), 1)
            self.assertEqual(prober.calls[0], ("https://xlumi.cn/healthz", 5.0))
            self.assertEqual(engine.store.list_deliveries(), [])
            self.assertEqual(engine.store.get_monitor(PROBE_MONITOR_ID)["state"], "healthy")

            # Inside the probe interval the target is not hit again.
            self.assertEqual(evaluate_monitors(engine.store, config, clock, prober=prober), [])
            self.assertEqual(len(prober.calls), 1)

            clock.advance(seconds=61)
            third = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in third], ["probe_ok_silent"])
            self.assertEqual(len(prober.calls), 2)
            self.assertEqual(engine.store.list_deliveries(), [])
        finally:
            engine.close()

    def test_down_alerts_only_after_threshold_and_recovery_alerts_up(self) -> None:
        clock = FakeClock("2026-12-10T06:00:00Z")
        config = _make_config()
        engine = NotifyEngine(config, clock=clock)
        prober = FakeProber(
            [
                ProbeResult(ok=True, status_code=200, latency_ms=12),
                ProbeResult(ok=False, status_code=500, latency_ms=31, error="HTTP 500"),
                ProbeResult(ok=False, status_code=502, latency_ms=45, error="HTTP 502"),
                ProbeResult(ok=False, status_code=503, latency_ms=52, error="HTTP 503"),
                ProbeResult(ok=False, status_code=503, latency_ms=60, error="HTTP 503"),
                ProbeResult(ok=True, status_code=200, latency_ms=18),
            ]
        )
        try:
            ok_res = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in ok_res], ["probe_ok_silent"])

            clock.advance(seconds=61)
            first_failure = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in first_failure], ["probe_failure_below_threshold"])
            self.assertEqual(engine.store.get_monitor(PROBE_MONITOR_ID)["state"], "healthy")

            clock.advance(seconds=61)
            second_failure = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in second_failure], ["probe_failure_below_threshold"])
            self.assertEqual(engine.store.list_deliveries(), [])
            self.assertEqual(
                engine.store.get_monitor(PROBE_MONITOR_ID)["consecutive_failures"], 2
            )

            clock.advance(seconds=61)
            third_failure = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in third_failure], ["probe_down"])
            self.assertEqual(engine.store.get_monitor(PROBE_MONITOR_ID)["state"], "failing")

            down_payload = _delivery_payloads(engine)[0]
            down_text = down_payload["markdown"]["text"]
            self.assertIn("服务不可达", down_text)
            self.assertIn("连续 3 次", down_text)
            self.assertIn("状态码：503", down_text)
            down_card = down_payload["card"]["cardParamMap"]
            self.assertEqual(down_card["header_color"], "red")
            self.assertEqual(down_card["v1"], "不可达")
            self.assertEqual(down_card["v2"], "xlumi")
            self.assertEqual(down_card["v3"], "503")

            # Failures while already down do not repeat the alert.
            clock.advance(seconds=61)
            still_down = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in still_down], ["already_down_suppressed"])
            self.assertEqual(len(engine.store.list_deliveries()), 1)

            clock.advance(seconds=61)
            recovered = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in recovered], ["probe_recovered"])
            self.assertEqual(engine.store.get_monitor(PROBE_MONITOR_ID)["state"], "healthy")
            up_payload = _delivery_payloads(engine)[1]
            self.assertIn("服务恢复", up_payload["markdown"]["text"])
            self.assertEqual(up_payload["card"]["cardParamMap"]["header_color"], "green")
            self.assertEqual(len(engine.store.list_deliveries()), 2)
        finally:
            engine.close()

    def test_alert_on_success_emits_one_card_per_hour(self) -> None:
        clock = FakeClock("2026-12-10T06:00:00Z")
        config = _make_config(alert_on_success=True)
        engine = NotifyEngine(config, clock=clock)
        prober = FakeProber(
            [
                ProbeResult(ok=True, status_code=200, latency_ms=30, tls_days_left=120),
                ProbeResult(ok=True, status_code=200, latency_ms=35, tls_days_left=120),
                ProbeResult(ok=True, status_code=200, latency_ms=40, tls_days_left=120),
            ]
        )
        try:
            first = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in first], ["probe_ok_alert"])
            payload = _delivery_payloads(engine)[0]
            self.assertIn("探活正常", payload["markdown"]["text"])
            card = payload["card"]["cardParamMap"]
            self.assertEqual(card["header_color"], "green")
            self.assertEqual(card["v1"], "正常")
            self.assertEqual(card["v3"], "30ms")

            # Same hour bucket -> deduplicated instead of piling up a card every interval.
            clock.advance(seconds=61)
            same_hour = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.status for r in same_hour], ["duplicate"])
            self.assertEqual(len(engine.store.list_deliveries()), 1)

            clock.advance(hours=1)
            next_hour = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.status for r in next_hour], ["enqueued"])
            self.assertEqual(len(engine.store.list_deliveries()), 2)
        finally:
            engine.close()

    def test_cert_expiring_alerts_once_per_certificate(self) -> None:
        clock = FakeClock("2026-12-10T06:00:00Z")
        config = _make_config()
        engine = NotifyEngine(config, clock=clock)
        short_cert = ProbeResult(
            ok=True,
            status_code=200,
            latency_ms=25,
            tls_days_left=9,
            tls_not_after="2026-12-19",
        )
        renewed_cert = ProbeResult(
            ok=True,
            status_code=200,
            latency_ms=22,
            tls_days_left=80,
            tls_not_after="2027-03-01",
        )
        prober = FakeProber([short_cert, short_cert, renewed_cert])
        try:
            first = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in first], ["probe_ok_silent", "service_cert_expiring"])
            payload = _delivery_payloads(engine)[0]
            text = payload["markdown"]["text"]
            self.assertIn("证书将到期", text)
            self.assertIn("剩 9 天", text)
            card = payload["card"]["cardParamMap"]
            self.assertEqual(card["header_color"], "orange")
            self.assertEqual((card["k1"], card["v1"]), ("剩余", "剩 9 天"))

            # Same certificate (same notAfter) is not re-alerted on the next probe.
            clock.advance(seconds=61)
            second = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.status for r in second], ["suppressed", "duplicate"])
            self.assertEqual(len(engine.store.list_deliveries()), 1)

            # Renewed certificate above the 14-day window stays quiet.
            clock.advance(seconds=61)
            third = evaluate_monitors(engine.store, config, clock, prober=prober)
            self.assertEqual([r.reason for r in third], ["probe_ok_silent"])
            self.assertEqual(len(engine.store.list_deliveries()), 1)
        finally:
            engine.close()

    def test_probe_monitor_is_not_watchdogged_as_dead_mans_switch(self) -> None:
        clock = FakeClock("2026-12-10T06:00:00Z")
        config = _make_config(
            probe_interval_seconds=86400,
            expected_interval_seconds=60,
            grace_seconds=0,
            startup_grace_seconds=0,
        )
        engine = NotifyEngine(config, clock=clock)
        prober = FakeProber()
        try:
            self.assertEqual(
                [r.reason for r in evaluate_monitors(engine.store, config, clock, prober=prober)],
                ["probe_ok_silent"],
            )
            # Far past the heartbeat window: a probe monitor must never turn 'overdue'.
            clock.advance(hours=2)
            self.assertEqual(evaluate_monitors(engine.store, config, clock, prober=prober), [])
            self.assertEqual(engine.store.get_monitor(PROBE_MONITOR_ID)["state"], "healthy")
            self.assertEqual(engine.store.list_deliveries(), [])
        finally:
            engine.close()

    def test_probe_monitor_rejects_inbound_source_events(self) -> None:
        clock = FakeClock("2026-12-10T06:00:00Z")
        config = _make_config()
        engine = NotifyEngine(config, clock=clock)
        try:
            with self.assertRaises(UnsupportedMonitorEventError):
                engine.handle_unified_event(
                    headers={"authorization": "Bearer probe-token"},
                    payload={
                        "event_id": "probe-inbound-1",
                        "event_type": "backup.succeeded",
                        "environment": "prod",
                        "monitor_id": PROBE_MONITOR_ID,
                        "summary": "should be rejected: probe monitors are driven by the service",
                    },
                )
        finally:
            engine.close()


if __name__ == "__main__":
    unittest.main()
