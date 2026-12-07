"""Heartbeat / dead-man's-switch monitor state machine for scheduled jobs like Windows -> LumiNAS backup."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from .clock import Clock, format_iso_datetime, parse_iso_datetime
from .db import NotifyStore
from .dingtalk import render_dingtalk_payload
from .models import AppConfig, IngestResult, NormalizedEvent


SUCCESS_EVENT_TYPES = {"backup.succeeded", "heartbeat.ok"}
FAILURE_EVENT_TYPES = {"backup.failed", "heartbeat.failed"}


class MonitorNotFoundError(LookupError):
    """Raised when an event references an unknown monitor_id."""


class UnsupportedMonitorEventError(ValueError):
    """Raised when a monitor event has an unsupported event_type."""


def _state_label(kind: str | None, state: str) -> str:
    if kind == "overdue+failing":
        return "逾期后失败"
    if kind == "overdue" or state == "overdue":
        return "逾期"
    if kind == "failing" or state == "failing":
        return "失败"
    return state


def process_monitor_event(
    store: NotifyStore,
    event: NormalizedEvent,
    config: AppConfig,
    clock: Clock,
) -> IngestResult:
    """Process an incoming success/failure event for a configured monitor atomically."""
    monitor_id = event.monitor_id
    if not monitor_id:
        raise ValueError("process_monitor_event requires event.monitor_id")
    if event.event_type not in SUCCESS_EVENT_TYPES and event.event_type not in FAILURE_EVENT_TYPES:
        raise UnsupportedMonitorEventError(
            f"Unsupported monitor event_type {event.event_type!r}; expected one of "
            f"{sorted(SUCCESS_EVENT_TYPES | FAILURE_EVENT_TYPES)}"
        )

    now = clock.now()
    now_iso = format_iso_datetime(now)
    event_time = parse_iso_datetime(event.occurred_at)
    event_time_iso = format_iso_datetime(event_time)

    with store.transaction() as conn:
        dup = conn.execute(
            "SELECT id FROM events WHERE source_id = ? AND event_key = ?",
            (event.source_id, event.event_key),
        ).fetchone()
        if dup is not None:
            mon = conn.execute("SELECT state FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
            return IngestResult(
                status="duplicate",
                event_id=int(dup["id"]),
                reason="already_processed",
                monitor_state=str(mon["state"]) if mon is not None else None,
            )

        mon_row = conn.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
        if mon_row is None:
            raise MonitorNotFoundError(f"Unknown monitor_id: {monitor_id!r}")

        mon = dict(mon_row)
        state = str(mon["state"])
        monitor_name = str(mon["name"])
        threshold_sec = int(mon["expected_interval_seconds"]) + int(mon["grace_seconds"])
        threshold_delta = timedelta(seconds=threshold_sec)
        runbook_hint = str(mon["runbook_hint"] or "")
        action_url = event.url or (str(mon["action_url"]) if mon["action_url"] else None)

        if event.event_type in SUCCESS_EVENT_TYPES:
            prev_last_ok = parse_iso_datetime(str(mon["last_success_at"])) if mon["last_success_at"] else None
            effective_last_ok = (
                event_time if (prev_last_ok is None or event_time >= prev_last_ok) else prev_last_ok
            )
            effective_last_ok_iso = format_iso_datetime(effective_last_ok)

            if state == "initializing":
                conn.execute(
                    """
                    UPDATE monitors
                    SET state = 'healthy',
                        last_success_at = ?,
                        consecutive_failures = 0,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (effective_last_ok_iso, now_iso, monitor_id),
                )
                res = store.insert_event_in_tx(
                    conn,
                    event,
                    now=now,
                    payload=None,
                    max_attempts=config.max_delivery_attempts,
                    suppressed=True,
                    suppress_reason="monitor_initialized_silent",
                )
                return IngestResult(
                    status=res.status,
                    event_id=res.event_id,
                    reason=res.reason,
                    monitor_state="healthy",
                )

            if state == "healthy":
                conn.execute(
                    """
                    UPDATE monitors
                    SET last_success_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (effective_last_ok_iso, now_iso, monitor_id),
                )
                res = store.insert_event_in_tx(
                    conn,
                    event,
                    now=now,
                    payload=None,
                    max_attempts=config.max_delivery_attempts,
                    suppressed=True,
                    suppress_reason="heartbeat_ok_silent",
                )
                return IngestResult(
                    status=res.status,
                    event_id=res.event_id,
                    reason=res.reason,
                    monitor_state="healthy",
                )

            # Monitor is currently unhealthy ("overdue" or "failing").
            # Guard against out-of-order stale heartbeats.
            if mon["last_failure_at"] and event_time < parse_iso_datetime(str(mon["last_failure_at"])):
                res = store.insert_event_in_tx(
                    conn,
                    event,
                    now=now,
                    payload=None,
                    max_attempts=config.max_delivery_attempts,
                    suppressed=True,
                    suppress_reason="stale_success_before_failure",
                )
                return IngestResult(
                    status=res.status,
                    event_id=res.event_id,
                    reason=res.reason,
                    monitor_state=state,
                )

            if event_time + threshold_delta <= now:
                conn.execute(
                    """
                    UPDATE monitors
                    SET last_success_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (effective_last_ok_iso, now_iso, monitor_id),
                )
                res = store.insert_event_in_tx(
                    conn,
                    event,
                    now=now,
                    payload=None,
                    max_attempts=config.max_delivery_attempts,
                    suppressed=True,
                    suppress_reason="stale_success_still_overdue",
                )
                return IngestResult(
                    status=res.status,
                    event_id=res.event_id,
                    reason=res.reason,
                    monitor_state=state,
                )

            # Valid recovery from overdue / failing -> healthy!
            incident_seq = int(mon["incident_seq"])
            prev_kind = str(mon["incident_kind"]) if mon["incident_kind"] else None
            downtime_hours: float | None = None
            if mon["incident_opened_at"]:
                opened = parse_iso_datetime(str(mon["incident_opened_at"]))
                downtime_hours = round(max(0.0, (now - opened).total_seconds() / 3600.0), 1)

            conn.execute(
                """
                UPDATE monitors
                SET state = 'healthy',
                    last_success_at = ?,
                    consecutive_failures = 0,
                    incident_opened_at = NULL,
                    incident_kind = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (effective_last_ok_iso, now_iso, monitor_id),
            )

            # Record the original heartbeat key as processed so redeliveries are deduplicated.
            store.insert_event_in_tx(
                conn,
                event,
                now=now,
                payload=None,
                max_attempts=config.max_delivery_attempts,
                suppressed=True,
                suppress_reason="heartbeat_triggered_recovery",
            )

            recovery_meta: dict[str, Any] = dict(event.meta)
            recovery_meta.update(
                {
                    "monitor_name": monitor_name,
                    "previous_state": _state_label(prev_kind, state),
                    "incident_duration_hours": downtime_hours,
                    "incident_seq": incident_seq,
                }
            )
            recovery_event = NormalizedEvent(
                source_id=event.source_id,
                event_key=f"monitor:{monitor_id}:recovered:{incident_seq}",
                event_type="monitor.recovered",
                environment=str(mon["environment"]),
                severity="recovery",
                title=monitor_name,
                summary=event.summary,
                occurred_at=event_time_iso,
                url=action_url,
                meta=recovery_meta,
                monitor_id=monitor_id,
            )
            payload = render_dingtalk_payload(
                recovery_event,
                config.dingtalk,
                tz_offset_hours=config.display_tz_offset_hours,
            )
            rec_res = store.insert_event_in_tx(
                conn,
                recovery_event,
                now=now,
                payload=payload,
                max_attempts=config.max_delivery_attempts,
                suppressed=False,
            )
            return IngestResult(
                status=rec_res.status,
                event_id=rec_res.event_id,
                delivery_id=rec_res.delivery_id,
                reason="monitor_recovered",
                monitor_state="healthy",
            )

        # Failure event path (backup.failed / heartbeat.failed)
        consecutive = int(mon["consecutive_failures"]) + 1
        if state == "failing":
            # Already failing in the current incident: record but do not repeat-alert.
            conn.execute(
                """
                UPDATE monitors
                SET last_failure_at = ?,
                    last_failure_summary = ?,
                    consecutive_failures = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (event_time_iso, event.summary, consecutive, now_iso, monitor_id),
            )
            res = store.insert_event_in_tx(
                conn,
                event,
                now=now,
                payload=None,
                max_attempts=config.max_delivery_attempts,
                suppressed=True,
                suppress_reason="already_failing_suppressed",
            )
            return IngestResult(
                status=res.status,
                event_id=res.event_id,
                reason="already_failing_suppressed",
                monitor_state="failing",
            )

        if state == "overdue":
            incident_seq = int(mon["incident_seq"])
            incident_opened_at = str(mon["incident_opened_at"] or now_iso)
            incident_kind = "overdue+failing"
            reason = "overdue_then_failed"
        else:
            incident_seq = int(mon["incident_seq"]) + 1
            incident_opened_at = now_iso
            incident_kind = "failing"
            reason = "monitor_failed"

        conn.execute(
            """
            UPDATE monitors
            SET state = 'failing',
                last_failure_at = ?,
                last_failure_summary = ?,
                consecutive_failures = ?,
                incident_seq = ?,
                incident_opened_at = ?,
                incident_kind = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                event_time_iso,
                event.summary,
                consecutive,
                incident_seq,
                incident_opened_at,
                incident_kind,
                now_iso,
                monitor_id,
            ),
        )

        failure_meta: dict[str, Any] = dict(event.meta)
        failure_meta.update(
            {
                "monitor_name": monitor_name,
                "runbook_hint": runbook_hint,
                "incident_seq": incident_seq,
            }
        )
        failure_event = NormalizedEvent(
            source_id=event.source_id,
            event_key=event.event_key,
            event_type="monitor.failed",
            environment=str(mon["environment"]),
            severity="error",
            title=monitor_name,
            summary=event.summary,
            occurred_at=event_time_iso,
            url=action_url,
            meta=failure_meta,
            monitor_id=monitor_id,
        )
        payload = render_dingtalk_payload(
            failure_event,
            config.dingtalk,
            tz_offset_hours=config.display_tz_offset_hours,
        )
        res = store.insert_event_in_tx(
            conn,
            failure_event,
            now=now,
            payload=payload,
            max_attempts=config.max_delivery_attempts,
            suppressed=False,
        )
        return IngestResult(
            status=res.status,
            event_id=res.event_id,
            delivery_id=res.delivery_id,
            reason=reason,
            monitor_state="failing",
        )


def evaluate_monitors(store: NotifyStore, config: AppConfig, clock: Clock) -> list[IngestResult]:
    """Check all registered monitors for overdue heartbeats and enqueue alerts once per incident."""
    now = clock.now()
    now_iso = format_iso_datetime(now)
    results: list[IngestResult] = []

    with store.transaction() as conn:
        rows = conn.execute("SELECT * FROM monitors ORDER BY id ASC").fetchall()
        for row in rows:
            mon = dict(row)
            monitor_id = str(mon["id"])
            state = str(mon["state"])
            if state not in ("initializing", "healthy"):
                continue

            threshold_sec = int(mon["expected_interval_seconds"]) + int(mon["grace_seconds"])
            is_overdue = False
            elapsed_hours: float | None = None
            summary = ""

            if state == "initializing":
                armed_at = parse_iso_datetime(str(mon["armed_at"]))
                if now >= armed_at:
                    is_overdue = True
                    summary = "自首次接入起超过宽限期，仍未收到成功心跳"
            elif state == "healthy" and mon["last_success_at"]:
                last_ok = parse_iso_datetime(str(mon["last_success_at"]))
                deadline = last_ok + timedelta(seconds=threshold_sec)
                if now >= deadline:
                    is_overdue = True
                    elapsed_hours = round((now - last_ok).total_seconds() / 3600.0, 1)
                    summary = "超过计划周期与关机/登录补跑宽限，未收到最新成功心跳"

            if not is_overdue:
                continue

            new_seq = int(mon["incident_seq"]) + 1
            conn.execute(
                """
                UPDATE monitors
                SET state = 'overdue',
                    incident_seq = ?,
                    incident_opened_at = ?,
                    incident_kind = 'overdue',
                    updated_at = ?
                WHERE id = ?
                """,
                (new_seq, now_iso, now_iso, monitor_id),
            )

            overdue_event = NormalizedEvent(
                source_id=str(mon["source_id"]),
                event_key=f"monitor:{monitor_id}:overdue:{new_seq}",
                event_type="monitor.overdue",
                environment=str(mon["environment"]),
                severity="error",
                title=str(mon["name"]),
                summary=summary,
                occurred_at=now_iso,
                url=str(mon["action_url"]) if mon["action_url"] else None,
                meta={
                    "monitor_name": str(mon["name"]),
                    "last_success_at": mon["last_success_at"],
                    "elapsed_hours": elapsed_hours,
                    "threshold_hours": round(threshold_sec / 3600.0, 1),
                    "runbook_hint": str(mon["runbook_hint"] or ""),
                    "incident_seq": new_seq,
                },
                monitor_id=monitor_id,
            )
            payload = render_dingtalk_payload(
                overdue_event,
                config.dingtalk,
                tz_offset_hours=config.display_tz_offset_hours,
            )
            res = store.insert_event_in_tx(
                conn,
                overdue_event,
                now=now,
                payload=payload,
                max_attempts=config.max_delivery_attempts,
                suppressed=False,
            )
            results.append(
                IngestResult(
                    status=res.status,
                    event_id=res.event_id,
                    delivery_id=res.delivery_id,
                    reason="monitor_overdue",
                    monitor_state="overdue",
                )
            )
    return results
