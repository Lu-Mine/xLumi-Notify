"""Monitor state machines: source-fed heartbeat dead-man's switch plus active HTTP probes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import socket
import ssl
import time
from typing import Any, Protocol
import urllib.error
import urllib.parse
import urllib.request

from .clock import Clock, format_iso_datetime, parse_iso_datetime
from .db import NotifyStore
from .dingtalk import render_dingtalk_payload
from .models import AppConfig, IngestResult, MonitorConfig, NormalizedEvent


SUCCESS_EVENT_TYPES = {"backup.succeeded", "heartbeat.ok"}
FAILURE_EVENT_TYPES = {"backup.failed", "heartbeat.failed"}

HEARTBEAT_KIND = "heartbeat"
PROBE_KIND = "probe"


@dataclass(frozen=True)
class ProbeResult:
    """One HTTP GET probe outcome: reachability, latency, and TLS certificate expiry."""

    ok: bool
    status_code: int | None = None
    latency_ms: int = 0
    error: str | None = None
    tls_days_left: int | None = None
    tls_not_after: str | None = None


class HttpProber(Protocol):
    def probe(self, url: str, *, timeout: float) -> ProbeResult:
        ...


def read_tls_expiry(url: str, *, timeout: float) -> tuple[int | None, str | None]:
    """Read the served certificate's notAfter; returns (days_left, YYYY-MM-DD) or (None, None)."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return (None, None)
    port = parsed.port or 443
    context = ssl.create_default_context()
    try:
        with socket.create_connection((parsed.hostname, port), timeout=timeout) as raw_sock:
            with context.wrap_socket(raw_sock, server_hostname=parsed.hostname) as tls_sock:
                cert = tls_sock.getpeercert()
    except (OSError, ssl.SSLError, ValueError):
        return (None, None)
    not_after = cert.get("notAfter") if isinstance(cert, dict) else None
    if not isinstance(not_after, str) or not not_after:
        return (None, None)
    try:
        expires_at = ssl.cert_time_to_seconds(not_after)
    except (ValueError, TypeError):
        return (None, None)
    days_left = int((expires_at - time.time()) // 86400)
    return (days_left, time.strftime("%Y-%m-%d", time.gmtime(expires_at)))


class UrllibHttpProber:
    """Timed GET probe built on the standard library (no third-party HTTP client)."""

    def probe(self, url: str, *, timeout: float) -> ProbeResult:
        started = time.monotonic()
        status_code: int | None = None
        error: str | None = None
        try:
            request = urllib.request.Request(
                url=url,
                headers={"User-Agent": "xLumi-Notify/0.1"},
                method="GET",
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status_code = int(response.status)
                response.read(1024)
        except urllib.error.HTTPError as exc:
            status_code = int(exc.code)
            error = f"HTTP {status_code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}".strip()
        latency_ms = int(round((time.monotonic() - started) * 1000))
        tls_days_left, tls_not_after = read_tls_expiry(url, timeout=timeout)
        return ProbeResult(
            ok=status_code is not None and 200 <= status_code < 400,
            status_code=status_code,
            latency_ms=latency_ms,
            error=error,
            tls_days_left=tls_days_left,
            tls_not_after=tls_not_after,
        )


def _probe_failure_detail(probe: ProbeResult) -> str:
    if probe.status_code is not None:
        return f"HTTP {probe.status_code}"
    return probe.error or "连接失败"


def _latest_probe_time(row: dict[str, Any]) -> datetime | None:
    candidates = [
        parse_iso_datetime(str(row[key]))
        for key in ("last_success_at", "last_failure_at")
        if row.get(key)
    ]
    return max(candidates) if candidates else None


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
    mon_cfg = next((m for m in config.monitors if m.id == monitor_id), None)
    if mon_cfg is not None and mon_cfg.kind == PROBE_KIND:
        raise UnsupportedMonitorEventError(
            f"Monitor {monitor_id!r} is a {PROBE_KIND} monitor probed by the service; "
            f"it does not accept inbound {event.event_type!r} events"
        )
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
                if mon_cfg is not None and mon_cfg.alert_on_success:
                    payload = render_dingtalk_payload(
                        event,
                        config.dingtalk,
                        tz_offset_hours=config.display_tz_offset_hours,
                    )
                    res = store.insert_event_in_tx(
                        conn,
                        event,
                        now=now,
                        payload=payload,
                        max_attempts=config.max_delivery_attempts,
                    )
                    return IngestResult(
                        status=res.status,
                        event_id=res.event_id,
                        delivery_id=res.delivery_id,
                        reason="heartbeat_ok_alert",
                        monitor_state="healthy",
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


def _emit_cert_expiring(
    store: NotifyStore,
    conn: Any,
    config: AppConfig,
    mon_cfg: MonitorConfig,
    probe: ProbeResult,
    *,
    now: datetime,
    now_iso: str,
) -> IngestResult | None:
    """Queue a service.cert_expiring alert once per certificate (deduped by notAfter date)."""
    days_left = probe.tls_days_left
    if days_left is None or days_left > mon_cfg.cert_expiry_days:
        return None
    probe_url = mon_cfg.probe_url or ""
    if days_left < 0:
        summary = f"{probe_url} 证书已过期 {-days_left} 天（{probe.tls_not_after or '未知'}）"
    else:
        summary = f"{probe_url} 证书剩余 {days_left} 天（{probe.tls_not_after or '未知'} 到期）"
    cert_event = NormalizedEvent(
        source_id=mon_cfg.source_id,
        event_key=f"monitor:{mon_cfg.id}:cert:{probe.tls_not_after or f'{days_left}d'}",
        event_type="service.cert_expiring",
        environment=mon_cfg.environment,
        severity="warning",
        title=mon_cfg.name,
        summary=summary,
        occurred_at=now_iso,
        url=probe_url or None,
        meta={
            "monitor_name": mon_cfg.name,
            "project_id": mon_cfg.project_id,
            "url": probe_url,
            "tls_days_left": days_left,
            "tls_not_after": probe.tls_not_after,
            "runbook_hint": mon_cfg.runbook_hint,
        },
        monitor_id=mon_cfg.id,
    )
    payload = render_dingtalk_payload(
        cert_event,
        config.dingtalk,
        tz_offset_hours=config.display_tz_offset_hours,
    )
    res = store.insert_event_in_tx(
        conn,
        cert_event,
        now=now,
        payload=payload,
        max_attempts=config.max_delivery_attempts,
    )
    return IngestResult(
        status=res.status,
        event_id=res.event_id,
        delivery_id=res.delivery_id,
        reason="service_cert_expiring",
        monitor_state="healthy",
    )


def _apply_probe_result(
    store: NotifyStore,
    config: AppConfig,
    mon_cfg: MonitorConfig,
    probe: ProbeResult,
    *,
    now: datetime,
    now_iso: str,
) -> list[IngestResult]:
    """Apply one probe outcome to monitor state and enqueue the alerts it warrants."""
    monitor_id = mon_cfg.id
    probe_url = mon_cfg.probe_url or ""
    results: list[IngestResult] = []

    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
        if row is None:
            return [IngestResult(status="ignored", reason="monitor_missing")]
        mon = dict(row)
        state = str(mon["state"])
        monitor_name = str(mon["name"])

        if probe.ok:
            conn.execute(
                """
                UPDATE monitors
                SET state = 'healthy',
                    last_success_at = ?,
                    consecutive_failures = 0,
                    updated_at = ?
                WHERE id = ?
                """,
                (now_iso, now_iso, monitor_id),
            )
            success_meta: dict[str, Any] = {
                "monitor_name": monitor_name,
                "project_id": mon_cfg.project_id,
                "url": probe_url,
                "status_code": probe.status_code,
                "latency_ms": probe.latency_ms,
                "tls_days_left": probe.tls_days_left,
            }
            if state in ("failing", "overdue"):
                incident_seq = int(mon["incident_seq"])
                downtime_hours: float | None = None
                if mon["incident_opened_at"]:
                    opened = parse_iso_datetime(str(mon["incident_opened_at"]))
                    downtime_hours = round(max(0.0, (now - opened).total_seconds() / 3600.0), 1)
                conn.execute(
                    """
                    UPDATE monitors
                    SET incident_opened_at = NULL,
                        incident_kind = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, monitor_id),
                )
                up_meta = dict(success_meta)
                up_meta.update(
                    {
                        "incident_duration_hours": downtime_hours,
                        "incident_seq": incident_seq,
                        "runbook_hint": mon_cfg.runbook_hint,
                    }
                )
                up_event = NormalizedEvent(
                    source_id=mon_cfg.source_id,
                    event_key=f"monitor:{monitor_id}:up:{incident_seq}",
                    event_type="service.up",
                    environment=mon_cfg.environment,
                    severity="recovery",
                    title=monitor_name,
                    summary=(
                        f"{probe_url} 已恢复（HTTP {probe.status_code}，{probe.latency_ms}ms）"
                        f"，中断 {downtime_hours}h" if downtime_hours is not None
                        else f"{probe_url} 已恢复（HTTP {probe.status_code}，{probe.latency_ms}ms）"
                    ),
                    occurred_at=now_iso,
                    url=probe_url or None,
                    meta=up_meta,
                    monitor_id=monitor_id,
                )
                payload = render_dingtalk_payload(
                    up_event,
                    config.dingtalk,
                    tz_offset_hours=config.display_tz_offset_hours,
                )
                res = store.insert_event_in_tx(
                    conn,
                    up_event,
                    now=now,
                    payload=payload,
                    max_attempts=config.max_delivery_attempts,
                )
                results.append(
                    IngestResult(
                        status=res.status,
                        event_id=res.event_id,
                        delivery_id=res.delivery_id,
                        reason="probe_recovered",
                        monitor_state="healthy",
                    )
                )
            elif mon_cfg.alert_on_success:
                ok_meta = {
                    "monitor_name": monitor_name,
                    "project_id": mon_cfg.project_id,
                    "probe_url": probe_url,
                    "latency_ms": probe.latency_ms,
                    "status_code": probe.status_code,
                    "tls_days_left": probe.tls_days_left,
                }
                ok_event = NormalizedEvent(
                    source_id=mon_cfg.source_id,
                    event_key=f"monitor:{monitor_id}:probe-ok:{now_iso[:13]}",
                    event_type="heartbeat.ok",
                    environment=mon_cfg.environment,
                    severity="info",
                    title=monitor_name,
                    summary=f"{probe_url} 探活正常（HTTP {probe.status_code}，{probe.latency_ms}ms）",
                    occurred_at=now_iso,
                    url=probe_url or None,
                    meta=ok_meta,
                    monitor_id=monitor_id,
                )
                payload = render_dingtalk_payload(
                    ok_event,
                    config.dingtalk,
                    tz_offset_hours=config.display_tz_offset_hours,
                )
                res = store.insert_event_in_tx(
                    conn,
                    ok_event,
                    now=now,
                    payload=payload,
                    max_attempts=config.max_delivery_attempts,
                )
                results.append(
                    IngestResult(
                        status=res.status,
                        event_id=res.event_id,
                        delivery_id=res.delivery_id,
                        reason="probe_ok_alert",
                        monitor_state="healthy",
                    )
                )
            else:
                results.append(
                    IngestResult(status="suppressed", reason="probe_ok_silent", monitor_state="healthy")
                )

            cert_result = _emit_cert_expiring(
                store,
                conn,
                config,
                mon_cfg,
                probe,
                now=now,
                now_iso=now_iso,
            )
            if cert_result is not None:
                results.append(cert_result)
            return results

        consecutive = int(mon["consecutive_failures"]) + 1
        failure_detail = _probe_failure_detail(probe)
        summary = (
            f"{probe_url} 探活失败（{failure_detail}），已连续 {consecutive} 次，"
            f"阈值 {mon_cfg.failure_threshold} 次"
        )
        conn.execute(
            """
            UPDATE monitors
            SET last_failure_at = ?,
                last_failure_summary = ?,
                consecutive_failures = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (now_iso, summary, consecutive, now_iso, monitor_id),
        )
        if state in ("failing", "overdue"):
            return [
                IngestResult(status="suppressed", reason="already_down_suppressed", monitor_state="failing")
            ]
        if consecutive < mon_cfg.failure_threshold:
            return [
                IngestResult(
                    status="suppressed",
                    reason="probe_failure_below_threshold",
                    monitor_state=state,
                )
            ]

        incident_seq = int(mon["incident_seq"]) + 1
        conn.execute(
            """
            UPDATE monitors
            SET state = 'failing',
                incident_seq = ?,
                incident_opened_at = ?,
                incident_kind = 'probe',
                updated_at = ?
            WHERE id = ?
            """,
            (incident_seq, now_iso, now_iso, monitor_id),
        )
        down_event = NormalizedEvent(
            source_id=mon_cfg.source_id,
            event_key=f"monitor:{monitor_id}:down:{incident_seq}",
            event_type="service.down",
            environment=mon_cfg.environment,
            severity="error",
            title=monitor_name,
            summary=summary,
            occurred_at=now_iso,
            url=probe_url or None,
            meta={
                "monitor_name": monitor_name,
                "project_id": mon_cfg.project_id,
                "url": probe_url,
                "status_code": probe.status_code,
                "latency_ms": probe.latency_ms,
                "tls_days_left": probe.tls_days_left,
                "consecutive_failures": consecutive,
                "runbook_hint": mon_cfg.runbook_hint,
                "incident_seq": incident_seq,
            },
            monitor_id=monitor_id,
        )
        payload = render_dingtalk_payload(
            down_event,
            config.dingtalk,
            tz_offset_hours=config.display_tz_offset_hours,
        )
        res = store.insert_event_in_tx(
            conn,
            down_event,
            now=now,
            payload=payload,
            max_attempts=config.max_delivery_attempts,
        )
        return [
            IngestResult(
                status=res.status,
                event_id=res.event_id,
                delivery_id=res.delivery_id,
                reason="probe_down",
                monitor_state="failing",
            )
        ]


def _evaluate_probe_monitors(
    store: NotifyStore,
    config: AppConfig,
    clock: Clock,
    prober: HttpProber,
) -> list[IngestResult]:
    """GET every due probe monitor; pacing comes from its last recorded probe time."""
    now = clock.now()
    now_iso = format_iso_datetime(now)
    monitor_cfgs = {mon.id: mon for mon in config.monitors}
    results: list[IngestResult] = []
    for row in store.list_monitors():
        mon_cfg = monitor_cfgs.get(str(row["id"]))
        if mon_cfg is None or mon_cfg.kind != PROBE_KIND or not mon_cfg.probe_url:
            continue
        last_probe_at = _latest_probe_time(row)
        if last_probe_at is not None:
            elapsed = (now - last_probe_at).total_seconds()
            if elapsed < mon_cfg.probe_interval_seconds:
                continue
        probe = prober.probe(mon_cfg.probe_url, timeout=mon_cfg.probe_timeout_seconds)
        results.extend(_apply_probe_result(store, config, mon_cfg, probe, now=now, now_iso=now_iso))
    return results


def evaluate_monitors(
    store: NotifyStore,
    config: AppConfig,
    clock: Clock,
    *,
    prober: HttpProber | None = None,
) -> list[IngestResult]:
    """Run active probes, then the heartbeat watchdog for overdue dead-man's switches."""
    probe_results = _evaluate_probe_monitors(store, config, clock, prober or UrllibHttpProber())
    heartbeat_results = _evaluate_heartbeat_monitors(store, config, clock)
    return probe_results + heartbeat_results


def _evaluate_heartbeat_monitors(store: NotifyStore, config: AppConfig, clock: Clock) -> list[IngestResult]:
    """Check source-fed monitors for overdue heartbeats and enqueue alerts once per incident."""
    monitor_cfgs = {mon.id: mon for mon in config.monitors}
    now = clock.now()
    now_iso = format_iso_datetime(now)
    results: list[IngestResult] = []

    with store.transaction() as conn:
        rows = conn.execute("SELECT * FROM monitors ORDER BY id ASC").fetchall()
        for row in rows:
            mon = dict(row)
            monitor_id = str(mon["id"])
            mon_cfg = monitor_cfgs.get(monitor_id)
            if mon_cfg is not None and mon_cfg.kind != HEARTBEAT_KIND:
                continue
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
