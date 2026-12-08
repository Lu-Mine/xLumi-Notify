"""Tests for the wb2api proactive alerts (low credits, expiry, ops failures)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from xlumi_notify.clock import FakeClock
from xlumi_notify.db import NotifyStore
from xlumi_notify.models import AppConfig, Wb2apiConfig
from xlumi_notify.wb2api_watch import STATE_KEY, WatchState, poll_wb2api_alerts

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=TZ)


def _credits_view(*, accounts: list[dict[str, Any]], expiring_total: int = 0) -> dict[str, Any]:
    return {
        "total_credits": sum(int(row.get("credits") or 0) for row in accounts),
        "expiring_within_days": expiring_total,
        "expiry_warn_days": 7,
        "accounts": accounts,
    }


class _FakeClient:
    def __init__(self, view: dict[str, Any]) -> None:
        self.enabled = True
        self.view = view
        self.calls = 0

    def credits(self, *, account: str | None = None) -> dict[str, Any]:
        self.calls += 1
        return json.loads(json.dumps(self.view))


class _FakeOps:
    def __init__(self, job: dict[str, Any] | None = None, failure: dict[str, Any] | None = None) -> None:
        self.job = job or {"state": "never_run", "steps": []}
        self.failure = failure

    def automation_status(self) -> dict[str, Any]:
        return dict(self.job)

    def revert_failure(self) -> dict[str, Any] | None:
        return self.failure


class _WatchCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.store = NotifyStore(str(Path(self._td.name) / "watch.sqlite3"))
        self.addCleanup(self.store.close)
        self.clock = FakeClock(NOW)
        self.config = Wb2apiConfig(
            base_url="http://127.0.0.1:8318",
            api_key="k",
            low_credit_threshold=100,
            expiry_warn_days=7,
            expiry_alert_credits=100,
        )

    def poll(self, client: _FakeClient, ops: _FakeOps | None = None) -> list[Any]:
        return poll_wb2api_alerts(self.store, self.config, client, self.clock, ops=ops)  # type: ignore[arg-type]


class TestLowCredits(_WatchCase):
    def test_low_accounts_alert_once_and_recover_once(self) -> None:
        low = _credits_view(
            accounts=[
                {"uid": "u-1", "nickname": "lu-mine", "credits": 790},
                {"uid": "u-2", "nickname": "second", "credits": 98},
            ]
        )
        events = self.poll(_FakeClient(low))
        self.assertEqual([e.event_type for e in events], ["wb2api.credits_low"])
        self.assertEqual(events[0].severity, "warning")
        self.assertIn("second 98", events[0].summary)
        self.assertEqual(events[0].meta["count"], 1)

        # 同一状态不重复报
        self.assertEqual(self.poll(_FakeClient(low)), [])

        healthy = _credits_view(
            accounts=[
                {"uid": "u-1", "nickname": "lu-mine", "credits": 790},
                {"uid": "u-2", "nickname": "second", "credits": 500},
            ]
        )
        events = self.poll(_FakeClient(healthy))
        self.assertEqual([e.event_type for e in events], ["wb2api.credits_ok"])
        self.assertEqual(events[0].severity, "recovery")

    def test_new_account_falling_below_threshold_alerts_only_for_the_new_one(self) -> None:
        first = _credits_view(accounts=[{"uid": "u-2", "nickname": "second", "credits": 98}])
        self.poll(_FakeClient(first))
        second = _credits_view(
            accounts=[
                {"uid": "u-2", "nickname": "second", "credits": 90},
                {"uid": "u-3", "nickname": "third", "credits": 20},
            ]
        )
        events = self.poll(_FakeClient(second))
        self.assertEqual([e.event_type for e in events], ["wb2api.credits_low"])
        self.assertEqual(events[0].meta["count"], 1)
        self.assertIn("third 20", events[0].summary)
        self.assertIn("另有 1 个仍在低位", events[0].summary)

    def test_account_never_repeats_while_staying_low_even_after_24h(self) -> None:
        view = _credits_view(accounts=[{"uid": "u-2", "nickname": "second", "credits": 98}])
        self.poll(_FakeClient(view))
        # 余额继续掉（98 → 60）也不重复报……
        self.assertEqual(self.poll(_FakeClient(_credits_view(accounts=[{"uid": "u-2", "nickname": "second", "credits": 60}]))), [])
        # ……过了 24h 也不报：每天只 +100，提醒了也缓解不了，按时间重报毫无意义
        self.clock.advance(hours=25)
        self.assertEqual(self.poll(_FakeClient(_credits_view(accounts=[{"uid": "u-2", "nickname": "second", "credits": 60}]))), [])
        # 只有先恢复、再跌破才算新事件
        self.poll(_FakeClient(_credits_view(accounts=[{"uid": "u-2", "nickname": "second", "credits": 150}])))
        events = self.poll(_FakeClient(_credits_view(accounts=[{"uid": "u-2", "nickname": "second", "credits": 90}])))
        self.assertEqual([e.event_type for e in events], ["wb2api.credits_low"])


class TestExpiry(_WatchCase):
    def _view(self, total: int, days_left: str = "2026-12-11") -> dict[str, Any]:
        return _credits_view(
            accounts=[
                {
                    "uid": "u-1",
                    "nickname": "lu-mine",
                    "credits": 790,
                    "expiring_within_days": total,
                    "expiry_buckets": [{"date": days_left, "remain": total}],
                }
            ],
            expiring_total=total,
        )

    def test_expiry_only_fires_on_genuinely_new_dates(self) -> None:
        events = self.poll(_FakeClient(self._view(210)))
        self.assertEqual([e.event_type for e in events], ["wb2api.expiry_soon"])
        self.assertIn("到期 210 分", events[0].summary)
        self.assertIn("12-11", events[0].summary)
        self.assertEqual(self.poll(_FakeClient(self._view(210))), [])
        # 金额漂移（210 → 260）但到期日期没变：不算新情况，不重复报
        self.assertEqual(self.poll(_FakeClient(self._view(260))), [])
        # 过了 24h、日期还是没变：依然不报
        self.clock.advance(hours=25)
        self.assertEqual(self.poll(_FakeClient(self._view(260))), [])

    def test_expiry_new_date_batch_fires_once(self) -> None:
        self.poll(_FakeClient(self._view(210)))
        events = self.poll(_FakeClient(self._view(260, days_left="2026-12-14")))
        self.assertEqual([e.event_type for e in events], ["wb2api.expiry_soon"])
        self.assertEqual(self.poll(_FakeClient(self._view(260, days_left="2026-12-14"))), [])

    def test_below_alert_threshold_stays_quiet(self) -> None:
        events = self.poll(_FakeClient(self._view(45)))
        self.assertEqual(events, [])


class TestOpsAlerts(_WatchCase):
    def test_automation_partial_alerts_once_per_job(self) -> None:
        job = {
            "id": "auto-1",
            "state": "partial",
            "steps": [
                {"name": "checkin", "label": "全量签到", "status": "ok"},
                {"name": "keepalive", "label": "Token 保活", "status": "skipped"},
            ],
        }
        events = self.poll(_FakeClient(_credits_view(accounts=[]), ), _FakeOps(job=job))
        self.assertEqual([e.event_type for e in events], ["wb2api.automation_partial"])
        self.assertIn("Token 保活", events[0].summary)
        self.assertEqual(self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(job=job)), [])

    def test_completed_job_after_partial_reports_recovery(self) -> None:
        partial = {
            "id": "auto-1",
            "state": "partial",
            "steps": [{"name": "checkin", "status": "error"}],
        }
        self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(job=partial))
        done = {
            "id": "auto-2",
            "state": "done",
            "steps": [{"name": "checkin", "status": "ok"}],
        }
        events = self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(job=done))
        self.assertEqual([e.event_type for e in events], ["wb2api.automation_ok"])

    def test_running_job_is_silent(self) -> None:
        job = {"id": "auto-1", "state": "running", "steps": []}
        self.assertEqual(self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(job=job)), [])

    def test_revert_failure_alerts_once_per_stamp(self) -> None:
        failure = {"at": "2026-12-08T03:00:05+08:00", "error": "面板不可达（/panel/api/config）：URLError", "revert_at": "2026-12-08T03:00:00+08:00"}
        events = self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(failure=failure))
        self.assertEqual([e.event_type for e in events], ["wb2api.revert_failed"])
        self.assertEqual(events[0].severity, "error")
        self.assertIn("面板不可达", events[0].summary)
        self.assertEqual(self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(failure=failure)), [])

    def test_revert_failure_clears_when_resolved(self) -> None:
        failure = {"at": "2026-12-08T03:00:05+08:00", "error": "boom"}
        self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(failure=failure))
        self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(failure=None))
        # 同一失败再次出现（新的一次还原失败）仍然会报
        events = self.poll(_FakeClient(_credits_view(accounts=[])), _FakeOps(failure=failure))
        self.assertEqual([e.event_type for e in events], ["wb2api.revert_failed"])


class TestDisabled(_WatchCase):
    def test_disabled_config_does_nothing(self) -> None:
        client = _FakeClient(_credits_view(accounts=[]))
        events = poll_wb2api_alerts(self.store, Wb2apiConfig(), client, self.clock)  # type: ignore[arg-type]
        self.assertEqual(events, [])
        self.assertEqual(client.calls, 0)

    def test_state_is_persisted(self) -> None:
        self.poll(_FakeClient(_credits_view(accounts=[{"uid": "u-1", "nickname": "a", "credits": 10}])))
        raw = self.store.get_state(STATE_KEY)
        self.assertIsNotNone(raw)
        state = json.loads(raw or "{}")
        self.assertEqual(list(state["low_alerted"]), ["u-1"])
        self.assertEqual(list(WatchState.load(self.store).low_alerted), ["u-1"])


if __name__ == "__main__":
    unittest.main()
