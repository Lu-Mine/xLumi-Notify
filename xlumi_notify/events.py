"""Unified business event ingestion API: source authentication, authorization, and payload hygiene."""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import re
from typing import Any

from .clock import Clock, format_iso_datetime, parse_iso_datetime
from .models import AppConfig, NormalizedEvent, SourceConfig


ALLOWED_SEVERITIES = {"info", "warning", "error", "recovery"}
ALLOWED_ENVIRONMENTS = {"prod", "staging", "dev", "local"}

# Guardrail matching project boundaries: never accept raw logs, bodies, OTPs, or credentials.
FORBIDDEN_KEYS = {
    "body",
    "content",
    "raw_log",
    "raw_logs",
    "logs",
    "log",
    "stdout",
    "stderr",
    "password",
    "passwd",
    "secret",
    "token",
    "cookie",
    "cookies",
    "otp",
    "code",
    "verification_code",
    "captcha",
    "email_body",
    "html",
}

EVENT_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


class AuthError(PermissionError):
    """Raised when source token is missing or invalid."""


class ForbiddenError(PermissionError):
    """Raised when an authenticated source attempts a disallowed event_type or monitor_id."""


class ValidationError(ValueError):
    """Raised when event payload violates schema or hygiene rules."""


def authenticate_source(headers: dict[str, str], config: AppConfig) -> SourceConfig:
    """Authenticate Bearer or X-Source-Token header against configured sources."""
    token = ""
    auth_header = headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    elif headers.get("x-source-token"):
        token = headers["x-source-token"].strip()

    if not token:
        raise AuthError("Missing source credentials (Authorization: Bearer <token> or X-Source-Token)")

    matched: SourceConfig | None = None
    for source in config.sources.values():
        if hmac.compare_digest(source.token, token):
            matched = source
    if matched is None:
        raise AuthError("Invalid source token")
    return matched


def authenticate_admin(headers: dict[str, str], config: AppConfig) -> None:
    if not config.admin_token:
        raise AuthError("Status API is disabled (ADMIN_TOKEN not configured)")
    token = ""
    auth_header = headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    elif headers.get("x-admin-token"):
        token = headers["x-admin-token"].strip()
    if not token or not hmac.compare_digest(config.admin_token, token):
        raise AuthError("Invalid admin token")


def _matches_pattern(value: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(value, pat) for pat in patterns)


def _clean_single_line(text: str, max_len: int) -> str:
    cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def _validate_url(raw: Any, field_name: str) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ValidationError(f"{field_name} must be a string URL")
    cleaned = raw.strip()
    if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        raise ValidationError(f"{field_name} must start with http:// or https://")
    if len(cleaned) > 512:
        raise ValidationError(f"{field_name} exceeds 512 characters")
    return cleaned


