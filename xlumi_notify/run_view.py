"""Signed mobile-friendly GitHub Actions run detail view (/r/<token>).

Zero third-party dependencies:
- RS256 GitHub App JWT signed via system `openssl dgst -sha256 -sign`.
- Stateless HMAC-SHA256 signed URL tokens scoped to whitelisted repos.
- Clean mobile-first HTML rendered directly in DingTalk's in-app WebView (light/dark native).
"""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import hmac
import html
import json
import logging
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from .clock import format_display_time, parse_iso_datetime
from .models import AppConfig, GitHubRepoRule


logger = logging.getLogger("xlumi_notify.run_view")

TOKEN_DOMAIN = b"xlumi-notify-run-view-v1:"
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
LOG_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+")
MAX_LOG_DOWNLOAD_BYTES = 512 * 1024
MAX_EXCERPT_LINES = 36
MAX_EXCERPT_CHARS = 3600


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes | None:
    if not text or not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        return None
    pad = "=" * ((4 - (len(text) % 4)) % 4)
    try:
        return base64.urlsafe_b64decode(text + pad)
    except Exception:
        return None


def sign_run_token(secret: str, repo: str, run_id: int, attempt: int = 1) -> str:
    """Create a compact URL-safe HMAC-SHA256 signed token for (repo, run_id, attempt)."""
    payload_str = f"{repo.strip()}|{int(run_id)}|{max(1, int(attempt))}"
    payload_b64 = _b64u_encode(payload_str.encode("utf-8"))
    sig = hmac.new(
        secret.encode("utf-8"),
        TOKEN_DOMAIN + payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()[:16]
    return f"{payload_b64}.{_b64u_encode(sig)}"


def verify_run_token(secret: str, token: str) -> tuple[str, int, int] | None:
    """Verify signed token and return (repo, run_id, attempt) or None."""
    if not secret or not token or "." not in token:
        return None
    parts = token.strip().split(".")
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        TOKEN_DOMAIN + payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()[:16]
    provided_sig = _b64u_decode(sig_b64)
    if provided_sig is None or not hmac.compare_digest(expected_sig, provided_sig):
        return None
    raw_payload = _b64u_decode(payload_b64)
    if raw_payload is None:
        return None
    try:
        text = raw_payload.decode("utf-8")
        repo, run_id_s, attempt_s = text.split("|", 2)
        run_id = int(run_id_s)
        attempt = int(attempt_s)
    except (UnicodeDecodeError, ValueError):
        return None
    if "/" not in repo or run_id <= 0 or attempt <= 0:
        return None
    return (repo, run_id, attempt)


def build_mobile_run_url(
    public_base_url: str,
    secret: str,
    repo: str,
    run_id: Any,
    attempt: Any = 1,
) -> str | None:
    """Return https://<host>/r/<signed-token> when public_base_url and secret are configured."""
    base = (public_base_url or "").strip().rstrip("/")
    if not base or not secret or not repo or run_id is None:
        return None
    try:
        rid = int(run_id)
        att = max(1, int(attempt or 1))
    except (TypeError, ValueError):
        return None
    if rid <= 0 or "/" not in repo:
        return None
    token = sign_run_token(secret, repo, rid, att)
    return f"{base}/r/{token}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def extract_error_excerpt(raw_log: str) -> str:
    """Extract concise failure context from a GitHub Actions job log."""
    cleaned_lines: list[str] = []
    for raw in raw_log.splitlines():
        line = ANSI_ESCAPE_RE.sub("", raw).rstrip("\r")
        line = LOG_TS_RE.sub("", line)
        if not line.strip():
            continue
        cleaned_lines.append(line)

    if not cleaned_lines:
        return ""

    # Prefer lines around explicit ##[error] markers when present.
    error_indices = [
        idx
        for idx, line in enumerate(cleaned_lines)
        if "##[error]" in line or "Error:" in line or "FAILED" in line or "exit code" in line.lower()
    ]
    selected: list[str] = []
    if error_indices:
        first_err = max(0, error_indices[0] - 4)
        last_err = min(len(cleaned_lines), error_indices[-1] + 6)
        window = cleaned_lines[first_err:last_err]
        if len(window) > MAX_EXCERPT_LINES:
            selected = window[-MAX_EXCERPT_LINES:]
        else:
            selected = window
    else:
        selected = cleaned_lines[-MAX_EXCERPT_LINES:]

    out_lines: list[str] = []
    total_chars = 0
    for line in selected:
        display = line.replace("##[error]", "[error] ").replace("##[warning]", "[warn] ")
        if len(display) > 260:
            display = display[:257] + "..."
        if total_chars + len(display) + 1 > MAX_EXCERPT_CHARS:
            break
        out_lines.append(display)
        total_chars += len(display) + 1
    return "\n".join(out_lines)


def _calc_duration_seconds(started_at: str | None, completed_at: str | None) -> int | None:
    if not started_at or not completed_at:
        return None
    try:
        s = parse_iso_datetime(started_at)
        e = parse_iso_datetime(completed_at)
        delta = int((e - s).total_seconds())
        return delta if delta >= 0 else None
    except ValueError:
        return None


def _format_duration(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "-"
    if seconds < 60:
        return f"{seconds}s"
    mins, secs = divmod(seconds, 60)
    if mins < 60:
        return f"{mins}m {secs}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h {mins}m"


class GitHubRunClient:
    """Minimal GitHub App Actions API client using system openssl for RS256 JWT signing."""

    def __init__(
        self,
        *,
        app_id: str,
        private_key_path: str,
        installation_id: str = "",
        api_base: str = "https://api.github.com",
        timeout_seconds: float = 8.0,
    ) -> None:
        self._app_id = app_id.strip()
        self._key_path = private_key_path.strip()
        self._installation_id = installation_id.strip()
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout_seconds
        self._lock = threading.Lock()
        self._cached_token: str | None = None
        self._token_expires_mono: float = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self._app_id and self._key_path and Path(self._key_path).is_file())

    def _build_jwt(self) -> str:
        now = int(time.time())
        header = _b64u_encode(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("ascii"))
        payload = _b64u_encode(
            json.dumps({"iat": now - 60, "exp": now + 300, "iss": self._app_id}, separators=(",", ":")).encode(
                "ascii"
            )
        )
        signing_input = f"{header}.{payload}".encode("ascii")
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", self._key_path],
            input=signing_input,
            capture_output=True,
            check=True,
            timeout=5,
        )
        return f"{header}.{payload}.{_b64u_encode(proc.stdout)}"

    def _gh_json(self, path: str, token: str, *, method: str = "GET") -> Any:
        url = f"{self._api_base}{path}"
        req = urllib.request.Request(
            url=url,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "xLumi-Notify/0.1",
            },
        )
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {}

    def _gh_json_with_retry(self, path: str, *, method: str = "GET") -> Any:
        token = self._get_installation_token(force_refresh=False)
        try:
            return self._gh_json(path, token, method=method)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                token = self._get_installation_token(force_refresh=True)
                return self._gh_json(path, token, method=method)
            raise

    def _get_installation_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            now_mono = time.monotonic()
            if not force_refresh and self._cached_token and now_mono < (self._token_expires_mono - 120.0):
                return self._cached_token

            jwt_token = self._build_jwt()
            inst_id = self._installation_id
            if not inst_id:
                insts = self._gh_json("/app/installations", jwt_token)
                if not isinstance(insts, list) or not insts:
                    raise RuntimeError("No GitHub App installations found")
                inst_id = str(insts[0]["id"])
                self._installation_id = inst_id

            tok_resp = self._gh_json(
                f"/app/installations/{inst_id}/access_tokens",
                jwt_token,
                method="POST",
            )
            token = str(tok_resp.get("token") or "")
            if not token:
                raise RuntimeError("GitHub installation access token missing in response")
            self._cached_token = token
            # GitHub installation tokens live 60 minutes.
            self._token_expires_mono = time.monotonic() + 3300.0
            return token

    def _fetch_job_log_excerpt(self, repo: str, job_id: int, token: str) -> str:
        url = f"{self._api_base}/repos/{repo}/actions/jobs/{job_id}/logs"
        opener = urllib.request.build_opener(_NoRedirectHandler)
        req = urllib.request.Request(
            url=url,
            method="GET",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "xLumi-Notify/0.1",
            },
        )
        blob_url = ""
        try:
            with opener.open(req, timeout=self._timeout) as resp:
                raw = resp.read(MAX_LOG_DOWNLOAD_BYTES).decode("utf-8", errors="replace")
                return extract_error_excerpt(raw)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                blob_url = str(exc.headers.get("Location") or "")
            else:
                logger.info("Job %s log fetch returned HTTP %s", job_id, exc.code)
                return ""
        except Exception as exc:
            logger.info("Job %s log fetch error: %s", job_id, exc)
            return ""

        if not blob_url.startswith("https://"):
            return ""
        try:
            # Fetch the pre-signed Azure Blob log URL WITHOUT the GitHub Authorization header.
            blob_req = urllib.request.Request(
                url=blob_url,
                method="GET",
                headers={"User-Agent": "xLumi-Notify/0.1"},
            )
            with urllib.request.urlopen(blob_req, timeout=self._timeout) as blob_resp:
                raw = blob_resp.read(MAX_LOG_DOWNLOAD_BYTES).decode("utf-8", errors="replace")
                return extract_error_excerpt(raw)
        except Exception as exc:
            logger.info("Job %s signed log blob fetch error: %s", job_id, exc)
            return ""

    def fetch_run_detail(self, repo: str, run_id: int, attempt: int = 1) -> dict[str, Any]:
        token = self._get_installation_token(force_refresh=False)
        try:
            run_data = self._gh_json(f"/repos/{repo}/actions/runs/{run_id}", token)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                token = self._get_installation_token(force_refresh=True)
                run_data = self._gh_json(f"/repos/{repo}/actions/runs/{run_id}", token)
            else:
                raise

        jobs_data: dict[str, Any]
        try:
            jobs_data = self._gh_json(
                f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=50",
                token,
            )
        except urllib.error.HTTPError:
            jobs_data = self._gh_json(
                f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=50",
                token,
            )

        jobs_out: list[dict[str, Any]] = []
        failed_log_budget = 2
        for job in jobs_data.get("jobs", []):
            if not isinstance(job, dict):
                continue
            j_conclusion = str(job.get("conclusion") or job.get("status") or "").lower()
            steps_out: list[dict[str, Any]] = []
            for st in job.get("steps", []):
                if not isinstance(st, dict):
                    continue
                s_conc = str(st.get("conclusion") or st.get("status") or "").lower()
                steps_out.append(
                    {
                        "number": st.get("number"),
                        "name": str(st.get("name") or ""),
                        "conclusion": s_conc,
                        "duration": _calc_duration_seconds(st.get("started_at"), st.get("completed_at")),
                    }
                )

            error_excerpt = ""
            if j_conclusion in ("failure", "timed_out", "startup_failure") and failed_log_budget > 0:
                job_id = job.get("id")
                if isinstance(job_id, int):
                    error_excerpt = self._fetch_job_log_excerpt(repo, job_id, token)
                    failed_log_budget -= 1

            jobs_out.append(
                {
                    "id": job.get("id"),
                    "name": str(job.get("name") or "Job"),
                    "conclusion": j_conclusion,
                    "duration": _calc_duration_seconds(job.get("started_at"), job.get("completed_at")),
                    "steps": steps_out,
                    "error_excerpt": error_excerpt,
                }
            )

        head_commit = run_data.get("head_commit") if isinstance(run_data.get("head_commit"), dict) else {}
        actor_obj = run_data.get("triggering_actor") or run_data.get("actor") or {}
        started_at = run_data.get("run_started_at") or run_data.get("created_at")
        updated_at = run_data.get("updated_at")
        return {
            "repo": repo,
            "run_id": run_id,
            "attempt": int(run_data.get("run_attempt") or attempt),
            "workflow_name": str(run_data.get("name") or "Deploy"),
            "status": str(run_data.get("status") or "").lower(),
            "conclusion": str(run_data.get("conclusion") or run_data.get("status") or "").lower(),
            "branch": str(run_data.get("head_branch") or "-"),
            "commit_sha": str(run_data.get("head_sha") or "")[:7],
            "commit_message": str(head_commit.get("message") or run_data.get("display_title") or "").strip(),
            "actor": str(actor_obj.get("login") or "-") if isinstance(actor_obj, dict) else "-",
            "event": str(run_data.get("event") or ""),
            "started_at": started_at,
            "updated_at": updated_at,
            "duration": _calc_duration_seconds(started_at, updated_at),
            "html_url": str(run_data.get("html_url") or f"https://github.com/{repo}/actions/runs/{run_id}"),
            "jobs": jobs_out,
        }

    def fetch_repo_activity(self, repo: str, *, limit: int = 5) -> dict[str, Any]:
        """Fetch recent commits, Actions runs, open PRs, and open issues for a repo.

        Gracefully degrades individual sections when the GitHub App lacks optional scopes
        (e.g. contents/issues/pull_requests read on private repos).
        """
        per_page = max(1, min(15, int(limit)))
        warnings: list[str] = []

        # 1. Recent Actions workflow runs
        workflow_runs: list[dict[str, Any]] = []
        raw_runs: list[dict[str, Any]] = []
        try:
            runs_resp = self._gh_json_with_retry(f"/repos/{repo}/actions/runs?per_page={per_page}")
            if isinstance(runs_resp, dict) and isinstance(runs_resp.get("workflow_runs"), list):
                raw_runs = [r for r in runs_resp["workflow_runs"] if isinstance(r, dict)]
            for r in raw_runs[:per_page]:
                head_commit = r.get("head_commit") if isinstance(r.get("head_commit"), dict) else {}
                msg = str(head_commit.get("message") or r.get("display_title") or "").strip().splitlines()[0] if (
                    head_commit.get("message") or r.get("display_title")
                ) else ""
                workflow_runs.append(
                    {
                        "run_id": r.get("id"),
                        "name": str(r.get("name") or ""),
                        "branch": str(r.get("head_branch") or ""),
                        "status": str(r.get("status") or ""),
                        "conclusion": str(r.get("conclusion") or r.get("status") or ""),
                        "commit_sha": str(r.get("head_sha") or "")[:7],
                        "commit_message": msg[:120],
                        "updated_at": str(r.get("updated_at") or ""),
                        "html_url": str(r.get("html_url") or ""),
                    }
                )
        except urllib.error.HTTPError as exc:
            warnings.append(f"actions_runs: HTTP {exc.code}")

        # 2. Recent commits (fallback to head_commit from workflow runs if 403 on private repo)
        commits: list[dict[str, Any]] = []
        commits_source = "commits_api"
        try:
            commits_resp = self._gh_json_with_retry(f"/repos/{repo}/commits?per_page={per_page}")
            if isinstance(commits_resp, list):
                for c in commits_resp[:per_page]:
                    if not isinstance(c, dict):
                        continue
                    commit_obj = c.get("commit") if isinstance(c.get("commit"), dict) else {}
                    author_obj = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
                    gh_author = c.get("author") if isinstance(c.get("author"), dict) else {}
                    raw_msg = str(commit_obj.get("message") or "").strip()
                    first_line = raw_msg.splitlines()[0] if raw_msg else ""
                    commits.append(
                        {
                            "sha": str(c.get("sha") or "")[:7],
                            "message": first_line[:140],
                            "author": str(gh_author.get("login") or author_obj.get("name") or ""),
                            "date": str(author_obj.get("date") or ""),
                            "html_url": str(c.get("html_url") or ""),
                        }
                    )
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                commits_source = "workflow_runs_fallback"
                warnings.append("commits: 403（私有仓库需 GitHub App 开启 contents:read，已从近期 Actions 记录提取提交摘要）")
                seen_shas: set[str] = set()
                for r in raw_runs:
                    sha = str(r.get("head_sha") or "")[:7]
                    if not sha or sha in seen_shas:
                        continue
                    seen_shas.add(sha)
                    hc = r.get("head_commit") if isinstance(r.get("head_commit"), dict) else {}
                    hc_author = hc.get("author") if isinstance(hc.get("author"), dict) else {}
                    raw_msg = str(hc.get("message") or r.get("display_title") or "").strip()
                    commits.append(
                        {
                            "sha": sha,
                            "message": (raw_msg.splitlines()[0] if raw_msg else "")[:140],
                            "author": str(hc_author.get("name") or ""),
                            "date": str(hc.get("timestamp") or r.get("updated_at") or ""),
                            "html_url": f"https://github.com/{repo}/commit/{sha}",
                        }
                    )
                    if len(commits) >= per_page:
                        break
            else:
                warnings.append(f"commits: HTTP {exc.code}")

        # 3. Open PRs
        open_prs: list[dict[str, Any]] = []
        try:
            prs_resp = self._gh_json_with_retry(f"/repos/{repo}/pulls?state=open&per_page={per_page}")
            if isinstance(prs_resp, list):
                for pr in prs_resp[:per_page]:
                    if not isinstance(pr, dict):
                        continue
                    user_obj = pr.get("user") if isinstance(pr.get("user"), dict) else {}
                    open_prs.append(
                        {
                            "number": pr.get("number"),
                            "title": str(pr.get("title") or "")[:140],
                            "author": str(user_obj.get("login") or ""),
                            "draft": bool(pr.get("draft", False)),
                            "updated_at": str(pr.get("updated_at") or ""),
                            "html_url": str(pr.get("html_url") or ""),
                        }
                    )
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                warnings.append("open_prs: 403（私有仓库需 GitHub App 开启 pull_requests:read）")
            else:
                warnings.append(f"open_prs: HTTP {exc.code}")

        # 4. Open issues (excluding PRs)
        open_issues: list[dict[str, Any]] = []
        try:
            issues_resp = self._gh_json_with_retry(f"/repos/{repo}/issues?state=open&per_page={min(30, per_page * 2)}")
            if isinstance(issues_resp, list):
                for iss in issues_resp:
                    if not isinstance(iss, dict) or "pull_request" in iss:
                        continue
                    user_obj = iss.get("user") if isinstance(iss.get("user"), dict) else {}
                    labels = [
                        str(lb.get("name") or "")
                        for lb in (iss.get("labels") or [])
                        if isinstance(lb, dict) and lb.get("name")
                    ]
                    open_issues.append(
                        {
                            "number": iss.get("number"),
                            "title": str(iss.get("title") or "")[:140],
                            "author": str(user_obj.get("login") or ""),
                            "labels": labels[:5],
                            "updated_at": str(iss.get("updated_at") or ""),
                            "html_url": str(iss.get("html_url") or ""),
                        }
                    )
                    if len(open_issues) >= per_page:
                        break
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                warnings.append("open_issues: 403（私有仓库需 GitHub App 开启 issues:read）")
            else:
                warnings.append(f"open_issues: HTTP {exc.code}")

        return {
            "repo": repo,
            "commits_source": commits_source,
            "commits": commits,
            "workflow_runs": workflow_runs,
            "open_prs": open_prs,
            "open_issues": open_issues,
            "warnings": warnings,
        }

    def rerun_workflow_run(self, repo: str, run_id: int, *, failed_only: bool = True) -> dict[str, Any]:
        """Trigger rerun of a workflow run (or failed jobs only) via GitHub Actions API."""
        suffix = "rerun-failed-jobs" if failed_only else "rerun"
        path = f"/repos/{repo}/actions/runs/{int(run_id)}/{suffix}"
        self._gh_json_with_retry(path, method="POST")
        return {
            "ok": True,
            "repo": repo,
            "run_id": int(run_id),
            "mode": suffix,
            "html_url": f"https://github.com/{repo}/actions/runs/{int(run_id)}",
        }


