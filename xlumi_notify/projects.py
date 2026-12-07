"""Project registry & progress writeback validation and auth helpers."""

from __future__ import annotations

import hmac
import re
from typing import Any

from .events import (
    FORBIDDEN_KEYS,
    AuthError,
    ForbiddenError,
    ValidationError,
    _clean_single_line,
    authenticate_admin,
)
from .models import AppConfig


ALLOWED_PROJECT_CATEGORIES = {"工作", "学习", "生活"}
ALLOWED_TRUTH_MODES = {"A", "B"}
ALLOWED_PROJECT_STATUSES = {"active", "paused", "done", "archived"}
ALLOWED_PROJECT_SOURCE_IDS = {"xlumi-apps"}

PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class ProjectNotFoundError(LookupError):
    """Raised when touching a project_id that is not registered."""


def authenticate_project_caller(headers: dict[str, str], config: AppConfig) -> str:
    """Allow xlumi-apps source token (Bearer / X-Source-Token) or admin token (X-Admin-Token / Bearer)."""
    if headers.get("x-admin-token"):
        authenticate_admin(headers, config)
        return "admin"

    token = ""
    auth_header = headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    elif headers.get("x-source-token"):
        token = headers["x-source-token"].strip()

    if not token:
        raise AuthError("Missing credentials (Authorization: Bearer <token>, X-Source-Token, or X-Admin-Token)")

    for source in config.sources.values():
        if hmac.compare_digest(source.token, token):
            if source.source_id not in ALLOWED_PROJECT_SOURCE_IDS:
                raise ForbiddenError(
                    f"Source {source.source_id!r} is not allowed to access projects API"
                )
            return source.source_id

    if config.admin_token and hmac.compare_digest(config.admin_token, token):
        return "admin"

    raise AuthError("Invalid project credentials")


def _check_forbidden_keys(payload: dict[str, Any]) -> None:
    for key in payload:
        if str(key).strip().lower() in FORBIDDEN_KEYS:
            raise ValidationError(f"Field {key!r} is forbidden in project payload")


def parse_project_register(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate POST /api/v1/projects request body."""
    if not isinstance(payload, dict):
        raise ValidationError("Request body must be a JSON object")
    _check_forbidden_keys(payload)

    project_id = str(payload.get("project_id") or "").strip()
    if not project_id or not PROJECT_ID_RE.match(project_id):
        raise ValidationError("project_id is required (1-64 chars: letters, digits, . _ -)")

    raw_name = payload.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValidationError("name is required and must be a non-empty string")
    if len(raw_name) > 120:
        raise ValidationError("name exceeds 120 characters")
    name = _clean_single_line(raw_name, 120)

    raw_path = payload.get("path", "")
    if raw_path is None:
        raw_path = ""
    if not isinstance(raw_path, str):
        raise ValidationError("path must be a string")
    if len(raw_path) > 260:
        raise ValidationError("path exceeds 260 characters")
    path = raw_path.strip()

    category = str(payload.get("category") or "").strip()
    if category not in ALLOWED_PROJECT_CATEGORIES:
        raise ValidationError(f"category must be one of {sorted(ALLOWED_PROJECT_CATEGORIES)}")

    truth_mode = str(payload.get("truth_mode") or "").strip().upper()
    if truth_mode not in ALLOWED_TRUTH_MODES:
        raise ValidationError(f"truth_mode must be one of {sorted(ALLOWED_TRUTH_MODES)}")

    raw_status = payload.get("status")
    status: str | None = None
    if raw_status is not None and raw_status != "":
        if not isinstance(raw_status, str):
            raise ValidationError("status must be a string")
        status = raw_status.strip().lower()
        if status not in ALLOWED_PROJECT_STATUSES:
            raise ValidationError(f"status must be one of {sorted(ALLOWED_PROJECT_STATUSES)}")

    raw_prefix = payload.get("todo_prefix", "")
    if raw_prefix is None:
        raw_prefix = ""
    if not isinstance(raw_prefix, str):
        raise ValidationError("todo_prefix must be a string")
    if len(raw_prefix) > 64:
        raise ValidationError("todo_prefix exceeds 64 characters")
    todo_prefix = _clean_single_line(raw_prefix, 64)

    raw_note = payload.get("note")
    note: str | None = None
    if raw_note is not None:
        if not isinstance(raw_note, str):
            raise ValidationError("note must be a string")
        if len(raw_note) > 500:
            raise ValidationError("note exceeds 500 characters")
        note = _clean_single_line(raw_note, 500)

    return {
        "project_id": project_id,
        "name": name,
        "path": path,
        "category": category,
        "truth_mode": truth_mode,
        "status": status,
        "todo_prefix": todo_prefix,
        "note": note,
    }


def parse_project_touch(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate POST /api/v1/projects/{id}/touch request body."""
    cleaned_id = project_id.strip()
    if not cleaned_id or not PROJECT_ID_RE.match(cleaned_id):
        raise ValidationError("Invalid project_id in path")
    if not isinstance(payload, dict):
        raise ValidationError("Request body must be a JSON object")
    _check_forbidden_keys(payload)

    raw_status = payload.get("status")
    status: str | None = None
    if raw_status is not None and raw_status != "":
        if not isinstance(raw_status, str):
            raise ValidationError("status must be a string")
        status = raw_status.strip().lower()
        if status not in ALLOWED_PROJECT_STATUSES:
            raise ValidationError(f"status must be one of {sorted(ALLOWED_PROJECT_STATUSES)}")

    raw_note = payload.get("note")
    note: str | None = None
    if raw_note is not None:
        if not isinstance(raw_note, str):
            raise ValidationError("note must be a string")
        if len(raw_note) > 500:
            raise ValidationError("note exceeds 500 characters")
        note = _clean_single_line(raw_note, 500)

    return {
        "project_id": cleaned_id,
        "status": status,
        "note": note,
    }
