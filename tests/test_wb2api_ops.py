"""Tests for the wb2api ops layer: automation, pause schedule, expiry burn plan."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from xlumi_notify.clock import FakeClock
from xlumi_notify.db import NotifyStore
from xlumi_notify.models import AppConfig, Wb2apiConfig
from xlumi_notify.wb2api import _apply_dotted, Wb2apiError
from xlumi_notify.wb2api_ops import JOB_SNAPSHOT_KEY, STATE_KEY, Wb2apiOps, Wb2apiOpsError

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=TZ)

OVERVIEW = {
    "total": 3,
    "healthy": 3,
    "cooling": 0,
    "disabled": 0,
    "paused": 0,
    "version": "test",
    "uptime_sec": 100,
    "accounts": [
        {
            "uid": "u-1",
            "nickname": "lu-mine",
            "realm": "global",
            "credits": 790,
            "credits_expiry_buckets": [
                {"date": "2026-12-09", "remain": 30},
                {"date": "2026-12-13", "remain": 180},
                {"date": "2027-03-01", "remain": 500},
            ],
            "credits_earliest_expiry": "2026-12-09T09:00:00+08:00",
        },
        {
            "uid": "u-2",
            "nickname": "second",
            "realm": "cn",
            "credits": 800,
            "credits_expiry_buckets": [{"date": "2027-02-01", "remain": 800}],
        },
        {
            "uid": "u-3",
            "nickname": "third",
            "realm": "cn",
            "credits": 98,
            "credits_expiry_buckets": [],
        },
    ],
}

POOL_CONFIG = {
    "prefer_expiring": True,
    "reserve_credits": 10,
    "reserve_credits_by_realm": {"cn": 10, "global": 300},
    "account_daily_credit_limit_by_realm": {"cn": 0, "global": 29},
}

QUEUE_STATUS = {"running": False, "total": 0, "seq": 0, "items": []}


class _FakePanelClient:
    """Minimal stand-in for Wb2apiPanelClient covering the write primitives ops uses."""

    def __init__(self) -> None:
        self.enabled = True
        self.calls: list[tuple[str, Any]] = []
        self.pool = json.loads(json.dumps(POOL_CONFIG))
        self.busy_remaining: dict[str, int] = {}
        self.error: Wb2apiError | None = None

    # --- reads
    def raw_overview(self) -> dict[str, Any]:
        return json.loads(json.dumps(OVERVIEW))

    @staticmethod
    def _read(root: Any, key: str) -> tuple[bool, Any]:
        cursor = root
        for part in key.split("."):
            if not isinstance(cursor, dict) or part not in cursor:
                return (False, None)
            cursor = cursor[part]
        return (True, cursor)

    def read_pool_config(self, keys: list[str]) -> dict[str, dict[str, Any]]:
        out = {}
        for key in keys:
            present, value = self._read(self.pool, key)
            out[key] = {"present": present, "value": value}
        return out

    # --- writes
    def patch_pool_config(self, updates: dict[str, Any], *, allowed: set[str]) -> dict[str, Any]:
        self.calls.append(("patch_pool_config", dict(updates)))
        for key, value in updates.items():
            if not allowed:
                raise AssertionError("allowlist missing")
            _apply_dotted(self.pool, key, value)
        return {"ok": True, "restart_required": []}

    def _maybe_busy(self, action: str) -> None:
        remaining = self.busy_remaining.get(action, 0)
        if remaining > 0:
            self.busy_remaining[action] = remaining - 1
            raise Wb2apiError("面板繁忙：已有全量任务在执行中，请等待本轮完成后再触发", status=409, code="batch_busy")

    def _record(self, action: str, **extra: Any) -> dict[str, Any]:
        self._maybe_busy(action)
        if self.error is not None:
            raise self.error
        self.calls.append((action, extra or None))
        return {"ok": True, **extra}

    def pause_account(self, uid: str) -> dict[str, Any]:
        return self._record("pause_account", uid=uid)

    def resume_account(self, uid: str) -> dict[str, Any]:
        return self._record("resume_account", uid=uid)

    def checkin_all(self) -> dict[str, Any]:
        return self._record("checkin_all", started=True)

    def travel_all(self) -> dict[str, Any]:
        return self._record("travel_all", started=True)

    def activity_all(self) -> dict[str, Any]:
        return self._record("activity_all", started=True)

    def keepalive_all(self) -> dict[str, Any]:
        return self._record("keepalive_all", started=True)

    def balance_all(self) -> dict[str, Any]:
        return self._record("balance_all", accounts=[{"uid": "u-1"}, {"uid": "u-2"}, {"uid": "u-3"}])

    def tasks_scan(self) -> dict[str, Any]:
        return self._record("tasks_scan", pending_count=4, skipped_count=0, error_count=0)

    def tasks_run_queue(self, concurrency: int = 1) -> dict[str, Any]:
        return self._record("tasks_run_queue", started=True, total=4, seq=1, concurrency=concurrency)

    def tasks_queue_status(self) -> dict[str, Any]:
        return dict(QUEUE_STATUS)

    def usage(self, *, hours: int | None = None) -> dict[str, Any]:
        return {
            "by_realm": [
                {"model": "cn", "requests": 90, "credits": 50.0},
                {"model": "global", "requests": 0, "credits": 0.0},
            ]
        }

    def actions(self) -> list[str]:
        return [name for name, _ in self.calls]


class _OpsCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.store = NotifyStore(str(Path(self._td.name) / "ops.sqlite3"))
        self.addCleanup(self.store.close)
        self.clock = FakeClock(NOW)
        self.client = _FakePanelClient()
        self.ops = Wb2apiOps(
            config=AppConfig(
                wb2api=Wb2apiConfig(
                    base_url="http://127.0.0.1:8318",
                    api_key="k",
                    burn_reserve_credits=10,
                    automation_gate_wait_seconds=5.0,
                    automation_step_gap_seconds=0.0,
                ),
            ),
            store=self.store,
            clock=self.clock,
            client=self.client,  # type: ignore[arg-type]
            sleep_fn=lambda seconds: self.clock.advance(seconds=seconds),
        )


class TestPauseSchedule(_OpsCase):
    def test_dry_run_does_not_touch_the_panel(self) -> None:
        result = self.ops.pause_account(account="lu-mine", days=3, confirm=False)
        self.assertTrue(result["confirmation_required"])
        self.assertEqual(result["account"]["uid"], "u-1")
        self.assertIn("自动恢复", result["effect"])
        self.assertIn("**预检：暂停 lu-mine**", result["markdown"])
        self.assertEqual(self.client.calls, [])

    def test_pause_and_resume_carry_a_renderable_block(self) -> None:
        paused = self.ops.pause_account(account="lu-mine", days=2, confirm=True)
        self.assertIn("**已暂停 lu-mine**", paused["markdown"])
        resumed = self.ops.resume_account(account="lu-mine", confirm=True)
        self.assertIn("已恢复参与选号", resumed["markdown"])

    def test_pause_then_auto_resume_when_due(self) -> None:
        result = self.ops.pause_account(account="lu-mine", days=2, confirm=True, reason="出差")
        self.assertTrue(result["ok"])
        self.assertEqual(self.client.actions(), ["pause_account"])

        scheduled = self.ops.list_scheduled()
        self.assertEqual(len(scheduled["pauses"]), 1)
        self.assertAlmostEqual(scheduled["pauses"][0]["remaining_hours"], 48.0, places=1)
        self.assertEqual(scheduled["pauses"][0]["reason"], "出差")
        self.assertIn("暂停 1 个号", scheduled["summary"])

        self.assertEqual(self.ops.run_due(), [])
        self.clock.advance(days=2, hours=1)
        done = self.ops.run_due()
        self.assertEqual(len(done), 1)
        self.assertIn("恢复 lu-mine", done[0])
        self.assertIn("resume_account", self.client.actions())
        self.assertEqual(self.ops.list_scheduled()["pauses"], [])

    def test_pause_without_days_stays_until_manual_resume(self) -> None:
        self.ops.pause_account(account="second", days=0, confirm=True)
        self.clock.advance(days=30)
        self.assertEqual(self.ops.run_due(), [])
        self.assertEqual(len(self.ops.list_scheduled()["pauses"]), 1)
        resumed = self.ops.resume_account(account="second", confirm=True)
        self.assertTrue(resumed["ok"])
        self.assertEqual(self.ops.list_scheduled()["pauses"], [])

    def test_ambiguous_account_returns_candidates(self) -> None:
        with self.assertRaises(Wb2apiOpsError) as ctx:
            self.ops.pause_account(account="u", confirm=True)
        self.assertTrue(ctx.exception.candidates)
        self.assertEqual(self.client.calls, [])


class TestAutomation(_OpsCase):
    def test_dry_run_lists_default_steps(self) -> None:
        result = self.ops.automation(confirm=False)
        self.assertTrue(result["confirmation_required"])
        self.assertEqual(
            [step["name"] for step in result["steps"]],
            ["checkin", "travel", "activity", "keepalive", "growth", "balance"],
        )
        self.assertEqual(self.client.calls, [])

    def test_run_executes_steps_in_order_and_reports(self) -> None:
        result = self.ops.automation(confirm=True)
        self.assertTrue(result["started"])
        self._wait_job()
        job = self.ops.automation_status()
        self.assertEqual(job["state"], "done")
        self.assertEqual(
            self.client.actions(),
            [
                "checkin_all",
                "travel_all",
                "activity_all",
                "keepalive_all",
                "tasks_scan",
                "tasks_run_queue",
                "balance_all",
            ],
        )
        self.assertIn("扫描 4 项", job["steps"][4]["detail"])
        self.assertIn("自动化 done", job["markdown"])

    def test_step_subset_only_runs_asked_steps(self) -> None:
        self.ops.automation(confirm=True, steps=["balance"])
        self._wait_job()
        self.assertEqual(self.client.actions(), ["balance_all"])

    def test_busy_gate_is_retried_once(self) -> None:
        self.client.busy_remaining = {"checkin_all": 1}
        self.ops.automation(confirm=True, steps=["checkin"])
        self._wait_job()
        job = self.ops.automation_status()
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["steps"][0]["status"], "ok")

    def test_persistent_busy_gate_skips_step_without_killing_the_round(self) -> None:
        self.client.busy_remaining = {"keepalive_all": 5}
        self.ops.automation(confirm=True, steps=["checkin", "keepalive", "balance"])
        self._wait_job()
        job = self.ops.automation_status()
        self.assertEqual(job["state"], "partial")
        statuses = {step["name"]: step["status"] for step in job["steps"]}
        self.assertEqual(statuses["checkin"], "ok")
        self.assertEqual(statuses["keepalive"], "skipped")
        self.assertEqual(statuses["balance"], "ok")
        self.assertIn("面板闸门被占", job["steps"][1]["detail"])

    def test_second_round_is_refused_while_running(self) -> None:
        self.ops.automation(confirm=True)
        second = self.ops.automation(confirm=True)
        self._wait_job()
        self.assertFalse(second.get("ok", False)) if second.get("error") else None
        self.assertIn(second.get("error", ""), ("", "automation_already_running"))

    def _wait_job(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            thread = self.ops._job_thread  # noqa: SLF001 - 测试直接等线程收尾
            if thread is not None and not thread.is_alive():
                return
            time.sleep(0.01)
        self.fail("automation job did not finish in time")


class TestBurnExpiring(_OpsCase):
    def test_plan_computes_targets_and_threshold_changes(self) -> None:
        plan = self.ops.burn_expiring(days=7, confirm=False)
        self.assertTrue(plan["confirmation_required"])
        self.assertEqual(plan["expiring_total"], 210)
        self.assertEqual([row["uid"] for row in plan["targets"]], ["u-1"])
        keys = {change["key"] for change in plan["changes"]}
        self.assertIn("reserve_credits_by_realm.global", keys)
        self.assertIn("account_daily_credit_limit_by_realm.global", keys)
        self.assertIn("account_priority.u-1", keys)
        # 域日额度已经归零后，单号 override 不必再动（留空 = 不限）
        self.assertNotIn("account_daily_credit_limit_overrides.u-1", keys)
        self.assertIn("2026-12-14", plan["revert_at"])
        # global 域今天 0 请求：要如实说明「降阈值不等于烧得掉」
        self.assertIn("global 域今天没有请求", plan["constraint"])
        self.assertEqual(self.client.calls, [])

    def test_per_account_daily_override_is_cleared_when_present(self) -> None:
        self.client.pool["account_daily_credit_limit_overrides"] = {"u-1": 25}
        plan = self.ops.burn_expiring(days=7, confirm=False)
        overrides = [c for c in plan["changes"] if c["key"] == "account_daily_credit_limit_overrides.u-1"]
        self.assertEqual(overrides[0]["before"], 25)
        self.assertEqual(overrides[0]["after"], 0)

    def test_apply_then_due_revert_restores_previous_values(self) -> None:
        before = json.loads(json.dumps(self.client.pool))
        result = self.ops.burn_expiring(days=7, confirm=True)
        self.assertTrue(result["ok"])
        self.assertEqual(self.client.pool["reserve_credits_by_realm"]["global"], 10)
        self.assertEqual(self.client.pool["account_priority"]["u-1"], 1)
        self.assertEqual(self.client.pool["account_daily_credit_limit_by_realm"]["global"], 0)

        scheduled = self.ops.list_scheduled()
        self.assertIsNotNone(scheduled["overlay"])

        # 未到期不动
        self.assertEqual(self.ops.run_due(), [])
        self.assertEqual(self.client.pool["account_priority"]["u-1"], 1)

        self.clock.set("2026-12-15T04:00:00+08:00")
        done = self.ops.run_due()
        self.assertIn("还原到期阈值调度", done)
        self.assertEqual(self.client.pool, before)
        self.assertIsNone(self.ops.list_scheduled()["overlay"])

    def test_floor_skips_expiries_below_threshold(self) -> None:
        strict = Wb2apiOps(
            config=AppConfig(
                wb2api=Wb2apiConfig(
                    base_url="http://127.0.0.1:8318",
                    api_key="k",
                    burn_min_credits=500,
                )
            ),
            store=self.store,
            clock=self.clock,
            client=self.client,  # type: ignore[arg-type]
            sleep_fn=lambda seconds: None,
        )
        result = strict.burn_expiring(days=7, confirm=True)
        self.assertTrue(result["no_changes"])
        self.assertEqual(result["targets"], [])
        self.assertIn("低于 500 分", result["summary"])
        self.assertEqual(self.client.calls, [])

    def test_no_expiring_credits_short_circuits(self) -> None:
        self.client.raw_overview = lambda: {  # type: ignore[method-assign]
            "accounts": [{"uid": "u-9", "nickname": "idle", "realm": "cn", "credits": 10, "credits_expiry_buckets": []}]
        }
        result = self.ops.burn_expiring(confirm=True)
        self.assertEqual(result["error"], "nothing_expiring")
        self.assertEqual(self.client.calls, [])

    def test_manual_revert_also_resumes_ops_pauses(self) -> None:
        self.ops.pause_account(account="third", days=5, confirm=True)
        self.ops.burn_expiring(days=7, confirm=True)
        result = self.ops.revert(confirm=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["resumed"], ["third"])
        self.assertIn("account_priority.u-1", result["restored_keys"])

    def test_revert_dry_run_is_informative(self) -> None:
        self.ops.burn_expiring(days=7, confirm=True)
        plan = self.ops.revert(confirm=False)
        self.assertTrue(plan["confirmation_required"])
        self.assertTrue(plan["config_keys"])


class TestStateIsolation(_OpsCase):
    def test_state_survives_restart_of_ops_object(self) -> None:
        self.ops.pause_account(account="lu-mine", days=1, confirm=True)
        rebuilt = Wb2apiOps(
            config=AppConfig(wb2api=Wb2apiConfig(base_url="http://127.0.0.1:8318", api_key="k")),
            store=self.store,
            clock=self.clock,
            client=self.client,  # type: ignore[arg-type]
            sleep_fn=lambda _seconds: None,
        )
        pauses = rebuilt.list_scheduled()["pauses"]
        self.assertEqual(len(pauses), 1)
        self.assertEqual(pauses[0]["nickname"], "lu-mine")
        raw = json.loads(self.store.get_state(STATE_KEY) or "{}")
        self.assertIn("pauses", raw)

    def test_stale_snapshot_with_all_steps_ok_is_marked_done(self) -> None:
        self.store.set_state(
            JOB_SNAPSHOT_KEY,
            json.dumps(
                {
                    "id": "auto-finished",
                    "state": "running",
                    "started_at": "2026-12-08T05:55:04+08:00",
                    "updated_at": "2026-12-08T06:00:00+08:00",
                    "steps": [{"name": "checkin", "status": "ok"}, {"name": "balance", "status": "ok"}],
                }
            ),
            self.clock.now(),
        )
        self.clock.advance(hours=1)
        self.ops.run_due()
        self.assertEqual(self.ops.automation_status()["state"], "done")

    def test_stale_running_job_snapshot_is_marked_interrupted(self) -> None:
        self.store.set_state(
            JOB_SNAPSHOT_KEY,
            json.dumps(
                {
                    "id": "auto-old",
                    "state": "running",
                    "started_at": "2026-12-08T05:55:04+08:00",
                    "finished_at": None,
                    "steps": [{"name": "checkin", "status": "ok"}, {"name": "balance", "status": "pending"}],
                }
            ),
            self.clock.now(),
        )
        self.clock.advance(hours=3)
        self.ops.run_due()
        job = self.ops.automation_status()
        self.assertEqual(job["state"], "interrupted")
        self.assertTrue(job.get("finished_at"))

    def test_fresh_running_snapshot_is_left_alone(self) -> None:
        self.store.set_state(
            JOB_SNAPSHOT_KEY,
            json.dumps(
                {
                    "id": "auto-new",
                    "state": "running",
                    "started_at": "2026-12-08T11:59:00+08:00",
                    "updated_at": "2026-12-08T12:00:00+08:00",
                    "steps": [],
                }
            ),
            self.clock.now(),
        )
        self.ops.run_due()
        self.assertEqual(self.ops.automation_status()["state"], "running")

    def test_snapshot_updated_recently_is_not_flushed_by_old_start_time(self) -> None:
        """活着的作业会持续刷新 updated_at，即使它开始得很早也不能判定中断。"""
        self.store.set_state(
            JOB_SNAPSHOT_KEY,
            json.dumps(
                {
                    "id": "auto-long",
                    "state": "running",
                    "started_at": "2026-12-08T05:00:00+08:00",
                    "updated_at": "2026-12-08T11:59:30+08:00",
                    "steps": [],
                }
            ),
            self.clock.now(),
        )
        self.ops.run_due()
        self.assertEqual(self.ops.automation_status()["state"], "running")


if __name__ == "__main__":
    unittest.main()