def _validate_meta(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError("meta must be a JSON object")
    if len(raw) > 10:
        raise ValidationError("meta cannot have more than 10 keys")
    result: dict[str, Any] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            raise ValidationError("meta keys must be non-empty strings")
        key_lower = k.strip().lower()
        if key_lower in FORBIDDEN_KEYS:
            raise ValidationError(f"meta key {k!r} is forbidden (do not send logs, bodies, OTPs, or secrets)")
        if isinstance(v, (str, int, float, bool)) or v is None:
            if isinstance(v, str) and len(v) > 160:
                raise ValidationError(f"meta[{k!r}] exceeds 160 characters")
            result[k.strip()] = v
        else:
            raise ValidationError(f"meta[{k!r}] must be a scalar primitive")
    return result


def parse_unified_event(
    payload: dict[str, Any],
    source: SourceConfig,
    clock: Clock,
) -> NormalizedEvent:
    """Validate and normalize a POST /api/v1/events request body."""
    if not isinstance(payload, dict):
        raise ValidationError("Request body must be a JSON object")

    for key in payload:
        if str(key).strip().lower() in FORBIDDEN_KEYS:
            raise ValidationError(
                f"Field {key!r} is forbidden: submit concise event metadata only (no bodies, logs, OTPs, or secrets)"
            )

    event_id = str(payload.get("event_id") or "").strip()
    if not event_id or not EVENT_ID_RE.match(event_id):
        raise ValidationError("event_id is required (1-128 chars: letters, digits, . _ : / -)")

    event_type = str(payload.get("event_type") or "").strip().lower()
    if not event_type or not EVENT_TYPE_RE.match(event_type):
        raise ValidationError("event_type is required (lowercase dot/dash identifier, e.g. backup.succeeded)")

    if not _matches_pattern(event_type, source.allowed_event_types):
        raise ForbiddenError(f"Source {source.source_id!r} is not allowed to emit event_type {event_type!r}")

    environment = str(payload.get("environment") or "prod").strip().lower()
    if environment not in ALLOWED_ENVIRONMENTS:
        raise ValidationError(f"environment must be one of {sorted(ALLOWED_ENVIRONMENTS)}")

    raw_summary = payload.get("summary")
    if not isinstance(raw_summary, str) or not raw_summary.strip():
        raise ValidationError("summary is required and must be a non-empty string")
    if len(raw_summary) > 500:
        raise ValidationError("summary exceeds 500 characters")
    summary = _clean_single_line(raw_summary, 500)

    raw_title = payload.get("title")
    if raw_title is None or raw_title == "":
        title = event_type
    elif isinstance(raw_title, str):
        if len(raw_title) > 120:
            raise ValidationError("title exceeds 120 characters")
        title = _clean_single_line(raw_title, 120)
    else:
        raise ValidationError("title must be a string")

    default_severity = "error" if event_type.endswith((".failed", ".down", ".error")) else (
        "recovery" if event_type.endswith(".recovered") else "info"
    )
    severity = str(payload.get("severity") or default_severity).strip().lower()
    if severity not in ALLOWED_SEVERITIES:
        raise ValidationError(f"severity must be one of {sorted(ALLOWED_SEVERITIES)}")

    occurred_raw = payload.get("occurred_at")
    if occurred_raw is None or occurred_raw == "":
        occurred_iso = format_iso_datetime(clock.now())
    elif isinstance(occurred_raw, str):
        try:
            occurred_iso = format_iso_datetime(parse_iso_datetime(occurred_raw))
        except ValueError as exc:
            raise ValidationError(f"Invalid occurred_at ISO-8601 timestamp: {occurred_raw!r}") from exc
    else:
        raise ValidationError("occurred_at must be an ISO-8601 string")

    monitor_raw = payload.get("monitor_id")
    monitor_id: str | None = None
    if monitor_raw is not None and monitor_raw != "":
        if not isinstance(monitor_raw, str):
            raise ValidationError("monitor_id must be a string")
        monitor_id = monitor_raw.strip()
        if source.allowed_monitors and monitor_id not in source.allowed_monitors:
            raise ForbiddenError(
                f"Source {source.source_id!r} is not allowed to report for monitor {monitor_id!r}"
            )
        if not source.allowed_monitors:
            raise ForbiddenError(f"Source {source.source_id!r} has no allowed monitors configured")

    url = _validate_url(payload.get("url"), "url")
    secondary_url = _validate_url(payload.get("secondary_url"), "secondary_url")
    meta = _validate_meta(payload.get("meta"))

    return NormalizedEvent(
        source_id=source.source_id,
        event_key=event_id,
        event_type=event_type,
        environment=environment,
        severity=severity,
        title=title,
        summary=summary,
        occurred_at=occurred_iso,
        url=url,
        secondary_url=secondary_url,
        meta=meta,
        monitor_id=monitor_id,
    )


DSM_EVENT_TYPE = "service.dsm_alert"


def parse_dsm_alert(
    payload: Any,
    source: SourceConfig,
    clock: Clock,
) -> NormalizedEvent:
    """Normalize a DSM (Synology) custom-webhook POST as one NAS alert event.

    DSM 的自定义 Webhook 只能发它自己的模板体（`@@TEXT@@` 之类的占位符替换完就是一个
    纯文本/JSON），既没有事件 id 也没有稳定字段，所以这里按文本内容自己造键：
    同一条告警重复推送会落到同一个 key 上被去重，措辞变了就是新告警。
    """
    if not isinstance(payload, dict):
        raise ValidationError("DSM payload must be a JSON object")

    if not _matches_pattern(DSM_EVENT_TYPE, source.allowed_event_types):
        raise ForbiddenError(
            f"Source {source.source_id!r} is not allowed to emit event_type {DSM_EVENT_TYPE!r}"
        )

    text = ""
    for key in ("text", "content", "message", "summary"):
        candidate = payload.get(key)
        if isinstance(candidate, str) and candidate.strip():
            text = candidate.strip()
            break
    if not text:
        raise ValidationError("text is required and must be a non-empty string")

    summary = _clean_single_line(text, 500)
    if not summary:
        raise ValidationError("text is required and must be a non-empty string")

    raw_title = payload.get("title")
    title = _clean_single_line(raw_title, 120) if isinstance(raw_title, str) else ""
    if not title:
        title = "NAS 告警"

    digest = hashlib.sha1(summary.encode("utf-8")).hexdigest()[:16]
    url = _validate_url(payload.get("url"), "url")
    meta: dict[str, Any] = {"project_id": "nas", "kind": "dsm"}
    origin = payload.get("source")
    if isinstance(origin, str) and origin.strip():
        meta["source"] = _clean_single_line(origin, 40)

    return NormalizedEvent(
        source_id=source.source_id,
        event_key=f"dsm:{digest}",
        event_type=DSM_EVENT_TYPE,
        environment="prod",
        severity="warning",
        title=title,
        summary=summary,
        occurred_at=format_iso_datetime(clock.now()),
        url=url,
        meta=meta,
    )

