"""SQLite persistence layer for events, durable delivery queue, and monitor state."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from .clock import format_iso_datetime
from .models import DeliveryRecord, IngestResult, MonitorConfig, NormalizedEvent, SendOutcome


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    event_type TEXT NOT NULL,
    environment TEXT NOT NULL,
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    url TEXT,
    secondary_url TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}',
    source_delivery_id TEXT,
    occurred_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    monitor_id TEXT,
    suppressed INTEGER NOT NULL DEFAULT 0,
    suppress_reason TEXT,
    UNIQUE(source_id, event_key)
);

CREATE INDEX IF NOT EXISTS idx_events_received_at ON events(received_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_monitor_id ON events(monitor_id);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL UNIQUE REFERENCES events(id) ON DELETE CASCADE,
    channel TEXT NOT NULL DEFAULT 'dingtalk',
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 8,
    next_attempt_at TEXT NOT NULL,
    last_error TEXT,
    last_http_status INTEGER,
    last_errcode INTEGER,
    sent_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_deliveries_due ON deliveries(status, next_attempt_at);

CREATE TABLE IF NOT EXISTS delivery_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id) ON DELETE CASCADE,
    attempt_no INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    http_status INTEGER,
    errcode INTEGER,
    errmsg TEXT,
    attempted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_delivery_attempts_delivery ON delivery_attempts(delivery_id);

CREATE TABLE IF NOT EXISTS monitors (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source_id TEXT NOT NULL,
    environment TEXT NOT NULL,
    expected_interval_seconds INTEGER NOT NULL,
    grace_seconds INTEGER NOT NULL,
    startup_grace_seconds INTEGER NOT NULL,
    runbook_hint TEXT NOT NULL DEFAULT '',
    action_url TEXT,
    state TEXT NOT NULL,
    armed_at TEXT NOT NULL,
    last_success_at TEXT,
    last_failure_at TEXT,
    last_failure_summary TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    incident_seq INTEGER NOT NULL DEFAULT 0,
    incident_opened_at TEXT,
    incident_kind TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    truth_mode TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    todo_prefix TEXT NOT NULL DEFAULT '',
    last_touched_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_projects_last_touched ON projects(last_touched_at DESC);

CREATE TABLE IF NOT EXISTS card_states (
    out_track_id TEXT PRIMARY KEY,
    event_id INTEGER,
    expanded INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


class NotifyStore:
    """Thread-safe SQLite store with WAL mode and crash-recoverable delivery queue."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            db_path,
            timeout=30.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE transactions
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            if self._db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL;")
                self._conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def recover_inflight_deliveries(self, now: datetime) -> int:
        """Move any deliveries interrupted mid-send back to pending after restart."""
        now_iso = format_iso_datetime(now)
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE deliveries
                SET status = 'pending',
                    next_attempt_at = ?,
                    updated_at = ?
                WHERE status = 'sending'
                """,
                (now_iso, now_iso),
            )
            return cur.rowcount

    def sync_monitors(self, monitors: tuple[MonitorConfig, ...], now: datetime) -> None:
        """Register configured monitors while preserving existing runtime state across restarts."""
        now_iso = format_iso_datetime(now)
        with self.transaction() as conn:
            for mon in monitors:
                existing = conn.execute("SELECT id FROM monitors WHERE id = ?", (mon.id,)).fetchone()
                if existing is None:
                    armed_at = format_iso_datetime(now + timedelta(seconds=mon.startup_grace_seconds))
                    conn.execute(
                        """
                        INSERT INTO monitors (
                            id, name, source_id, environment,
                            expected_interval_seconds, grace_seconds, startup_grace_seconds,
                            runbook_hint, action_url,
                            state, armed_at,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'initializing', ?, ?, ?)
                        """,
                        (
                            mon.id,
                            mon.name,
                            mon.source_id,
                            mon.environment,
                            mon.expected_interval_seconds,
                            mon.grace_seconds,
                            mon.startup_grace_seconds,
                            mon.runbook_hint,
                            mon.action_url,
                            armed_at,
                            now_iso,
                            now_iso,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE monitors
                        SET name = ?,
                            source_id = ?,
                            environment = ?,
                            expected_interval_seconds = ?,
                            grace_seconds = ?,
                            startup_grace_seconds = ?,
                            runbook_hint = ?,
                            action_url = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            mon.name,
                            mon.source_id,
                            mon.environment,
                            mon.expected_interval_seconds,
                            mon.grace_seconds,
                            mon.startup_grace_seconds,
                            mon.runbook_hint,
                            mon.action_url,
                            now_iso,
                            mon.id,
                        ),
                    )

    def insert_event_in_tx(
        self,
        conn: sqlite3.Connection,
        event: NormalizedEvent,
        *,
        now: datetime,
        payload: dict[str, Any] | None,
        max_attempts: int,
        suppressed: bool = False,
        suppress_reason: str | None = None,
    ) -> IngestResult:
        now_iso = format_iso_datetime(now)
        try:
            cur = conn.execute(
                """
                INSERT INTO events (
                    source_id, event_key, event_type, environment, severity,
                    title, summary, url, secondary_url, meta_json,
                    source_delivery_id, occurred_at, received_at,
                    monitor_id, suppressed, suppress_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.source_id,
                    event.event_key,
                    event.event_type,
                    event.environment,
                    event.severity,
                    event.title,
                    event.summary,
                    event.url,
                    event.secondary_url,
                    json.dumps(event.meta, ensure_ascii=False),
                    event.source_delivery_id,
                    event.occurred_at,
                    now_iso,
                    event.monitor_id,
                    1 if suppressed else 0,
                    suppress_reason,
                ),
            )
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM events WHERE source_id = ? AND event_key = ?",
                (event.source_id, event.event_key),
            ).fetchone()
            existing_id = int(row["id"]) if row is not None else None
            return IngestResult(
                status="duplicate",
                event_id=existing_id,
                reason="already_processed",
            )

        event_id = int(cur.lastrowid)
        if suppressed or payload is None:
            return IngestResult(
                status="suppressed",
                event_id=event_id,
                reason=suppress_reason or "suppressed",
            )

        d_cur = conn.execute(
            """
            INSERT INTO deliveries (
                event_id, channel, status, payload_json,
                attempts, max_attempts, next_attempt_at,
                created_at, updated_at
            ) VALUES (?, 'dingtalk', 'pending', ?, 0, ?, ?, ?, ?)
            """,
            (
                event_id,
                json.dumps(payload, ensure_ascii=False),
                max_attempts,
                now_iso,
                now_iso,
                now_iso,
            ),
        )
        return IngestResult(
            status="enqueued",
            event_id=event_id,
            delivery_id=int(d_cur.lastrowid),
        )

    def record_event_and_enqueue(
        self,
        event: NormalizedEvent,
        *,
        now: datetime,
        payload: dict[str, Any] | None,
        max_attempts: int,
        suppressed: bool = False,
        suppress_reason: str | None = None,
    ) -> IngestResult:
        with self.transaction() as conn:
            return self.insert_event_in_tx(
                conn,
                event,
                now=now,
                payload=payload,
                max_attempts=max_attempts,
                suppressed=suppressed,
                suppress_reason=suppress_reason,
            )

    def claim_next_due_delivery(self, now: datetime) -> DeliveryRecord | None:
        now_iso = format_iso_datetime(now)
        with self.transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM deliveries
                WHERE status = 'pending' AND next_attempt_at <= ?
                ORDER BY next_attempt_at ASC, id ASC
                LIMIT 1
                """,
                (now_iso,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'sending', updated_at = ?
                WHERE id = ?
                """,
                (now_iso, row["id"]),
            )
            return self._row_to_delivery(row, status_override="sending", updated_override=now_iso)

    def defer_delivery(self, delivery_id: int, *, next_attempt_at: datetime, now: datetime, reason: str) -> None:
        """Re-queue a delivery without consuming a retry attempt (e.g. local rate-limit pacing)."""
        now_iso = format_iso_datetime(now)
        next_iso = format_iso_datetime(next_attempt_at)
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'pending',
                    next_attempt_at = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (next_iso, reason, now_iso, delivery_id),
            )

    def complete_delivery_attempt(
        self,
        delivery_id: int,
        *,
        outcome: SendOutcome,
        now: datetime,
        retry_base_seconds: float,
        retry_max_seconds: float,
    ) -> str:
        """Record attempt outcome and transition delivery to sent, pending (backoff), or failed_permanent."""
        now_iso = format_iso_datetime(now)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT attempts, max_attempts FROM deliveries WHERE id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                return "missing"

            attempt_no = int(row["attempts"]) + 1
            max_attempts = int(row["max_attempts"])

            if outcome.ok:
                attempt_label = "ok"
                new_status = "sent"
                next_iso = now_iso
                sent_at = now_iso
                last_error = None
            elif outcome.retryable and attempt_no < max_attempts:
                attempt_label = "rate_limited" if outcome.rate_limited else "retryable_error"
                new_status = "pending"
                delay = min(retry_max_seconds, retry_base_seconds * (2 ** (attempt_no - 1)))
                if outcome.rate_limited:
                    delay = max(delay, 60.0)
                next_iso = format_iso_datetime(now + timedelta(seconds=delay))
                sent_at = None
                last_error = outcome.errmsg
            else:
                attempt_label = "retryable_error" if outcome.retryable else "permanent_error"
                new_status = "failed_permanent"
                next_iso = now_iso
                sent_at = None
                last_error = outcome.errmsg

            conn.execute(
                """
                INSERT INTO delivery_attempts (
                    delivery_id, attempt_no, outcome, http_status, errcode, errmsg, attempted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    attempt_no,
                    attempt_label,
                    outcome.http_status,
                    outcome.errcode,
                    outcome.errmsg,
                    now_iso,
                ),
            )
            conn.execute(
                """
                UPDATE deliveries
                SET status = ?,
                    attempts = ?,
                    next_attempt_at = ?,
                    last_error = ?,
                    last_http_status = ?,
                    last_errcode = ?,
                    sent_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_status,
                    attempt_no,
                    next_iso,
                    last_error,
                    outcome.http_status,
                    outcome.errcode,
                    sent_at,
                    now_iso,
                    delivery_id,
                ),
            )
            return new_status

    def get_monitor(self, monitor_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_monitors(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM monitors ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def list_events(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_event_by_id(self, event_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE id = ?",
                (event_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_delivery_payload_by_id(self, delivery_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM deliveries WHERE id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None or not row["payload_json"]:
                return None
            try:
                parsed = json.loads(str(row["payload_json"]))
            except json.JSONDecodeError:
                return None
            return parsed if isinstance(parsed, dict) else None

    def toggle_card_expanded(
        self,
        out_track_id: str,
        *,
        event_id: int | None,
        now: datetime,
    ) -> bool:
        """Flip card expanded state in SQLite and return the new boolean state."""
        now_iso = format_iso_datetime(now)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT expanded FROM card_states WHERE out_track_id = ?",
                (out_track_id,),
            ).fetchone()
            new_expanded = 0 if (row is not None and int(row["expanded"]) == 1) else 1
            if row is None:
                conn.execute(
                    """
                    INSERT INTO card_states (out_track_id, event_id, expanded, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (out_track_id, event_id, new_expanded, now_iso),
                )
            else:
                conn.execute(
                    """
                    UPDATE card_states
                    SET expanded = ?,
                        event_id = COALESCE(event_id, ?),
                        updated_at = ?
                    WHERE out_track_id = ?
                    """,
                    (new_expanded, event_id, now_iso, out_track_id),
                )
            return bool(new_expanded)

    def list_deliveries(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM deliveries ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_delivery_attempts(self, delivery_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM delivery_attempts WHERE delivery_id = ? ORDER BY attempt_no ASC",
                (delivery_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_health_summary(self) -> dict[str, Any]:
        with self._lock:
            pending = int(
                self._conn.execute(
                    "SELECT COUNT(*) AS c FROM deliveries WHERE status IN ('pending', 'sending')"
                ).fetchone()["c"]
            )
            failed = int(
                self._conn.execute(
                    "SELECT COUNT(*) AS c FROM deliveries WHERE status = 'failed_permanent'"
                ).fetchone()["c"]
            )
            sent = int(
                self._conn.execute(
                    "SELECT COUNT(*) AS c FROM deliveries WHERE status = 'sent'"
                ).fetchone()["c"]
            )
            unhealthy = int(
                self._conn.execute(
                    "SELECT COUNT(*) AS c FROM monitors WHERE state IN ('overdue', 'failing')"
                ).fetchone()["c"]
            )
            return {
                "deliveries_pending": pending,
                "deliveries_sent": sent,
                "deliveries_failed_permanent": failed,
                "monitors_unhealthy": unhealthy,
            }

    def upsert_project(
        self,
        *,
        project_id: str,
        name: str,
        path: str,
        category: str,
        truth_mode: str,
        status: str | None,
        todo_prefix: str,
        note: str | None,
        now: datetime,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently create or update a project record by project_id."""
        now_iso = format_iso_datetime(now)
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if existing is None:
                eff_status = status if status is not None else "active"
                eff_note = note if note is not None else ""
                conn.execute(
                    """
                    INSERT INTO projects (
                        project_id, name, path, category, truth_mode,
                        status, todo_prefix, last_touched_at, note,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        name,
                        path,
                        category,
                        truth_mode,
                        eff_status,
                        todo_prefix,
                        now_iso,
                        eff_note,
                        now_iso,
                        now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                return dict(row), True

            eff_status = status if status is not None else str(existing["status"])
            eff_note = note if note is not None else str(existing["note"])
            conn.execute(
                """
                UPDATE projects
                SET name = ?,
                    path = ?,
                    category = ?,
                    truth_mode = ?,
                    status = ?,
                    todo_prefix = ?,
                    last_touched_at = ?,
                    note = ?,
                    updated_at = ?
                WHERE project_id = ?
                """,
                (
                    name,
                    path,
                    category,
                    truth_mode,
                    eff_status,
                    todo_prefix,
                    now_iso,
                    eff_note,
                    now_iso,
                    project_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            return dict(row), False

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_projects(
        self,
        *,
        category: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM projects {where_sql} ORDER BY last_touched_at DESC, project_id ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def touch_project(
        self,
        project_id: str,
        *,
        note: str | None,
        status: str | None,
        now: datetime,
    ) -> dict[str, Any] | None:
        """Update last_touched_at and optional note/status for an existing project."""
        now_iso = format_iso_datetime(now)
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if existing is None:
                return None
            eff_status = status if status is not None else str(existing["status"])
            eff_note = note if note is not None else str(existing["note"])
            conn.execute(
                """
                UPDATE projects
                SET status = ?,
                    note = ?,
                    last_touched_at = ?,
                    updated_at = ?
                WHERE project_id = ?
                """,
                (eff_status, eff_note, now_iso, now_iso, project_id),
            )
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            return dict(row)

    @staticmethod
    def _row_to_delivery(
        row: sqlite3.Row,
        *,
        status_override: str | None = None,
        updated_override: str | None = None,
    ) -> DeliveryRecord:
        return DeliveryRecord(
            id=int(row["id"]),
            event_id=int(row["event_id"]),
            channel=str(row["channel"]),
            status=status_override or str(row["status"]),
            payload_json=str(row["payload_json"]),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            next_attempt_at=str(row["next_attempt_at"]),
            last_error=row["last_error"],
            last_http_status=row["last_http_status"],
            last_errcode=row["last_errcode"],
            sent_at=row["sent_at"],
            created_at=str(row["created_at"]),
            updated_at=updated_override or str(row["updated_at"]),
        )