def _svg_icon(kind: str, size: int = 16) -> str:
    """Crisp inline Lucide-style SVGs (no external network requests)."""
    paths = {
        "ok": '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
        "err": '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
        "warn": '<circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>',
        "skip": '<circle cx="12" cy="12" r="10"/><line x1="8" y1="12" x2="16" y2="12"/>',
        "clock": '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
        "copy": '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
        "globe": '<circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/>',
        "ext": '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
    }
    body = paths.get(kind, paths["clock"])
    return (
        f'<svg class="ic" width="{size}" height="{size}" viewBox="0 0 24 24" '
        f'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
        f'stroke-linejoin="round" aria-hidden="true">{body}</svg>'
    )


def _status_meta(conclusion: str) -> tuple[str, str, str]:
    """Return (css_tone, label, svg_kind)."""
    c = (conclusion or "").lower()
    if c == "success":
        return ("ok", "部署成功", "ok")
    if c in ("failure", "timed_out", "startup_failure", "action_required"):
        return ("err", "部署失败", "err")
    if c in ("cancelled", "skipped"):
        return ("muted", "已取消" if c == "cancelled" else "已跳过", "skip")
    if c in ("in_progress", "queued", "pending", "waiting"):
        return ("warn", "运行中", "clock")
    return ("muted", c or "未知", "clock")


