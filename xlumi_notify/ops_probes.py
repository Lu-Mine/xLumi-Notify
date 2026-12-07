"""Whitelisted ECS runtime probes, HTTP health checks, log reader, GitHub activity, and controlled ops."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from .models import AppConfig, DockerContainerConfig, ProjectRuntimeConfig, SystemdUnitConfig
from .run_view import GitHubRunClient

logger = logging.getLogger("xlumi_notify.ops_probes")

DOCKER_OPS_HELPER = "/usr/local/bin/xlumi-docker-ops"
MAX_LOG_READ_BYTES = 256 * 1024
DEFAULT_PROBE_TIMEOUT_SECONDS = 6.0

_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM private key blocks
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # Authorization headers / Bearer tokens
    (
        re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic|token)\s+)[^\s\"',;]+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
        r"\1[REDACTED]",
    ),
    # URL embedded basic auth credentials: https://user:pass@host
    (
        re.compile(r"(https?://[^/\s:@]+:)[^/\s@]+(@)"),
        r"\1[REDACTED]\2",
    ),
    # Known token prefixes (OpenAI/Anthropic/GitHub/Slack/DingTalk SEC)
    (
        re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|SEC[0-9a-f]{32,})\b"),
        "[REDACTED_TOKEN]",
    ),
    # Key=value or JSON "key": "value" for sensitive field names
    (
        re.compile(
            r'(?i)(["\']?(?:access[_-]?token|refresh[_-]?token|api[_-]?key|apikey|app[_-]?secret|client[_-]?secret|webhook[_-]?secret|secret|password|passwd|pwd|token|cookie|session[_-]?id|set-cookie)["\']?\s*[:=]\s*["\']?)([^\s"\',;&}\]]{4,})'
        ),
        r"\1[REDACTED]",
    ),
)


def sanitize_log_text(text: str) -> str:
    """Redact common tokens, passwords, secrets, and private keys from log output."""
    if not text:
        return ""
    cleaned = text
    for pattern, repl in _REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def _format_uptime_seconds(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _default_cmd_runner(argv: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return (int(proc.returncode), proc.stdout or "", proc.stderr or "")
    except FileNotFoundError as exc:
        return (127, "", str(exc))
    except subprocess.TimeoutExpired:
        return (124, "", f"command timed out after {timeout:.0f}s")
    except Exception as exc:
        return (1, "", str(exc))


def _default_http_probe(url: str, timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS) -> dict[str, Any]:
    started = time.monotonic()
    req = urllib.request.Request(
        url=url,
        method="GET",
        headers={"User-Agent": "xLumi-Notify-HealthProbe/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            latency_ms = int((time.monotonic() - started) * 1000)
            return {
                "url": url,
                "ok": 200 <= status < 400,
                "status_code": status,
                "latency_ms": latency_ms,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "url": url,
            "ok": False,
            "status_code": int(exc.code),
            "latency_ms": latency_ms,
            "error": f"HTTP {exc.code}",
        }
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "url": url,
            "ok": False,
            "status_code": None,
            "latency_ms": latency_ms,
            "error": str(exc)[:180],
        }


def read_linux_host_metrics() -> dict[str, Any]:
    """Read lightweight Linux host load, memory, disk, and uptime via stdlib."""
    out: dict[str, Any] = {}
    try:
        load_text = Path("/proc/loadavg").read_text(encoding="utf-8").strip().split()
        if len(load_text) >= 3:
            out["loadavg"] = {
                "1m": float(load_text[0]),
                "5m": float(load_text[1]),
                "15m": float(load_text[2]),
            }
    except Exception:
        pass

    try:
        mem_kv: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            parts = v.strip().split()
            if parts and parts[0].isdigit():
                mem_kv[k.strip()] = int(parts[0])  # KiB
        total_kb = mem_kv.get("MemTotal", 0)
        avail_kb = mem_kv.get("MemAvailable", mem_kv.get("MemFree", 0))
        if total_kb > 0:
            used_kb = max(0, total_kb - avail_kb)
            out["memory"] = {
                "total_mb": round(total_kb / 1024, 1),
                "used_mb": round(used_kb / 1024, 1),
                "available_mb": round(avail_kb / 1024, 1),
                "used_percent": round((used_kb / total_kb) * 100.0, 1),
            }
    except Exception:
        pass

    try:
        usage = shutil.disk_usage("/")
        if usage.total > 0:
            out["disk_root"] = {
                "total_gb": round(usage.total / (1024**3), 2),
                "used_gb": round(usage.used / (1024**3), 2),
                "free_gb": round(usage.free / (1024**3), 2),
                "used_percent": round((usage.used / usage.total) * 100.0, 1),
            }
    except Exception:
        pass

    try:
        up_parts = Path("/proc/uptime").read_text(encoding="utf-8").strip().split()
        if up_parts:
            up_sec = float(up_parts[0])
            out["uptime_seconds"] = int(up_sec)
            out["uptime"] = _format_uptime_seconds(up_sec)
    except Exception:
        pass

    return out


def _parse_systemctl_show_output(stdout: str) -> dict[str, dict[str, str]]:
    """Parse `systemctl show <u1> <u2> ...` output into {unit_id: {prop: value}}."""
    result: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current.get("Id"):
                result[current["Id"]] = current
            current = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            current[k.strip()] = v.strip()
    if current.get("Id"):
        result[current["Id"]] = current
    return result


def _parse_active_uptime_from_props(props: dict[str, str]) -> str:
    # ActiveEnterTimestampMonotonic is microseconds since boot; ActiveEnterTimestamp is human date.
    ts_str = props.get("ActiveEnterTimestamp", "").strip()
    if not ts_str or ts_str.lower() in ("n/a", "0", ""):
        return ""
    # Try parsing systemd timestamp like "Mon 2026-12-07 22:19:05 CST" or ISO
    m = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", ts_str)
    if not m:
        return ""
    try:
        # Compare against local system time (same timezone as systemd output)
        started = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        now_local = datetime.now()
        delta = (now_local - started).total_seconds()
        if delta >= 0:
            return _format_uptime_seconds(delta)
    except ValueError:
        pass
    return ""


def _parse_memory_mb(raw_mem: str) -> float | None:
    text = (raw_mem or "").strip()
    if not text or not text.isdigit():
        return None
    val = int(text)
    if val >= 1 << 60:  # systemd [not set] sentinel (UINT64_MAX)
        return None
    return round(val / (1024 * 1024), 1)


def _read_file_tail_lines(path: str, max_lines: int) -> list[str]:
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Log file not found: {path}")
    size = file_path.stat().st_size
    read_size = min(size, MAX_LOG_READ_BYTES)
    with file_path.open("rb") as fh:
        if size > read_size:
            fh.seek(size - read_size)
        raw = fh.read(read_size)
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if size > read_size and lines:
        # Drop partial first line after mid-file seek
        lines = lines[1:]
    return lines[-max_lines:]


class OpsProbeService:
    """Strict whitelist-only ECS runtime inspection, health probing, log tailing, GitHub activity, and restarts."""

    def __init__(
        self,
        config: AppConfig,
        *,
        run_client: GitHubRunClient | None = None,
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
        http_probe_fn: Callable[[str, float], dict[str, Any]] | None = None,
        host_metrics_fn: Callable[[], dict[str, Any]] | None = None,
        docker_helper_path: str = DOCKER_OPS_HELPER,
        post_restart_delay_seconds: float = 1.0,
    ) -> None:
        self._config = config
        self._run_client = run_client
        self._cmd = cmd_runner or _default_cmd_runner
        self._http_probe = http_probe_fn or _default_http_probe
        self._host_metrics = host_metrics_fn or read_linux_host_metrics
        self._docker_helper_path = docker_helper_path
        self._post_restart_delay = max(0.0, float(post_restart_delay_seconds))

        # Build strict whitelists purely from config
        self._projects_by_id: dict[str, ProjectRuntimeConfig] = {}
        self._units: dict[str, tuple[ProjectRuntimeConfig, SystemdUnitConfig]] = {}
        self._containers: dict[str, tuple[ProjectRuntimeConfig, DockerContainerConfig]] = {}
        self._health_urls: dict[str, ProjectRuntimeConfig] = {}
        self._log_paths: dict[str, ProjectRuntimeConfig] = {}
        self._repos: dict[str, tuple[str, str | None]] = {}  # lower repo -> (canonical repo, project_id)

        for proj in config.projects:
            self._projects_by_id[proj.project_id.lower()] = proj
            for u in proj.systemd_units:
                self._units[u.unit.lower()] = (proj, u)
            for c in proj.docker_containers:
                self._containers[c.name.lower()] = (proj, c)
            for url in proj.health_urls:
                self._health_urls[url] = proj
            if proj.site_url and proj.site_url not in self._health_urls:
                self._health_urls[proj.site_url] = proj
            for lp in proj.log_paths:
                self._log_paths[lp] = proj
            if proj.github_repo:
                self._repos[proj.github_repo.lower()] = (proj.github_repo, proj.project_id)

        for rule in config.github_repos:
            key = rule.repo.lower()
            if key not in self._repos:
                self._repos[key] = (rule.repo, None)
            if rule.site_url and rule.site_url not in self._health_urls:
                self._health_urls[rule.site_url] = ProjectRuntimeConfig(
                    project_id=rule.display_name.lower(),
                    name=rule.display_name,
                    github_repo=rule.repo,
                    site_url=rule.site_url,
                )

    def list_configured_projects(self) -> list[dict[str, Any]]:
        return [
            {
                "project_id": p.project_id,
                "name": p.name,
                "github_repo": p.github_repo,
                "site_url": p.site_url,
                "systemd_units": [
                    {"unit": u.unit, "allow_restart": u.allow_restart} for u in p.systemd_units
                ],
                "docker_containers": [
                    {"name": c.name, "allow_restart": c.allow_restart} for c in p.docker_containers
                ],
                "health_urls": list(p.health_urls),
                "log_paths": list(p.log_paths),
            }
            for p in self._config.projects
        ]

    def resolve_project(self, identifier: str) -> ProjectRuntimeConfig | None:
        needle = (identifier or "").strip().lower()
        if not needle:
            return None
        if needle in self._projects_by_id:
            return self._projects_by_id[needle]
        for proj in self._config.projects:
            if proj.name.lower() == needle:
                return proj
            if proj.github_repo and proj.github_repo.lower() == needle:
                return proj
            if proj.github_repo and proj.github_repo.split("/", 1)[-1].lower() == needle:
                return proj
        return None

    def _docker_cmd(self, action: str, targets: list[str], *, lines: int | None = None) -> list[str]:
        """Build the safest available whitelisted docker command without ever using shell=True."""
        helper = self._docker_helper_path
        if helper and Path(helper).is_file():
            is_root = hasattr(os, "geteuid") and os.geteuid() == 0
            prefix = [helper] if is_root else ["sudo", "-n", helper]
            if action == "logs":
                return [*prefix, "logs", targets[0], str(lines or 50)]
            return [*prefix, action, *targets]

        if action == "inspect":
            return ["docker", "inspect", *targets]
        if action == "logs":
            return ["docker", "logs", "--tail", str(lines or 50), "--timestamps", targets[0]]
        if action == "restart":
            return ["docker", "restart", targets[0]]
        raise ValueError(f"Unsupported docker action: {action}")

    def _inspect_systemd_units(
        self,
        unit_entries: list[tuple[ProjectRuntimeConfig, SystemdUnitConfig]],
    ) -> list[dict[str, Any]]:
        if not unit_entries:
            return []
        unit_names = [u.unit for _, u in unit_entries]
        props = "Id,LoadState,ActiveState,SubState,MainPID,MemoryCurrent,ActiveEnterTimestamp,Result,NRestarts"
        rc, stdout, stderr = self._cmd(["systemctl", "show", *unit_names, f"--property={props}"], 8.0)
        parsed = _parse_systemctl_show_output(stdout) if stdout else {}
        results: list[dict[str, Any]] = []
        for proj, ucfg in unit_entries:
            data = parsed.get(ucfg.unit)
            if data is None:
                results.append(
                    {
                        "project_id": proj.project_id,
                        "unit": ucfg.unit,
                        "description": ucfg.description,
                        "allow_restart": ucfg.allow_restart,
                        "active_state": "unknown",
                        "sub_state": "unknown",
                        "error": (stderr.strip()[:160] if rc != 0 else "unit_not_found"),
                    }
                )
                continue
            pid_raw = data.get("MainPID", "0")
            pid = int(pid_raw) if pid_raw.isdigit() and int(pid_raw) > 0 else None
            n_restarts_raw = data.get("NRestarts", "0")
            results.append(
                {
                    "project_id": proj.project_id,
                    "unit": ucfg.unit,
                    "description": ucfg.description,
                    "allow_restart": ucfg.allow_restart,
                    "load_state": data.get("LoadState", ""),
                    "active_state": data.get("ActiveState", ""),
                    "sub_state": data.get("SubState", ""),
                    "pid": pid,
                    "memory_mb": _parse_memory_mb(data.get("MemoryCurrent", "")),
                    "uptime": _parse_active_uptime_from_props(data),
                    "active_since": data.get("ActiveEnterTimestamp", ""),
                    "result": data.get("Result", ""),
                    "restarts": int(n_restarts_raw) if n_restarts_raw.isdigit() else 0,
                }
            )
        return results

    def _inspect_docker_containers(
        self,
        container_entries: list[tuple[ProjectRuntimeConfig, DockerContainerConfig]],
    ) -> list[dict[str, Any]]:
        if not container_entries:
            return []
        names = [c.name for _, c in container_entries]
        rc, stdout, stderr = self._cmd(self._docker_cmd("inspect", names), 8.0)
        by_name: dict[str, dict[str, Any]] = {}
        if stdout.strip():
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, list):
                    for obj in parsed:
                        if isinstance(obj, dict):
                            raw_name = str(obj.get("Name") or "").lstrip("/")
                            if raw_name:
                                by_name[raw_name.lower()] = obj
            except json.JSONDecodeError:
                pass

        results: list[dict[str, Any]] = []
        for proj, ccfg in container_entries:
            obj = by_name.get(ccfg.name.lower())
            if obj is None:
                results.append(
                    {
                        "project_id": proj.project_id,
                        "name": ccfg.name,
                        "description": ccfg.description,
                        "allow_restart": ccfg.allow_restart,
                        "status": "unknown",
                        "health": "",
                        "error": (stderr.strip()[:160] if rc != 0 else "container_not_found"),
                    }
                )
                continue
            state = obj.get("State") if isinstance(obj.get("State"), dict) else {}
            health_obj = state.get("Health") if isinstance(state.get("Health"), dict) else {}
            cfg_obj = obj.get("Config") if isinstance(obj.get("Config"), dict) else {}
            started_at = str(state.get("StartedAt") or "")
            uptime = ""
            if started_at and not started_at.startswith("0001-01-01"):
                try:
                    dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                    uptime = _format_uptime_seconds((datetime.now(timezone.utc) - dt).total_seconds())
                except ValueError:
                    pass
            results.append(
                {
                    "project_id": proj.project_id,
                    "name": ccfg.name,
                    "description": ccfg.description,
                    "allow_restart": ccfg.allow_restart,
                    "status": str(state.get("Status") or ""),
                    "running": bool(state.get("Running", False)),
                    "health": str(health_obj.get("Status") or ""),
                    "restart_count": int(obj.get("RestartCount") or 0),
                    "uptime": uptime,
                    "started_at": started_at,
                    "image": str(cfg_obj.get("Image") or ""),
                }
            )
        return results

    def inspect_runtime_status(
        self,
        *,
        project_id: str | None = None,
        include_host: bool = True,
    ) -> dict[str, Any]:
        """Inspect whitelisted systemd units, Docker containers, and host metrics."""
        if project_id and project_id.strip():
            proj = self.resolve_project(project_id)
            if proj is None:
                return {
                    "error": f"project_not_whitelisted: {project_id}",
                    "available_projects": [p.project_id for p in self._config.projects],
                }
            target_projects = [proj]
        else:
            target_projects = list(self._config.projects)

        unit_entries = [(p, u) for p in target_projects for u in p.systemd_units]
        container_entries = [(p, c) for p in target_projects for c in p.docker_containers]

        out: dict[str, Any] = {
            "scope": target_projects[0].project_id if (project_id and project_id.strip()) else "all",
            "systemd_units": self._inspect_systemd_units(unit_entries),
            "docker_containers": self._inspect_docker_containers(container_entries),
        }
        if include_host:
            out["host"] = self._host_metrics()
        if project_id and project_id.strip() and not unit_entries and not container_entries:
            out["note"] = "该项目未配置常驻 systemd 服务或 Docker 容器（可能为本地/客户端/已暂停/已归档项目）。"
        return out

    def probe_service_health(
        self,
        *,
        project_id: str | None = None,
        url: str | None = None,
        timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Probe whitelisted health_urls or site_url with short timeout."""
        timeout = max(1.0, min(10.0, float(timeout_seconds)))
        targets: list[tuple[str, str]] = []  # (project_id, url)

        if url and url.strip():
            cleaned_url = url.strip()
            proj = self._health_urls.get(cleaned_url)
            if proj is None:
                return {
                    "error": f"url_not_whitelisted: {cleaned_url}",
                    "allowed_urls": sorted(self._health_urls.keys()),
                }
            targets.append((proj.project_id, cleaned_url))
        elif project_id and project_id.strip():
            proj = self.resolve_project(project_id)
            if proj is None:
                return {
                    "error": f"project_not_whitelisted: {project_id}",
                    "available_projects": [p.project_id for p in self._config.projects],
                }
            seen: set[str] = set()
            for u in proj.health_urls:
                if u not in seen:
                    seen.add(u)
                    targets.append((proj.project_id, u))
            if proj.site_url and proj.site_url not in seen:
                targets.append((proj.project_id, proj.site_url))
        else:
            seen_all: set[str] = set()
            for proj in self._config.projects:
                for u in proj.health_urls:
                    if u not in seen_all:
                        seen_all.add(u)
                        targets.append((proj.project_id, u))

        if not targets:
            return {
                "count": 0,
                "healthy": 0,
                "unhealthy": 0,
                "probes": [],
                "note": "未找到可探测的白名单健康地址。",
            }

        def _probe_one(item: tuple[str, str]) -> dict[str, Any]:
            pid, target_url = item
            res = self._http_probe(target_url, timeout)
            return {"project_id": pid, **res}

        if len(targets) == 1:
            probes = [_probe_one(targets[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
                probes = list(pool.map(_probe_one, targets))

        healthy = sum(1 for p in probes if p.get("ok"))
        return {
            "count": len(probes),
            "healthy": healthy,
            "unhealthy": len(probes) - healthy,
            "probes": probes,
        }

    def read_service_logs(
        self,
        *,
        source: str | None = None,
        project_id: str | None = None,
        lines: int = 50,
        keyword: str | None = None,
        max_chars: int = 4000,
    ) -> dict[str, Any]:
        """Read tailed, sanitized, truncated logs from a whitelisted unit, container, or log file."""
        line_limit = max(1, min(200, int(lines)))
        char_limit = max(200, min(8000, int(max_chars)))
        kw = (keyword or "").strip()
        kw_lower = kw.lower()

        resolved_source = (source or "").strip()
        if not resolved_source and project_id and project_id.strip():
            proj = self.resolve_project(project_id)
            if proj is None:
                return {
                    "error": f"project_not_whitelisted: {project_id}",
                    "available_projects": [p.project_id for p in self._config.projects],
                }
            if proj.systemd_units:
                resolved_source = proj.systemd_units[0].unit
            elif proj.docker_containers:
                resolved_source = proj.docker_containers[0].name
            elif proj.log_paths:
                resolved_source = proj.log_paths[0]
            else:
                return {"error": f"no_log_source_for_project: {proj.project_id}"}

        if not resolved_source:
            return {
                "error": "missing_log_source",
                "allowed_units": sorted(u.unit for _, u in self._units.values()),
                "allowed_containers": sorted(c.name for _, c in self._containers.values()),
                "allowed_log_paths": sorted(self._log_paths.keys()),
            }

        fetch_lines = min(500, line_limit * 4) if kw else line_limit
        source_kind = ""
        owner_project_id = ""
        raw_lines: list[str] = []

        # Match systemd unit (accept both "xlumi" and "xlumi.service")
        unit_key = resolved_source.lower()
        if unit_key not in self._units and "." not in unit_key and f"{unit_key}.service" in self._units:
            unit_key = f"{unit_key}.service"

        if unit_key in self._units:
            proj, ucfg = self._units[unit_key]
            source_kind = "systemd"
            owner_project_id = proj.project_id
            resolved_source = ucfg.unit
            rc, stdout, stderr = self._cmd(
                ["journalctl", "-u", ucfg.unit, "-n", str(fetch_lines), "--no-pager", "-q", "-o", "short-iso"],
                8.0,
            )
            if rc != 0 and not stdout.strip():
                return {"error": "journalctl_failed", "source": ucfg.unit, "detail": stderr.strip()[:240]}
            raw_lines = stdout.splitlines()
        elif resolved_source.lower() in self._containers:
            proj, ccfg = self._containers[resolved_source.lower()]
            source_kind = "docker"
            owner_project_id = proj.project_id
            resolved_source = ccfg.name
            rc, stdout, stderr = self._cmd(
                self._docker_cmd("logs", [ccfg.name], lines=fetch_lines),
                8.0,
            )
            combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
            if rc != 0 and not combined:
                return {"error": "docker_logs_failed", "source": ccfg.name, "detail": stderr.strip()[:240]}
            raw_lines = combined.splitlines()
        elif resolved_source in self._log_paths:
            proj = self._log_paths[resolved_source]
            source_kind = "file"
            owner_project_id = proj.project_id
            try:
                raw_lines = _read_file_tail_lines(resolved_source, fetch_lines)
            except Exception as exc:
                return {"error": "log_file_read_failed", "source": resolved_source, "detail": str(exc)[:240]}
        else:
            return {
                "error": f"log_source_not_whitelisted: {resolved_source}",
                "allowed_units": sorted(u.unit for _, u in self._units.values()),
                "allowed_containers": sorted(c.name for _, c in self._containers.values()),
                "allowed_log_paths": sorted(self._log_paths.keys()),
            }

        if kw_lower:
            filtered = [ln for ln in raw_lines if kw_lower in ln.lower()]
        else:
            filtered = raw_lines

        selected = filtered[-line_limit:]
        sanitized_text = sanitize_log_text("\n".join(selected))
        truncated = False
        if len(sanitized_text) > char_limit:
            truncated = True
            sanitized_text = "...[truncated]...\n" + sanitized_text[-(char_limit - 18) :]

        return {
            "project_id": owner_project_id,
            "source": resolved_source,
            "source_kind": source_kind,
            "keyword": kw,
            "matched_lines": len(filtered),
            "returned_lines": len(selected),
            "truncated": truncated,
            "content": sanitized_text,
        }

    def _resolve_whitelisted_repo(
        self,
        *,
        project_id: str | None = None,
        repo: str | None = None,
    ) -> tuple[str | None, str | None, dict[str, Any] | None]:
        """Return (canonical_repo, project_id, error_dict)."""
        if repo and repo.strip():
            key = repo.strip().lower()
            if key in self._repos:
                canonical, pid = self._repos[key]
                return (canonical, pid, None)
            # Also allow matching short repo name if unique
            matches = [v for k, v in self._repos.items() if k.split("/", 1)[-1] == key]
            if len(matches) == 1:
                return (matches[0][0], matches[0][1], None)
            return (
                None,
                None,
                {
                    "error": f"repo_not_whitelisted: {repo}",
                    "allowed_repos": sorted(v[0] for v in self._repos.values()),
                },
            )

        if project_id and project_id.strip():
            proj = self.resolve_project(project_id)
            if proj is None:
                return (
                    None,
                    None,
                    {
                        "error": f"project_not_whitelisted: {project_id}",
                        "available_projects": [p.project_id for p in self._config.projects],
                    },
                )
            if not proj.github_repo:
                return (None, proj.project_id, {"error": f"project_has_no_github_repo: {proj.project_id}"})
            return (proj.github_repo, proj.project_id, None)

        return (
            None,
            None,
            {
                "error": "missing_project_or_repo",
                "allowed_repos": sorted(v[0] for v in self._repos.values()),
            },
        )

    def get_repo_activity(
        self,
        *,
        project_id: str | None = None,
        repo: str | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Query GitHub recent commits, Actions runs, open PRs, and open issues for a whitelisted repo."""
        canonical_repo, resolved_pid, err = self._resolve_whitelisted_repo(project_id=project_id, repo=repo)
        if err is not None or not canonical_repo:
            return err or {"error": "repo_resolution_failed"}

        if self._run_client is None or not self._run_client.is_configured:
            return {
                "error": "github_app_not_configured",
                "repo": canonical_repo,
                "message": "服务端未配置 GitHub App 凭据，暂无法查询仓库实时动态。",
            }

        try:
            activity = self._run_client.fetch_repo_activity(canonical_repo, limit=limit)
            if resolved_pid:
                activity["project_id"] = resolved_pid
            return activity
        except urllib.error.HTTPError as exc:
            return {
                "error": "github_api_error",
                "repo": canonical_repo,
                "http_status": int(exc.code),
                "message": str(exc),
            }
        except Exception as exc:
            return {"error": "github_api_error", "repo": canonical_repo, "message": str(exc)[:200]}

    def restart_runtime_service(
        self,
        *,
        target: str,
        target_type: str = "auto",
        confirm: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Restart a strictly whitelisted systemd unit or Docker container (requires allow_restart=True & confirm=True)."""
        cleaned = (target or "").strip()
        if not cleaned:
            return {"error": "missing_target"}

        kind = (target_type or "auto").strip().lower()
        if kind not in ("auto", "systemd", "docker"):
            return {"error": f"invalid_target_type: {target_type}"}

        unit_key = cleaned.lower()
        if unit_key not in self._units and "." not in unit_key and f"{unit_key}.service" in self._units:
            unit_key = f"{unit_key}.service"

        resolved_kind = ""
        owner_proj: ProjectRuntimeConfig | None = None
        allow_restart = False
        canonical_target = cleaned
        description = ""

        if kind in ("auto", "systemd") and unit_key in self._units:
            owner_proj, ucfg = self._units[unit_key]
            resolved_kind = "systemd"
            allow_restart = ucfg.allow_restart
            canonical_target = ucfg.unit
            description = ucfg.description
        elif kind in ("auto", "docker") and cleaned.lower() in self._containers:
            owner_proj, ccfg = self._containers[cleaned.lower()]
            resolved_kind = "docker"
            allow_restart = ccfg.allow_restart
            canonical_target = ccfg.name
            description = ccfg.description
        else:
            return {
                "error": f"target_not_whitelisted: {cleaned}",
                "restartable_units": sorted(u.unit for _, u in self._units.values() if u.allow_restart),
                "restartable_containers": sorted(c.name for _, c in self._containers.values() if c.allow_restart),
            }

        assert owner_proj is not None
        if not allow_restart:
            return {
                "error": "restart_not_allowed",
                "target": canonical_target,
                "target_type": resolved_kind,
                "project_id": owner_proj.project_id,
                "message": f"{canonical_target} 在白名单中被标记为只读（allow_restart=false），禁止通过机器人重启。",
            }

        if confirm is not True:
            return {
                "ok": False,
                "confirmation_required": True,
                "target": canonical_target,
                "target_type": resolved_kind,
                "project_id": owner_proj.project_id,
                "description": description,
                "message": (
                    f"准备重启 {resolved_kind} 目标 {canonical_target}（项目 {owner_proj.project_id}），"
                    "重启期间会有短暂连接中断。请先向主人说明目标与影响，仅当主人明确执行指令或二次确认后再传入 confirm=true。"
                ),
            }

        logger.info(
            "Executing whitelisted restart: type=%s target=%s project=%s reason=%s",
            resolved_kind,
            canonical_target,
            owner_proj.project_id,
            reason[:120],
        )
        if resolved_kind == "systemd":
            rc, stdout, stderr = self._cmd(["systemctl", "restart", canonical_target], 20.0)
        else:
            rc, stdout, stderr = self._cmd(self._docker_cmd("restart", [canonical_target]), 25.0)

        if rc != 0:
            return {
                "ok": False,
                "restarted": False,
                "target": canonical_target,
                "target_type": resolved_kind,
                "project_id": owner_proj.project_id,
                "error": "restart_failed",
                "exit_code": rc,
                "detail": (stderr or stdout).strip()[:300],
            }

        if self._post_restart_delay > 0:
            time.sleep(self._post_restart_delay)

        post_status: dict[str, Any]
        if resolved_kind == "systemd":
            units_after = self._inspect_systemd_units([(owner_proj, self._units[unit_key][1])])
            post_status = units_after[0] if units_after else {}
        else:
            conts_after = self._inspect_docker_containers([(owner_proj, self._containers[canonical_target.lower()][1])])
            post_status = conts_after[0] if conts_after else {}

        health_check: dict[str, Any] | None = None
        if owner_proj.health_urls:
            health_check = self._http_probe(owner_proj.health_urls[0], DEFAULT_PROBE_TIMEOUT_SECONDS)

        return {
            "ok": True,
            "restarted": True,
            "target": canonical_target,
            "target_type": resolved_kind,
            "project_id": owner_proj.project_id,
            "post_status": post_status,
            "health_probe": health_check,
        }

    def rerun_failed_workflow(
        self,
        *,
        project_id: str | None = None,
        repo: str | None = None,
        run_id: int | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Rerun a recent failed GitHub Actions workflow run for a whitelisted repo (with confirm gate)."""
        canonical_repo, resolved_pid, err = self._resolve_whitelisted_repo(project_id=project_id, repo=repo)
        if err is not None or not canonical_repo:
            return err or {"error": "repo_resolution_failed"}

        if self._run_client is None or not self._run_client.is_configured:
            return {
                "error": "github_app_not_configured",
                "repo": canonical_repo,
                "message": "服务端未配置 GitHub App 凭据。",
            }

        target_run_id = int(run_id) if run_id is not None else None
        run_meta: dict[str, Any] | None = None
        if target_run_id is None:
            try:
                activity = self._run_client.fetch_repo_activity(canonical_repo, limit=10)
            except Exception as exc:
                return {"error": "github_api_error", "repo": canonical_repo, "message": str(exc)[:200]}
            for run in activity.get("workflow_runs", []):
                if str(run.get("conclusion") or "").lower() in _FAILED_CONCLUSIONS and run.get("run_id"):
                    target_run_id = int(run["run_id"])
                    run_meta = run
                    break
            if target_run_id is None:
                return {
                    "ok": False,
                    "error": "no_failed_workflow_run",
                    "repo": canonical_repo,
                    "project_id": resolved_pid,
                    "message": "近期 Actions 记录中未发现失败的 workflow run。",
                }

        run_url = (run_meta or {}).get("html_url") or f"https://github.com/{canonical_repo}/actions/runs/{target_run_id}"
        if confirm is not True:
            return {
                "ok": False,
                "confirmation_required": True,
                "repo": canonical_repo,
                "project_id": resolved_pid,
                "run_id": target_run_id,
                "run": run_meta,
                "run_url": run_url,
                "message": (
                    f"准备重跑 {canonical_repo} 的失败工作流 Run #{target_run_id}。"
                    "请先向主人说明目标与影响，确认后再传入 confirm=true。"
                ),
            }

        try:
            res = self._run_client.rerun_workflow_run(canonical_repo, target_run_id, failed_only=True)
            if resolved_pid:
                res["project_id"] = resolved_pid
            return res
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                return {
                    "ok": False,
                    "error": "missing_actions_write_permission",
                    "repo": canonical_repo,
                    "run_id": target_run_id,
                    "run_url": run_url,
                    "message": "当前 GitHub App 缺少 actions:write 权限，无法远程重跑工作流；请在 GitHub 原页手动重跑或为 App 补充 Actions Read & Write 权限。",
                }
            return {
                "ok": False,
                "error": "github_api_error",
                "http_status": int(exc.code),
                "repo": canonical_repo,
                "run_id": target_run_id,
                "message": str(exc)[:200],
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": "github_api_error",
                "repo": canonical_repo,
                "run_id": target_run_id,
                "message": str(exc)[:200],
            }
