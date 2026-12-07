"""Tests for Windows -> LumiNAS backup watchdog: startup grace, catch-up, overdue, failure, recovery, restart."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from xlumi_notify.clock import FakeClock, format_iso_datetime
from xlumi_notify.models import AppConfig, DingTalkConfig, MonitorConfig, SourceConfig
from xlumi_notify.worker import NotifyEngine


def _make_config(db_path: str) -> AppConfig:
    return AppConfig(
        db_path=db_path,
        sources={
            "windows-backup": SourceConfig(
                source_id="windows-backup",
                token="backup-token",
                allowed_event_types=("backup.succeeded", "backup.failed"),
                allowed_monitors=("windows-luminas-backup",),
            )
        },
        monitors=(
            MonitorConfig(
                id="windows-luminas-backup",
                name="Windows -> LumiNAS 备份",
                source_id="windows-backup",
                environment="prod",
                expected_interval_seconds=86400,  # 24h
                grace_seconds=64800,              # 18h -> 42h total
                startup_grace_seconds=151200,     # 42h initial startup grace
                runbook_hint="检查 %LOCALAPPDATA%\\restic\\logs",
            ),
        ),
        dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-monitor-ignored.jsonl"),
    )


class TestBackupMonitor(unittest.TestCase):
    def _post_backup(
        self,
        engine: NotifyEngine,
        *,
        event_id: str,
        event_type: str,
        summary: str,
        occurred_at: str | None = None,
    ):
        return engine.handle_unified_event(
            headers={"authorization": "Bearer backup-token"},
            payload={
                "event_id": event_id,
                "event_type": event_type,
                "environment": "prod",
                "monitor_id": "windows-luminas-backup",
                "summary": summary,
                "occurred_at": occurred_at or format_iso_datetime(engine.clock.now()),
            },
        )

    def test_startup_grace_avoids_false_alarm_then_alerts_if_never_seen(self) -> None:
        clock = FakeClock("2026-12-06T12:00:00+08:00")
        engine = NotifyEngine(_make_config(":memory:"), clock=clock)
        try:
            self.assertEqual(engine.run_monitor_check(), [])
            clock.advance(hours=41, minutes=59)
            self.assertEqual(engine.run_monitor_check(), [])
            self.assertEqual(engine.store.get_monitor("windows-luminas-backup")["state"], "initializing")

            clock.advance(minutes=2)
            res = engine.run_monitor_check()
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0].status, "enqueued")
            self.assertEqual(engine.store.get_monitor("windows-luminas-backup")["state"], "overdue")

            # Repeating watchdog checks do not emit duplicate overdue alerts.
            clock.advance(hours=6)
            self.assertEqual(engine.run_monitor_check(), [])
            self.assertEqual(len(engine.store.list_deliveries()), 1)
        finally:
            engine.close()

    def test_logon_catchup_inside_grace_stays_silent_and_missed_alerts_once(self) -> None:
        clock = FakeClock("2026-12-06T03:00:00+08:00")
        engine = NotifyEngine(_make_config(":memory:"), clock=clock)
        try:
            # First success initializes quietly
            code, resp = self._post_backup(
                engine,
                event_id="b-1",
                event_type="backup.succeeded",
                summary="snapshot s1 saved",
            )
            self.assertEqual((code, resp["status"], resp["monitor_state"]), (200, "suppressed", "healthy"))
            self.assertEqual(len(engine.store.list_deliveries()), 0)

            # Next day 03:00 missed (PC off), logon catch-up at 19:35 (40.58h < 42h)
            clock.set("2026-12-07T19:35:00+08:00")
            self.assertEqual(engine.run_monitor_check(), [])
            code2, resp2 = self._post_backup(
                engine,
                event_id="b-2",
                event_type="backup.succeeded",
                summary="snapshot s2 saved (logon catch-up)",
            )
            self.assertEqual((code2, resp2["status"], resp2["monitor_state"]), (200, "suppressed", "healthy"))
            self.assertEqual(len(engine.store.list_deliveries()), 0)

            # Now backup script never runs past 42h
            clock.advance(hours=42, minutes=5)
            overdue = engine.run_monitor_check()
            self.assertEqual(len(overdue), 1)
            self.assertEqual(overdue[0].status, "enqueued")
            self.assertEqual(engine.store.get_monitor("windows-luminas-backup")["state"], "overdue")

            # Recovery sends ONE alert
            clock.advance(hours=2)
            c_rec, r_rec = self._post_backup(
                engine,
                event_id="b-3",
                event_type="backup.succeeded",
                summary="snapshot s3 saved",
            )
            self.assertEqual((c_rec, r_rec["status"], r_rec["monitor_state"]), (202, "enqueued", "healthy"))

            # Duplicate of b-3 is deduped
            c_dup, r_dup = self._post_backup(
                engine,
                event_id="b-3",
                event_type="backup.succeeded",
                summary="snapshot s3 saved",
            )
            self.assertEqual((c_dup, r_dup["status"]), (200, "duplicate"))

            # Subsequent success b-4 is silent
            clock.advance(hours=24)
            c_next, r_next = self._post_backup(
                engine,
                event_id="b-4",
                event_type="backup.succeeded",
                summary="snapshot s4 saved",
            )
            self.assertEqual((c_next, r_next["status"]), (200, "suppressed"))
            self.assertEqual(len(engine.store.list_deliveries()), 2)  # overdue + recovery only
        finally:
            engine.close()

    def test_restart_preserves_monitor_state_and_detects_overdue_across_downtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "state.sqlite3")
            clock = FakeClock("2026-12-06T03:00:00+08:00")

            eng1 = NotifyEngine(_make_config(db_path), clock=clock)
            self._post_backup(eng1, event_id="b-init", event_type="backup.succeeded", summary="ok")
            eng1.close()

            # Server was down for 50 hours; upon restart, first check must detect overdue.
            clock.advance(hours=50)
            eng2 = NotifyEngine(_make_config(db_path), clock=clock)
            res1 = eng2.run_monitor_check()
            self.assertEqual(len(res1), 1)
            self.assertEqual(eng2.store.get_monitor("windows-luminas-backup")["state"], "overdue")
            eng2.close()

            # Restart again while overdue -> must NOT alert a second time.
            clock.advance(hours=5)
            eng3 = NotifyEngine(_make_config(db_path), clock=clock)
            res2 = eng3.run_monitor_check()
            self.assertEqual(res2, [])
            self.assertEqual(len(eng3.store.list_deliveries()), 1)
            eng3.close()

    def test_failure_suppression_overdue_to_failure_and_stale_success_guard(self) -> None:
        clock = FakeClock("2026-12-06T03:00:00+08:00")
        engine = NotifyEngine(_make_config(":memory:"), clock=clock)
        try:
            self._post_backup(engine, event_id="ok-1", event_type="backup.succeeded", summary="ok")
            clock.advance(hours=43)
            self.assertEqual(len(engine.run_monitor_check()), 1)  # overdue alert #1

            # Script finally runs and reports concrete failure -> alerts failure #2
            clock.advance(hours=1)
            c_f1, r_f1 = self._post_backup(engine, event_id="fail-1", event_type="backup.failed", summary="nas offline")
            self.assertEqual((c_f1, r_f1["status"], r_f1["monitor_state"]), (202, "enqueued", "failing"))

            # Another failure while still failing -> suppressed
            clock.advance(minutes=30)
            c_f2, r_f2 = self._post_backup(engine, event_id="fail-2", event_type="backup.failed", summary="still offline")
            self.assertEqual((c_f2, r_f2["status"]), (200, "suppressed"))

            # Stale out-of-order success timestamped BEFORE failure -> ignored, stays failing!
            c_stale, r_stale = self._post_backup(
                engine,
                event_id="stale-ok",
                event_type="backup.succeeded",
                summary="old snapshot",
                occurred_at="2026-12-07T10:00:00+08:00",
            )
            self.assertEqual((c_stale, r_stale["status"], r_stale["monitor_state"]), (200, "suppressed", "failing"))

            # Fresh success recovers and mentions "逾期后失败"
            clock.advance(minutes=30)
            c_rec, r_rec = self._post_backup(engine, event_id="ok-2", event_type="backup.succeeded", summary="snap ok")
            self.assertEqual((c_rec, r_rec["status"], r_rec["monitor_state"]), (202, "enqueued", "healthy"))

            deliveries = list(reversed(engine.store.list_deliveries()))
            self.assertEqual(len(deliveries), 3)  # overdue, failing, recovery
            rec_text = json.loads(deliveries[2]["payload_json"])["markdown"]["text"]
            self.assertIn("逾期后失败", rec_text)
        finally:
            engine.close()


class TestHeartbeatSuccessAlert(unittest.TestCase):
    """alert_on_success only adds cards; the default must stay silent (dead-man's switch behavior)."""

    def _make_config(self, *, alert_on_success: bool) -> AppConfig:
        return AppConfig(
            db_path=":memory:",
            sources={
                "windows-backup": SourceConfig(
                    source_id="windows-backup",
                    token="backup-token",
                    allowed_event_types=("backup.succeeded", "backup.failed"),
                    allowed_monitors=("windows-luminas-backup",),
                )
            },
            monitors=(
                MonitorConfig(
                    id="windows-luminas-backup",
                    name="Windows -> LumiNAS 备份",
                    source_id="windows-backup",
                    expected_interval_seconds=86400,
                    grace_seconds=64800,
                    startup_grace_seconds=151200,
                    alert_on_success=alert_on_success,
                ),
            ),
            dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-monitor-ignored.jsonl"),
        )

    def _post_success(self, engine: NotifyEngine, event_id: str):
        return engine.handle_unified_event(
            headers={"authorization": "Bearer backup-token"},
            payload={
                "event_id": event_id,
                "event_type": "backup.succeeded",
                "environment": "prod",
                "monitor_id": "windows-luminas-backup",
                "summary": f"snapshot {event_id} saved",
                "occurred_at": format_iso_datetime(engine.clock.now()),
            },
        )

    def test_success_stays_silent_by_default(self) -> None:
        clock = FakeClock("2026-12-06T03:00:00+08:00")
        engine = NotifyEngine(self._make_config(alert_on_success=False), clock=clock)
        try:
            code, resp = self._post_success(engine, "b-1")
            self.assertEqual((code, resp["status"], resp["reason"]), (200, "suppressed", "monitor_initialized_silent"))
            clock.advance(hours=24)
            code2, resp2 = self._post_success(engine, "b-2")
            self.assertEqual((code2, resp2["status"], resp2["reason"]), (200, "suppressed", "heartbeat_ok_silent"))
            self.assertEqual(engine.store.list_deliveries(), [])
        finally:
            engine.close()

    def test_success_emits_green_card_when_enabled(self) -> None:
        clock = FakeClock("2026-12-06T03:00:00+08:00")
        engine = NotifyEngine(self._make_config(alert_on_success=True), clock=clock)
        try:
            # First report only initializes the monitor; it never alerts.
            code, resp = self._post_success(engine, "b-1")
            self.assertEqual((code, resp["status"], resp["reason"]), (200, "suppressed", "monitor_initialized_silent"))

            clock.advance(hours=24)
            code2, resp2 = self._post_success(engine, "b-2")
            self.assertEqual((code2, resp2["status"], resp2["reason"]), (202, "enqueued", "heartbeat_ok_alert"))
            self.assertEqual(resp2["monitor_state"], "healthy")

            deliveries = engine.store.list_deliveries()
            self.assertEqual(len(deliveries), 1)
            payload = json.loads(deliveries[0]["payload_json"])
            self.assertIn("备份成功", payload["markdown"]["text"])
            self.assertEqual(payload["card"]["cardParamMap"]["header_color"], "green")
        finally:
            engine.close()


if __name__ == "__main__":
    unittest.main()