def _step_status(conclusion: str) -> tuple[str, str]:
    c = (conclusion or "").lower()
    if c == "success":
        return ("ok", "ok")
    if c in ("failure", "timed_out", "startup_failure"):
        return ("err", "err")
    if c in ("skipped", "cancelled"):
        return ("muted", "skip")
    return ("warn", "clock")


_BASE_CSS = """
:root {
  --bg: #f6f7f9;
  --surface: #ffffff;
  --border: rgba(23, 26, 29, 0.08);
  --text: #181c1f;
  --text-2: #5c636b;
  --text-3: #83898f;
  --ok: #15803d;
  --ok-bg: #e7f6ec;
  --err: #c81e1e;
  --err-bg: #fdecec;
  --warn: #b45309;
  --warn-bg: #fef4e0;
  --muted: #6b7280;
  --muted-bg: #f0f2f5;
  --code-bg: #f3f4f6;
  --btn-bg: #ffffff;
  --btn-hover: #f3f4f6;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #111214;
    --surface: #1b1d20;
    --border: rgba(255, 255, 255, 0.09);
    --text: #eef1f5;
    --text-2: #a9b0b8;
    --text-3: #7d858e;
    --ok: #4ade80;
    --ok-bg: #0c2917;
    --err: #f87171;
    --err-bg: #311214;
    --warn: #fbbf24;
    --warn-bg: #33240a;
    --muted: #9ca3af;
    --muted-bg: #25282c;
    --code-bg: #131518;
    --btn-bg: #23262a;
    --btn-hover: #2c3036;
  }
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  font-size: 15px;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}
.wrap {
  max-width: 640px;
  margin: 0 auto;
  padding: 0 0 calc(28px + env(safe-area-inset-bottom));
}
.banner {
  padding: 16px 16px 14px;
  display: flex;
  align-items: center;
  gap: 10px;
  border-bottom: 1px solid var(--border);
}
.banner.ok { background: var(--ok-bg); color: var(--ok); }
.banner.err { background: var(--err-bg); color: var(--err); }
.banner.warn { background: var(--warn-bg); color: var(--warn); }
.banner.muted { background: var(--muted-bg); color: var(--muted); }
.banner-title {
  font-size: 17px;
  font-weight: 600;
  line-height: 1.3;
}
.banner-sub {
  font-size: 12px;
  opacity: 0.85;
  margin-top: 2px;
}
.ic { flex-shrink: 0; display: inline-block; vertical-align: middle; }
.section {
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 14px 16px;
  margin-bottom: 10px;
}
.commit-title {
  font-size: 15px;
  font-weight: 600;
  margin: 0 0 12px;
  white-space: pre-wrap;
  word-break: break-word;
}
.kv {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.kv-row {
  display: flex;
  align-items: baseline;
  gap: 12px;
  font-size: 13px;
}
.kv-k {
  width: 52px;
  flex-shrink: 0;
  color: var(--text-3);
}
.kv-v {
  color: var(--text);
  word-break: break-all;
}
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-variant-numeric: tabular-nums;
}
.sec-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}
.job-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 600;
}
.tone-ok { color: var(--ok); }
.tone-err { color: var(--err); }
.tone-warn { color: var(--warn); }
.tone-muted { color: var(--muted); }
.dur {
  font-size: 12px;
  color: var(--text-3);
  flex-shrink: 0;
}
.steps {
  list-style: none;
  margin: 0;
  padding: 0;
  border-top: 1px solid var(--border);
}
.step {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 4px;
  border-bottom: 1px solid var(--border);
  font-size: 13px;
}
.step:last-child { border-bottom: none; }
.step.is-err {
  background: var(--err-bg);
  margin: 0 -16px;
  padding: 9px 16px;
}
.step-name {
  flex: 1;
  min-width: 0;
  word-break: break-word;
}
.err-box {
  margin-top: 12px;
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
}
.err-box-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--err);
  margin: 0 0 6px;
}
.err-box pre {
  margin: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.45;
  color: var(--text);
  white-space: pre;
}
.actions {
  padding: 4px 16px 0;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.btn {
  flex: 1 1 140px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 40px;
  padding: 0 14px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--btn-bg);
  color: var(--text);
  font-size: 14px;
  font-weight: 500;
  text-decoration: none;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}
.btn:active { background: var(--btn-hover); }
.empty-msg {
  color: var(--text-2);
  font-size: 14px;
  margin: 0;
}
"""


