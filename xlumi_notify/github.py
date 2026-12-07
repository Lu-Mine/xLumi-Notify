"""GitHub App webhook signature verification and workflow_run.completed parser."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from .clock import Clock, format_iso_datetime, parse_iso_datetime
from .models import AppConfig, GitHubRepoRule, NormalizedEvent


FAILURE_CONCLUSIONS = {
    "failure",
    "timed_out",
    "startup_failure",
    "action_required",
}


def compute_github_signature(secret: str, body: bytes) -> str:
    """Return the X-Hub-Signature-256 header value for raw payload bytes."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_github_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Verify GitHub X-Hub-Signature-256 header using constant-time comparison."""
    if not secret or not signature_header:
        return False
    provided = signature_header.strip()
    if not provided.startswith("sha256="):
        return False
    expected = compute_github_signature(secret, body)
    return hmac.compare_digest(expected, provided)


def _normalize_workflow_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _safe_http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if cleaned.startswith("https://") or cleaned.startswith("http://"):
        return cleaned
    return None


def _find_repo_rule(full_name: str, rules: tuple[GitHubRepoRule, ...]) -> GitHubRepoRule | None:
    needle = full_name.strip().lower()
    for rule in rules:
        if rule.repo.lower() == needle:
            return rule
    return None


def _first_line(text: Any, max_len: int = 120) -> str:
    if not isinstance(text, str):
        return ""
    line = text.strip().splitlines()[0].strip() if text.strip() else ""
    if len(line) > max_len:
        return line[: max_len - 1] + "…"
    return line


def parse_github_webhook(
    *,
    event_name: str,
    delivery_id: str | None,
    payload: dict[str, Any],
    config: AppConfig,
    clock: Clock,
) -> tuple[str, NormalizedEvent | None]:
    """Filter and normalize a GitHub webhook payload.

    Returns (status_tag, NormalizedEvent | None).
    """
    ev = event_name.strip().lower()
    if ev == "ping":
        return ("pong", None)
    if ev != "workflow_run":
        return ("ignored:unsupported_event", None)

    action = str(payload.get("action") or "").strip().lower()
    if action != "completed":
        return ("ignored:action_not_completed", None)

    repo_obj = payload.get("repository")
    run_obj = payload.get("workflow_run")
    if not isinstance(repo_obj, dict) or not isinstance(run_obj, dict):
        return ("ignored:malformed_payload", None)

    full_name = str(repo_obj.get("full_name") or "").strip()
    rule = _find_repo_rule(full_name, config.github_repos)
    if rule is None:
        return ("ignored:repo_not_configured", None)

    # Tag-triggered runs carry head_branch=null: the run is still a deploy from this
    # repo's configured workflow, so label it "tag" instead of dropping it.
    branch = str(run_obj.get("head_branch") or "").strip()
    is_tag_run = not branch
    if is_tag_run:
        branch_label = "tag"
    else:
        if branch != rule.branch:
            return ("ignored:branch_mismatch", None)
        branch_label = branch

    workflow_path = _normalize_workflow_path(str(run_obj.get("path") or ""))
    if workflow_path != _normalize_workflow_path(rule.workflow_path):
        return ("ignored:workflow_mismatch", None)

    conclusion = str(run_obj.get("conclusion") or "").strip().lower()
    if conclusion == "success":
        event_type = "deploy.succeeded"
        severity = "info"
        summary_prefix = "部署成功"
    elif conclusion in FAILURE_CONCLUSIONS:
        event_type = "deploy.failed"
        severity = "error"
        summary_prefix = f"部署失败（{conclusion}）"
    else:
        return ("ignored:conclusion_ignored", None)

    run_id = run_obj.get("id")
    if run_id is None:
        return ("ignored:missing_run_id", None)
    try:
        run_attempt = int(run_obj.get("run_attempt") or 1)
    except (TypeError, ValueError):
        run_attempt = 1

    # Key by (repo, run_id, run_attempt):
    # - GitHub redelivery / retry of the same attempt -> same key -> deduplicated
    # - Re-run of the same workflow_run (attempt 2, 3, ...) -> distinct key -> delivered
    event_key = f"workflow_run:{rule.repo.lower()}:{run_id}:attempt:{run_attempt}"

    run_url = _safe_http_url(run_obj.get("html_url"))
    site_url = _safe_http_url(rule.site_url)

    head_sha = str(run_obj.get("head_sha") or "").strip()
    short_sha = head_sha[:7] if head_sha else ""
    head_commit = run_obj.get("head_commit")
    commit_msg = _first_line(head_commit.get("message") if isinstance(head_commit, dict) else "")

    actor_obj = run_obj.get("triggering_actor") or run_obj.get("actor") or payload.get("sender")
    actor = str(actor_obj.get("login") or "").strip() if isinstance(actor_obj, dict) else ""

    occurred_raw = run_obj.get("updated_at") or run_obj.get("run_started_at")
    try:
        occurred_dt = parse_iso_datetime(str(occurred_raw)) if occurred_raw else clock.now()
    except ValueError:
        occurred_dt = clock.now()

    duration_seconds: int | None = None
    started_raw = run_obj.get("run_started_at")
    if started_raw and occurred_raw:
        try:
            started_dt = parse_iso_datetime(str(started_raw))
            delta = int((occurred_dt - started_dt).total_seconds())
            if delta >= 0:
                duration_seconds = delta
        except ValueError:
            duration_seconds = None

    if event_type == "deploy.succeeded":
        primary_url = site_url
        secondary_url = run_url
    else:
        primary_url = run_url
        secondary_url = site_url

    summary_parts = [summary_prefix, f"{rule.display_name} ({branch_label})"]
    if short_sha:
        summary_parts.append(short_sha)
    if commit_msg:
        summary_parts.append(commit_msg)

    event = NormalizedEvent(
        source_id="github-deploy",
        event_key=event_key,
        event_type=event_type,
        environment=rule.environment,
        severity=severity,
        title=f"{rule.display_name} ({branch_label})",
        summary=" · ".join(summary_parts),
        occurred_at=format_iso_datetime(occurred_dt),
        url=primary_url,
        secondary_url=secondary_url,
        source_delivery_id=delivery_id.strip() if isinstance(delivery_id, str) and delivery_id.strip() else None,
        meta={
            "repo": rule.repo,
            "display_name": rule.display_name,
            "branch": branch_label,
            "workflow_path": workflow_path,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "conclusion": conclusion,
            "commit_sha": short_sha,
            "commit_message": commit_msg,
            "actor": actor,
            "duration_seconds": duration_seconds,
        },
    )
    return ("matched", event)
