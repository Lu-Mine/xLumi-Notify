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

    Handled families: ``workflow_run.completed`` (部署 + 发版工作流)、``release.published``、
    ``pull_request``（开/合并/关）与 ``issues``（开/关，默认只报新开）。
    """
    ev = event_name.strip().lower()
    if ev == "ping":
        return ("pong", None)
    if ev == "workflow_run":
        return _parse_workflow_run(payload=payload, config=config, clock=clock, delivery_id=delivery_id)
    if ev == "release":
        return _parse_release(payload=payload, config=config, clock=clock, delivery_id=delivery_id)
    if ev == "pull_request":
        return _parse_pull_request(payload=payload, config=config, clock=clock, delivery_id=delivery_id)
    if ev == "issues":
        return _parse_issues(payload=payload, config=config, clock=clock, delivery_id=delivery_id)
    return ("ignored:unsupported_event", None)


def _repo_and_rule(
    payload: dict[str, Any],
    config: AppConfig,
) -> tuple[str, GitHubRepoRule | None]:
    repo_obj = payload.get("repository")
    if not isinstance(repo_obj, dict):
        return ("ignored:malformed_payload", None)
    rule = _find_repo_rule(str(repo_obj.get("full_name") or "").strip(), config.github_repos)
    if rule is None:
        return ("ignored:repo_not_configured", None)
    return ("matched", rule)


def _is_release_run(run_obj: dict[str, Any], rule: GitHubRepoRule) -> bool:
    if rule.release_workflow_path:
        if _normalize_workflow_path(str(run_obj.get("path") or "")) == _normalize_workflow_path(
            rule.release_workflow_path
        ):
            return True
    if rule.release_workflow_name:
        name = str(run_obj.get("name") or "").strip().lower()
        if name and name == rule.release_workflow_name.strip().lower():
            return True
    return False


def _parse_workflow_run(
    *,
    payload: dict[str, Any],
    config: AppConfig,
    clock: Clock,
    delivery_id: str | None,
) -> tuple[str, NormalizedEvent | None]:
    action = str(payload.get("action") or "").strip().lower()
    if action != "completed":
        return ("ignored:action_not_completed", None)

    repo_tag, rule = _repo_and_rule(payload, config)
    if rule is None:
        return (repo_tag, None)
    run_obj = payload.get("workflow_run")
    if not isinstance(run_obj, dict):
        return ("ignored:malformed_payload", None)

    is_release = _is_release_run(run_obj, rule)
    workflow_path = _normalize_workflow_path(str(run_obj.get("path") or ""))
    if not is_release and workflow_path != _normalize_workflow_path(rule.workflow_path):
        return ("ignored:workflow_mismatch", None)

    # Tag-triggered runs carry head_branch=null: the run is still a deploy from this
    # repo's configured workflow, so label it "tag" instead of dropping it.
    branch = str(run_obj.get("head_branch") or "").strip()
    is_tag_run = not branch
    if is_tag_run:
        branch_label = "tag"
    elif branch != rule.branch and not is_release:
        return ("ignored:branch_mismatch", None)
    else:
        branch_label = branch

    conclusion = str(run_obj.get("conclusion") or "").strip().lower()
    if is_release:
        if conclusion == "success":
            event_type = "deploy.released"
            severity = "info"
            summary_prefix = "发版工作流成功"
        elif conclusion in FAILURE_CONCLUSIONS:
            event_type = "deploy.release_failed"
            severity = "error"
            summary_prefix = f"发版工作流失败（{conclusion}）"
        else:
            return ("ignored:conclusion_ignored", None)
    elif conclusion == "success":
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
    occurred_dt = _occurred(occurred_raw, clock)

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

    if event_type in ("deploy.succeeded", "deploy.released"):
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
            "workflow_name": str(run_obj.get("name") or ""),
            "kind": "release" if is_release else "deploy",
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


def _occurred(raw: Any, clock: Clock):
    try:
        return parse_iso_datetime(str(raw)) if raw else clock.now()
    except ValueError:
        return clock.now()


def _parse_release(
    *,
    payload: dict[str, Any],
    config: AppConfig,
    clock: Clock,
    delivery_id: str | None,
) -> tuple[str, NormalizedEvent | None]:
    action = str(payload.get("action") or "").strip().lower()
    if action != "published":
        return ("ignored:action_not_published", None)
    repo_tag, rule = _repo_and_rule(payload, config)
    if rule is None:
        return (repo_tag, None)
    release_obj = payload.get("release")
    if not isinstance(release_obj, dict):
        return ("ignored:malformed_payload", None)

    tag = str(release_obj.get("tag_name") or "").strip()
    release_name = _first_line(release_obj.get("name"), 80)
    release_id = release_obj.get("id")
    if release_id is None and not tag:
        return ("ignored:missing_release_id", None)
    key_part = release_id if release_id is not None else tag
    actor_obj = payload.get("sender")
    actor = str(actor_obj.get("login") or "").strip() if isinstance(actor_obj, dict) else ""
    prerelease = bool(release_obj.get("prerelease"))
    occurred_dt = _occurred(release_obj.get("published_at") or release_obj.get("created_at"), clock)
    body = _first_line(release_obj.get("body"), 100)
    summary_parts = ["发版发布", f"{rule.display_name} {tag}".strip()]
    if release_name:
        summary_parts.append(release_name)
    if body:
        summary_parts.append(body)
    return (
        "matched",
        NormalizedEvent(
            source_id="github-deploy",
            event_key=f"release:{rule.repo.lower()}:{key_part}",
            event_type="deploy.release_published",
            environment=rule.environment,
            severity="info",
            title=f"{rule.display_name} 发版 {tag}".strip(),
            summary=" · ".join(summary_parts),
            occurred_at=format_iso_datetime(occurred_dt),
            url=_safe_http_url(release_obj.get("html_url")) or _safe_http_url(rule.site_url),
            secondary_url=_safe_http_url(rule.site_url),
            source_delivery_id=delivery_id.strip() if isinstance(delivery_id, str) and delivery_id.strip() else None,
            meta={
                "repo": rule.repo,
                "display_name": rule.display_name,
                "kind": "release",
                "tag": tag,
                "release_name": release_name,
                "prerelease": prerelease,
                "actor": actor,
                "release_id": release_id,
            },
        ),
    )


def _collab_allowed(rule: GitHubRepoRule, kind: str) -> bool:
    return rule.collab_enabled and kind in rule.collab_events


def _parse_pull_request(
    *,
    payload: dict[str, Any],
    config: AppConfig,
    clock: Clock,
    delivery_id: str | None,
) -> tuple[str, NormalizedEvent | None]:
    repo_tag, rule = _repo_and_rule(payload, config)
    if rule is None:
        return (repo_tag, None)
    pr_obj = payload.get("pull_request")
    if not isinstance(pr_obj, dict):
        return ("ignored:malformed_payload", None)
    if not rule.collab_enabled:
        return ("ignored:collab_disabled", None)

    action = str(payload.get("action") or "").strip().lower()
    merged = bool(pr_obj.get("merged"))
    if action == "closed" and merged:
        kind = "pr_merged"
    elif action == "opened":
        kind = "pr_opened"
    elif action == "closed":
        kind = "pr_closed"
    else:
        return ("ignored:action_not_tracked", None)
    if not _collab_allowed(rule, kind):
        return ("ignored:collab_event_disabled", None)

    number = pr_obj.get("number")
    if number is None:
        return ("ignored:missing_number", None)
    title = _first_line(pr_obj.get("title"), 90)
    user_obj = pr_obj.get("user")
    author = str(user_obj.get("login") or "").strip() if isinstance(user_obj, dict) else ""
    actor_obj = payload.get("sender")
    actor = str(actor_obj.get("login") or "").strip() if isinstance(actor_obj, dict) else ""
    label = {"pr_merged": "PR 已合并", "pr_opened": "新 PR", "pr_closed": "PR 已关闭"}[kind]
    occurred_dt = _occurred(pr_obj.get("merged_at") or pr_obj.get("updated_at"), clock)
    event_type = f"collab.{kind}"
    return (
        "matched",
        NormalizedEvent(
            source_id="github-collab",
            event_key=f"pr:{rule.repo.lower()}:{number}:{kind}",
            event_type=event_type,
            environment=rule.environment,
            severity="info",
            title=f"{rule.display_name} {label} #{number}",
            summary=" · ".join(part for part in (label, title, f"@{author}" if author else "") if part),
            occurred_at=format_iso_datetime(occurred_dt),
            url=_safe_http_url(pr_obj.get("html_url")),
            secondary_url=_safe_http_url(rule.site_url),
            source_delivery_id=delivery_id.strip() if isinstance(delivery_id, str) and delivery_id.strip() else None,
            meta={
                "repo": rule.repo,
                "display_name": rule.display_name,
                "kind": kind,
                "number": number,
                "title": title,
                "author": author,
                "actor": actor,
                "merged": merged,
            },
        ),
    )


def _parse_issues(
    *,
    payload: dict[str, Any],
    config: AppConfig,
    clock: Clock,
    delivery_id: str | None,
) -> tuple[str, NormalizedEvent | None]:
    repo_tag, rule = _repo_and_rule(payload, config)
    if rule is None:
        return (repo_tag, None)
    issue_obj = payload.get("issue")
    if not isinstance(issue_obj, dict):
        return ("ignored:malformed_payload", None)
    if not rule.collab_enabled:
        return ("ignored:collab_disabled", None)
    if isinstance(issue_obj.get("pull_request"), dict):
        return ("ignored:issue_is_pull_request", None)

    action = str(payload.get("action") or "").strip().lower()
    if action == "opened":
        kind = "issue_opened"
    elif action == "closed":
        kind = "issue_closed"
    else:
        return ("ignored:action_not_tracked", None)
    if not _collab_allowed(rule, kind):
        return ("ignored:collab_event_disabled", None)

    number = issue_obj.get("number")
    if number is None:
        return ("ignored:missing_number", None)
    title = _first_line(issue_obj.get("title"), 90)
    user_obj = issue_obj.get("user")
    author = str(user_obj.get("login") or "").strip() if isinstance(user_obj, dict) else ""
    label = {"issue_opened": "新 Issue", "issue_closed": "Issue 已关闭"}[kind]
    occurred_dt = _occurred(issue_obj.get("updated_at") or issue_obj.get("created_at"), clock)
    return (
        "matched",
        NormalizedEvent(
            source_id="github-collab",
            event_key=f"issue:{rule.repo.lower()}:{number}:{kind}",
            event_type=f"collab.{kind}",
            environment=rule.environment,
            severity="info",
            title=f"{rule.display_name} {label} #{number}",
            summary=" · ".join(part for part in (label, title, f"@{author}" if author else "") if part),
            occurred_at=format_iso_datetime(occurred_dt),
            url=_safe_http_url(issue_obj.get("html_url")),
            secondary_url=_safe_http_url(rule.site_url),
            source_delivery_id=delivery_id.strip() if isinstance(delivery_id, str) and delivery_id.strip() else None,
            meta={
                "repo": rule.repo,
                "display_name": rule.display_name,
                "kind": kind,
                "number": number,
                "title": title,
                "author": author,
            },
        ),
    )