def render_run_detail_html(
    detail: dict[str, Any],
    *,
    rule: GitHubRepoRule | None = None,
    tz_offset_hours: int = 8,
) -> str:
    """Render a clean mobile-first HTML page for a GitHub Actions workflow run."""
    display_name = rule.display_name if rule else detail["repo"].split("/")[-1]
    tone, status_label, svg_kind = _status_meta(detail.get("conclusion", ""))
    page_title = f"{display_name} · {status_label}"

    updated_display = "-"
    if detail.get("updated_at"):
        try:
            updated_display = format_display_time(parse_iso_datetime(str(detail["updated_at"])), tz_offset_hours)
        except ValueError:
            updated_display = str(detail["updated_at"])

    commit_msg = detail.get("commit_message") or detail.get("workflow_name") or page_title
    attempt = int(detail.get("attempt") or 1)
    kv_items = [
        ("仓库", detail["repo"], False),
        ("分支", detail.get("branch") or "-", True),
        ("提交", detail.get("commit_sha") or "-", True),
        ("触发", f"{detail.get('actor') or '-'}" + (f"（第 {attempt} 次）" if attempt > 1 else ""), False),
        ("耗时", _format_duration(detail.get("duration")), True),
        ("时间", updated_display, True),
    ]
    kv_html = "".join(
        f'<div class="kv-row"><span class="kv-k">{html.escape(k)}</span>'
        f'<span class="kv-v{" mono" if is_mono else ""}">{html.escape(str(v))}</span></div>'
        for k, v, is_mono in kv_items
    )

    jobs_sections: list[str] = []
    for job in detail.get("jobs", []):
        j_tone, j_svg = _step_status(job.get("conclusion", ""))
        steps_li: list[str] = []
        for st in job.get("steps", []):
            s_tone, s_svg = _step_status(st.get("conclusion", ""))
            err_cls = " is-err" if s_tone == "err" else ""
            steps_li.append(
                f'<li class="step{err_cls}">'
                f'<span class="tone-{s_tone}">{_svg_icon(s_svg, 15)}</span>'
                f'<span class="step-name">{html.escape(str(st.get("name") or ""))}</span>'
                f'<span class="dur mono">{html.escape(_format_duration(st.get("duration")))}</span>'
                f"</li>"
            )

        excerpt_html = ""
        if job.get("error_excerpt"):
            excerpt_html = (
                '<div class="err-box">'
                '<div class="err-box-title">失败日志摘要</div>'
                f'<pre>{html.escape(str(job["error_excerpt"]))}</pre>'
                "</div>"
            )

        jobs_sections.append(
            '<section class="section">'
            '<div class="sec-head">'
            f'<div class="job-title"><span class="tone-{j_tone}">{_svg_icon(j_svg, 16)}</span>'
            f'<span>{html.escape(str(job.get("name") or "Job"))}</span></div>'
            f'<span class="dur mono">{html.escape(_format_duration(job.get("duration")))}</span>'
            "</div>"
            f'<ol class="steps">{"".join(steps_li)}</ol>'
            f"{excerpt_html}"
            "</section>"
        )

    if not jobs_sections:
        jobs_sections.append('<section class="section"><p class="empty-msg">暂无步骤明细。</p></section>')

    gh_url = str(detail.get("html_url") or "")
    site_btn = ""
    if rule and rule.site_url:
        site_btn = (
            f'<a class="btn" href="{html.escape(rule.site_url, quote=True)}" rel="noopener noreferrer">'
            f'{_svg_icon("globe", 15)}<span>打开站点</span></a>'
        )
    gh_btn = (
        f'<a class="btn" href="{html.escape(gh_url, quote=True)}" rel="noopener noreferrer">'
        f'{_svg_icon("ext", 15)}<span>GitHub 原页</span></a>'
        if gh_url
        else ""
    )
    copy_btn = (
        f'<button type="button" class="btn" id="copyBtn" data-url="{html.escape(gh_url, quote=True)}">'
        f'{_svg_icon("copy", 15)}<span id="copyLabel">复制链接</span></button>'
        if gh_url
        else ""
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex,nofollow">
<title>{html.escape(page_title)}</title>
<style>{_BASE_CSS}</style>
</head>
<body>
<main class="wrap">
  <header class="banner {tone}">
    {_svg_icon(svg_kind, 20)}
    <div>
      <div class="banner-title">{html.escape(page_title)}</div>
      <div class="banner-sub">{html.escape(str(detail.get("workflow_name") or "GitHub Actions"))} · Run #{int(detail["run_id"])}</div>
    </div>
  </header>
  <section class="section">
    <p class="commit-title">{html.escape(commit_msg)}</p>
    <div class="kv">{kv_html}</div>
  </section>
  {"".join(jobs_sections)}
  <div class="actions">
    {copy_btn}
    {site_btn}
    {gh_btn}
  </div>
</main>
<script>
(function () {{
  var btn = document.getElementById('copyBtn');
  var lbl = document.getElementById('copyLabel');
  if (!btn || !lbl) return;
  btn.addEventListener('click', function () {{
    var url = btn.getAttribute('data-url') || '';
    if (!url) return;
    function done() {{
      lbl.textContent = '已复制';
      setTimeout(function () {{ lbl.textContent = '复制链接'; }}, 2000);
    }}
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(url).then(done, function () {{ fallback(url); }});
    }} else {{
      fallback(url);
    }}
    function fallback(text) {{
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      try {{ document.execCommand('copy'); done(); }} catch (e) {{}}
      ta.remove();
    }}
  }});
}})();
</script>
</body>
</html>"""


def render_run_error_html(title: str, message: str, *, fallback_url: str | None = None) -> str:
    """Render a clean mobile-friendly error page for invalid/unavailable runs."""
    extra = ""
    if fallback_url:
        extra = (
            '<div class="actions" style="padding-top:12px">'
            f'<a class="btn" href="{html.escape(fallback_url, quote=True)}" rel="noopener noreferrer">'
            f'{_svg_icon("ext", 15)}<span>打开 GitHub 原页</span></a>'
            "</div>"
        )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex,nofollow">
<title>{html.escape(title)}</title>
<style>{_BASE_CSS}</style>
</head>
<body>
<main class="wrap">
  <header class="banner warn">
    {_svg_icon("warn", 20)}
    <div class="banner-title">{html.escape(title)}</div>
  </header>
  <section class="section">
    <p class="empty-msg">{html.escape(message)}</p>
  </section>
  {extra}
</main>
</body>
</html>"""


def find_repo_rule(repo: str, config: AppConfig) -> GitHubRepoRule | None:
    needle = repo.strip().lower()
    for rule in config.github_repos:
        if rule.repo.lower() == needle:
            return rule
    return None
