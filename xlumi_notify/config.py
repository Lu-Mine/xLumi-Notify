"""Configuration loader combining environment variables and sources JSON."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

from .models import (
    AppConfig,
    DEFAULT_COLLAB_EVENTS,
    DEFAULT_MONITOR_KIND,
    DingTalkConfig,
    DockerContainerConfig,
    GitHubRepoRule,
    MONITOR_KINDS,
    MagpieConfig,
    MonitorConfig,
    ProjectRuntimeConfig,
    SourceConfig,
    SystemdUnitConfig,
    Wb2apiConfig,
)

_PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SYSTEMD_UNIT_RE = re.compile(r"^[A-Za-z0-9@_.-]+\.(service|timer|socket)$")
_DOCKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class ConfigError(ValueError):
    """Raised when configuration is invalid or incomplete."""


def load_dotenv(path: Path) -> None:
    """Minimal .env parser; does not overwrite already-set process environment variables."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_str(name: str, default: str = "") -> str:
    val = os.environ.get(name)
    return default if val is None else val.strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"Invalid integer for {name}: {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"Invalid float for {name}: {raw!r}") from exc


def _env_csv(name: str) -> tuple[str, ...]:
    raw = _env_str(name)
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name)
    if not raw:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _json_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _normalize_workflow_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _load_json_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        raise ConfigError(f"Sources config file not found: {config_path}")
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Config root in {config_path} must be a JSON object")
    return data


def _resolve_config_path(explicit_path: str | None, *, dev_mode: bool) -> Path:
    if explicit_path:
        return Path(explicit_path)
    env_path = _env_str("XLUMI_NOTIFY_CONFIG")
    if env_path:
        return Path(env_path)
    prod_default = Path("config/sources.json")
    if prod_default.is_file():
        return prod_default
    example = Path("config/sources.example.json")
    if dev_mode and example.is_file():
        return example
    if example.is_file() and _env_str("DINGTALK_MODE", "mock") == "mock":
        return example
    return prod_default


def _parse_projects_config(raw_projects: Any) -> tuple[ProjectRuntimeConfig, ...]:
    if raw_projects is None:
        return ()
    if not isinstance(raw_projects, list):
        raise ConfigError("projects in sources.json must be a JSON array")

    projects: list[ProjectRuntimeConfig] = []
    seen_ids: set[str] = set()
    for item in raw_projects:
        if not isinstance(item, dict):
            raise ConfigError(f"Invalid project entry (must be object): {item!r}")
        project_id = str(item.get("project_id") or "").strip().lower()
        if not project_id or not _PROJECT_ID_RE.match(project_id):
            raise ConfigError(f"Invalid project_id in projects: {item.get('project_id')!r}")
        if project_id in seen_ids:
            raise ConfigError(f"Duplicate project_id in projects: {project_id!r}")
        seen_ids.add(project_id)

        name = str(item.get("name") or project_id).strip()
        github_repo = str(item.get("github_repo") or "").strip() or None
        if github_repo and not _GITHUB_REPO_RE.match(github_repo):
            raise ConfigError(f"Invalid github_repo for project {project_id!r}: {github_repo!r}")
        default_branch = str(item.get("default_branch") or "").strip() or None
        site_url = str(item.get("site_url") or "").strip() or None
        if site_url and not (site_url.startswith("http://") or site_url.startswith("https://")):
            raise ConfigError(f"Invalid site_url for project {project_id!r}: {site_url!r}")

        units: list[SystemdUnitConfig] = []
        raw_units = item.get("systemd_units") or []
        if not isinstance(raw_units, list):
            raise ConfigError(f"systemd_units must be a list for project {project_id!r}")
        for u in raw_units:
            if isinstance(u, str):
                unit_name = u.strip()
                allow_restart = False
                desc = ""
            elif isinstance(u, dict):
                unit_name = str(u.get("unit") or u.get("name") or "").strip()
                allow_restart = bool(u.get("allow_restart", False))
                desc = str(u.get("description") or "").strip()
            else:
                raise ConfigError(f"Invalid systemd_units item for project {project_id!r}: {u!r}")
            if unit_name and "." not in unit_name:
                unit_name = f"{unit_name}.service"
            if not unit_name or not _SYSTEMD_UNIT_RE.match(unit_name):
                raise ConfigError(f"Invalid systemd unit name for project {project_id!r}: {unit_name!r}")
            units.append(SystemdUnitConfig(unit=unit_name, allow_restart=allow_restart, description=desc))

        containers: list[DockerContainerConfig] = []
        raw_containers = item.get("docker_containers") or []
        if not isinstance(raw_containers, list):
            raise ConfigError(f"docker_containers must be a list for project {project_id!r}")
        for c in raw_containers:
            if isinstance(c, str):
                cname = c.strip()
                allow_restart = False
                desc = ""
            elif isinstance(c, dict):
                cname = str(c.get("name") or c.get("container") or "").strip()
                allow_restart = bool(c.get("allow_restart", False))
                desc = str(c.get("description") or "").strip()
            else:
                raise ConfigError(f"Invalid docker_containers item for project {project_id!r}: {c!r}")
            if not cname or not _DOCKER_NAME_RE.match(cname):
                raise ConfigError(f"Invalid docker container name for project {project_id!r}: {cname!r}")
            containers.append(DockerContainerConfig(name=cname, allow_restart=allow_restart, description=desc))

        health_urls: list[str] = []
        raw_urls = item.get("health_urls") or []
        if not isinstance(raw_urls, list):
            raise ConfigError(f"health_urls must be a list for project {project_id!r}")
        for raw_u in raw_urls:
            u_str = str(raw_u or "").strip()
            if not u_str:
                continue
            if not (u_str.startswith("http://") or u_str.startswith("https://")):
                raise ConfigError(f"Invalid health_url for project {project_id!r}: {u_str!r}")
            health_urls.append(u_str)

        log_paths: list[str] = []
        raw_logs = item.get("log_paths") or []
        if not isinstance(raw_logs, list):
            raise ConfigError(f"log_paths must be a list for project {project_id!r}")
        for raw_lp in raw_logs:
            lp = str(raw_lp or "").strip()
            if not lp:
                continue
            if not lp.startswith("/") or ".." in Path(lp).parts:
                raise ConfigError(f"Invalid log_path for project {project_id!r}: {lp!r} (must be absolute without '..')")
            log_paths.append(lp)

        wiki_folder = str(item.get("wiki_folder") or "").strip() or None
        todo_prefix = str(item.get("todo_prefix") or "").strip() or None
        raw_monitors = item.get("monitor_ids") or []
        if not isinstance(raw_monitors, list):
            raise ConfigError(f"monitor_ids must be a list for project {project_id!r}")
        monitor_ids = tuple(str(m).strip() for m in raw_monitors if str(m).strip())

        projects.append(
            ProjectRuntimeConfig(
                project_id=project_id,
                name=name,
                github_repo=github_repo,
                default_branch=default_branch,
                site_url=site_url,
                systemd_units=tuple(units),
                docker_containers=tuple(containers),
                health_urls=tuple(health_urls),
                log_paths=tuple(log_paths),
                wiki_folder=wiki_folder,
                todo_prefix=todo_prefix,
                monitor_ids=monitor_ids,
            )
        )
    return tuple(projects)


def load_config(
    config_path: str | None = None,
    *,
    env_file: str | None = ".env",
    dev_mode: bool = False,
) -> AppConfig:
    if env_file:
        load_dotenv(Path(env_file))

    dev_enabled = dev_mode or _env_str("XLUMI_NOTIFY_DEV").lower() in ("1", "true", "yes")
    resolved_path = _resolve_config_path(config_path, dev_mode=dev_enabled)
    raw = _load_json_config(resolved_path)

    dingtalk_mode = _env_str("DINGTALK_MODE", "mock").lower()
    if dingtalk_mode not in ("mock", "webhook", "app_oto"):
        raise ConfigError(
            f"Unsupported DINGTALK_MODE: {dingtalk_mode!r} (expected 'mock', 'webhook', or 'app_oto')"
        )

    is_live_mode = dingtalk_mode in ("webhook", "app_oto")
    if dev_enabled and is_live_mode:
        raise ConfigError(f"--dev mode cannot be combined with DINGTALK_MODE={dingtalk_mode}")

    github_secret = _env_str("GITHUB_WEBHOOK_SECRET")
    if not github_secret and dev_enabled:
        github_secret = "dev-github-webhook-secret"

    github_repos: list[GitHubRepoRule] = []
    for item in raw.get("github_repos", []):
        repo = str(item.get("repo", "")).strip()
        branch = str(item.get("branch", "")).strip()
        if not repo or "/" not in repo or not branch:
            raise ConfigError(f"Invalid github_repos entry: {item!r}")
        display_name = str(item.get("display_name") or repo.split("/", 1)[1]).strip()
        workflow_path = _normalize_workflow_path(
            str(item.get("workflow_path") or ".github/workflows/deploy.yml")
        )
        site_url = str(item.get("site_url") or "").strip() or None
        if site_url and not (site_url.startswith("http://") or site_url.startswith("https://")):
            raise ConfigError(f"Invalid site_url for {repo}: {site_url!r}")
        environment = str(item.get("environment") or "prod").strip()
        release_path = str(item.get("release_workflow_path") or "").strip()
        release_name = str(item.get("release_workflow_name") or "").strip()
        collab_events_raw = item.get("collab_events")
        collab_events = DEFAULT_COLLAB_EVENTS
        if isinstance(collab_events_raw, list):
            collab_events = tuple(str(x).strip() for x in collab_events_raw if str(x).strip())
        github_repos.append(
            GitHubRepoRule(
                repo=repo,
                display_name=display_name,
                branch=branch,
                workflow_path=workflow_path,
                site_url=site_url,
                environment=environment,
                release_workflow_path=_normalize_workflow_path(release_path) if release_path else None,
                release_workflow_name=release_name or None,
                collab_enabled=_json_bool(item.get("collab"), False),
                collab_events=collab_events,
            )
        )

    sources: dict[str, SourceConfig] = {}
    for item in raw.get("sources", []):
        source_id = str(item.get("source_id", "")).strip()
        if not source_id:
            raise ConfigError(f"Invalid source entry missing source_id: {item!r}")
        token_env = str(item.get("token_env", "")).strip()
        token = _env_str(token_env) if token_env else str(item.get("token", "")).strip()
        secret_env = str(item.get("webhook_secret_env", "")).strip()
        webhook_secret = _env_str(secret_env) if secret_env else str(item.get("webhook_secret", "")).strip()
        if secret_env and not webhook_secret and is_live_mode:
            raise ConfigError(
                f"Missing webhook secret for source {source_id!r} (set env var {secret_env})"
            )
        if not token and dev_enabled:
            token = f"dev-token-{source_id}"
        if not token and not webhook_secret:
            if is_live_mode:
                raise ConfigError(
                    f"Missing token for source {source_id!r} (set env var {token_env or '<token>'})"
                )
            # In non-dev mock mode, skip unconfigured optional sources unless referenced by a monitor.
            continue
        allowed_events = tuple(str(x).strip() for x in item.get("allowed_event_types", ["*"]) if str(x).strip())
        allowed_monitors = tuple(str(x).strip() for x in item.get("allowed_monitors", []) if str(x).strip())
        sources[source_id] = SourceConfig(
            source_id=source_id,
            token=token,
            allowed_event_types=allowed_events or ("*",),
            allowed_monitors=allowed_monitors,
            webhook_secret=webhook_secret,
        )

    monitors: list[MonitorConfig] = []
    default_alert_on_success = _env_bool("XLUMI_NOTIFY_ALERT_ON_SUCCESS", False)
    for item in raw.get("monitors", []):
        monitor_id = str(item.get("id", "")).strip()
        name = str(item.get("name", "")).strip() or monitor_id
        source_id = str(item.get("source_id", "")).strip()
        if not monitor_id or not source_id:
            raise ConfigError(f"Invalid monitor entry: {item!r}")
        expected_interval = int(item.get("expected_interval_seconds", 86400))
        grace = int(item.get("grace_seconds", 64800))
        startup_grace = int(item.get("startup_grace_seconds", expected_interval + grace))
        if expected_interval <= 0 or grace < 0 or startup_grace < 0:
            raise ConfigError(f"Invalid timing parameters for monitor {monitor_id!r}")
        action_url = str(item.get("action_url") or "").strip() or None
        if action_url and not (action_url.startswith("http://") or action_url.startswith("https://")):
            raise ConfigError(f"Invalid action_url for monitor {monitor_id!r}: {action_url!r}")

        kind = str(item.get("kind") or DEFAULT_MONITOR_KIND).strip().lower()
        if kind not in MONITOR_KINDS:
            raise ConfigError(
                f"Invalid kind for monitor {monitor_id!r}: {kind!r} (expected one of {list(MONITOR_KINDS)})"
            )
        probe_url = str(item.get("probe_url") or "").strip() or None
        if probe_url and not (probe_url.startswith("http://") or probe_url.startswith("https://")):
            raise ConfigError(f"Invalid probe_url for monitor {monitor_id!r}: {probe_url!r}")
        if kind == "probe" and not probe_url:
            raise ConfigError(f"probe_url is required for probe monitor {monitor_id!r}")
        probe_interval = int(item.get("probe_interval_seconds", 300))
        probe_timeout = float(item.get("probe_timeout_seconds", 8.0))
        failure_threshold = int(item.get("failure_threshold", 3))
        cert_expiry_days = int(item.get("cert_expiry_days", 14))
        if probe_interval <= 0:
            raise ConfigError(f"Invalid probe_interval_seconds for monitor {monitor_id!r}: {probe_interval}")
        if probe_timeout <= 0:
            raise ConfigError(f"Invalid probe_timeout_seconds for monitor {monitor_id!r}: {probe_timeout}")
        if failure_threshold <= 0:
            raise ConfigError(f"Invalid failure_threshold for monitor {monitor_id!r}: {failure_threshold}")
        if cert_expiry_days < 0:
            raise ConfigError(f"Invalid cert_expiry_days for monitor {monitor_id!r}: {cert_expiry_days}")

        monitors.append(
            MonitorConfig(
                id=monitor_id,
                name=name,
                source_id=source_id,
                environment=str(item.get("environment") or "prod").strip(),
                expected_interval_seconds=expected_interval,
                grace_seconds=grace,
                startup_grace_seconds=startup_grace,
                runbook_hint=str(item.get("runbook_hint") or "").strip(),
                action_url=action_url,
                kind=kind,
                project_id=str(item.get("project_id") or "").strip(),
                probe_url=probe_url,
                probe_interval_seconds=probe_interval,
                probe_timeout_seconds=probe_timeout,
                failure_threshold=failure_threshold,
                cert_expiry_days=cert_expiry_days,
                alert_on_success=_json_bool(item.get("alert_on_success"), default_alert_on_success),
            )
        )

    projects = _parse_projects_config(raw.get("projects"))

    webhook_url = _env_str("DINGTALK_WEBHOOK_URL") or None
    dingtalk_secret = _env_str("DINGTALK_SECRET") or None
    dingtalk_keyword = _env_str("DINGTALK_KEYWORD") or None
    app_key = _env_str("DINGTALK_APP_KEY") or None
    app_secret = _env_str("DINGTALK_APP_SECRET") or None
    robot_code = _env_str("DINGTALK_ROBOT_CODE") or app_key
    oto_user_ids = _env_csv("DINGTALK_OTO_USER_IDS")
    card_template_id = _env_str("DINGTALK_CARD_TEMPLATE_ID") or None
    chat_card_template_id = _env_str("DINGTALK_CHAT_CARD_TEMPLATE_ID") or None
    card_callback_route_key = _env_str("DINGTALK_CARD_CALLBACK_ROUTE_KEY") or None
    card_callback_secret = _env_str("DINGTALK_CARD_CALLBACK_SECRET") or None
    projects_base_id = _env_str("DINGTALK_PROJECTS_BASE_ID")
    projects_sheet_id = _env_str("DINGTALK_PROJECTS_SHEET_ID")
    wiki_root_node_id = _env_str("DINGTALK_WIKI_ROOT_NODE_ID")
    operator_union_id = _env_str("DINGTALK_OPERATOR_UNION_ID")
    api_base = _env_str("DINGTALK_API_BASE", "https://api.dingtalk.com").rstrip("/")
    at_on_error = _env_str("DINGTALK_AT_ON_ERROR", "none").lower()
    if at_on_error not in ("none", "all", "mobiles", "user_ids"):
        raise ConfigError(f"Invalid DINGTALK_AT_ON_ERROR: {at_on_error!r}")

    if dingtalk_mode == "webhook":
        if not webhook_url:
            raise ConfigError("DINGTALK_WEBHOOK_URL is required when DINGTALK_MODE=webhook")
        if not dingtalk_secret and not dingtalk_keyword:
            raise ConfigError(
                "Set DINGTALK_SECRET (recommended: 加签) or DINGTALK_KEYWORD when DINGTALK_MODE=webhook"
            )
        if not github_secret:
            raise ConfigError("GITHUB_WEBHOOK_SECRET is required when DINGTALK_MODE=webhook")
    elif dingtalk_mode == "app_oto":
        if not app_key or not app_secret:
            raise ConfigError("DINGTALK_APP_KEY and DINGTALK_APP_SECRET are required when DINGTALK_MODE=app_oto")
        if not oto_user_ids:
            raise ConfigError("DINGTALK_OTO_USER_IDS is required when DINGTALK_MODE=app_oto")
        if not github_secret:
            raise ConfigError("GITHUB_WEBHOOK_SECRET is required when DINGTALK_MODE=app_oto")

    default_db = "data/dev-notify.sqlite3" if dev_enabled else "data/xlumi-notify.sqlite3"
    default_mock_log = "data/dev-mock-dingtalk.jsonl" if dev_enabled else "data/mock-dingtalk.jsonl"

    dingtalk = DingTalkConfig(
        mode=dingtalk_mode,
        webhook_url=webhook_url,
        secret=dingtalk_secret,
        keyword=dingtalk_keyword,
        app_key=app_key,
        app_secret=app_secret,
        robot_code=robot_code,
        oto_user_ids=oto_user_ids,
        card_template_id=card_template_id,
        chat_card_template_id=chat_card_template_id,
        card_callback_route_key=card_callback_route_key,
        card_callback_secret=card_callback_secret,
        projects_base_id=projects_base_id,
        projects_sheet_id=projects_sheet_id,
        wiki_root_node_id=wiki_root_node_id,
        operator_union_id=operator_union_id,
        api_base=api_base,
        mock_log_path=_env_str("DINGTALK_MOCK_LOG", default_mock_log),
        timeout_seconds=_env_float("DINGTALK_TIMEOUT_SECONDS", 10.0),
        max_per_minute=_env_int("DINGTALK_MAX_PER_MINUTE", 18),
        at_on_error=at_on_error,
        at_mobiles=_env_csv("DINGTALK_AT_MOBILES"),
        at_user_ids=_env_csv("DINGTALK_AT_USER_IDS"),
    )

    admin_token = _env_str("ADMIN_TOKEN") or ("dev-admin-token" if dev_enabled else None)

    raw_magpie = raw.get("magpie") if isinstance(raw.get("magpie"), dict) else {}
    magpie_url = str(
        raw_magpie.get("base_url") or _env_str("MAGPIE_USAGE_URL", "http://127.0.0.1:8000")
    ).strip().rstrip("/")
    if magpie_url and not (magpie_url.startswith("http://") or magpie_url.startswith("https://")):
        raise ConfigError(f"Invalid magpie base_url: {magpie_url!r}")
    magpie_action_url = str(raw_magpie.get("action_url") or _env_str("MAGPIE_ACTION_URL")).strip() or None
    if magpie_action_url and not (
        magpie_action_url.startswith("http://") or magpie_action_url.startswith("https://")
    ):
        raise ConfigError(f"Invalid magpie action_url: {magpie_action_url!r}")
    magpie_poll = float(raw_magpie.get("poll_seconds") or _env_float("MAGPIE_POLL_SECONDS", 300.0))
    magpie_threshold = float(
        raw_magpie.get("error_rate_threshold") or _env_float("MAGPIE_ERROR_RATE_THRESHOLD", 0.05)
    )
    magpie_min_errors = int(raw_magpie.get("min_errors") or _env_int("MAGPIE_MIN_ERRORS", 20))
    if magpie_poll <= 0:
        raise ConfigError(f"Invalid magpie poll_seconds: {magpie_poll}")
    if not 0 < magpie_threshold <= 1:
        raise ConfigError(f"Invalid magpie error_rate_threshold: {magpie_threshold}")
    if magpie_min_errors <= 0:
        raise ConfigError(f"Invalid magpie min_errors: {magpie_min_errors}")
    magpie = MagpieConfig(
        base_url=magpie_url,
        token=_env_str("MAGPIE_USAGE_TOKEN"),
        period=str(raw_magpie.get("period") or _env_str("MAGPIE_USAGE_PERIOD", "30d")).strip(),
        poll_seconds=magpie_poll,
        error_rate_threshold=magpie_threshold,
        min_errors=magpie_min_errors,
        action_url=magpie_action_url,
    )

    raw_wb2api = raw.get("wb2api") if isinstance(raw.get("wb2api"), dict) else {}
    wb2api_url = str(
        raw_wb2api.get("base_url") or _env_str("WB2API_BASE_URL", "http://127.0.0.1:8318")
    ).strip().rstrip("/")
    if wb2api_url and not (wb2api_url.startswith("http://") or wb2api_url.startswith("https://")):
        raise ConfigError(f"Invalid wb2api base_url: {wb2api_url!r}")
    wb2api_timeout = float(
        raw_wb2api.get("timeout_seconds") or _env_float("WB2API_TIMEOUT_SECONDS", 8.0)
    )
    if wb2api_timeout <= 0:
        raise ConfigError(f"Invalid wb2api timeout_seconds: {wb2api_timeout}")
    wb2api_low_credit = int(
        raw_wb2api.get("low_credit_threshold") or _env_int("WB2API_LOW_CREDIT_THRESHOLD", 100)
    )
    if wb2api_low_credit < 0:
        raise ConfigError(f"Invalid wb2api low_credit_threshold: {wb2api_low_credit}")
    wb2api_expiry_days = int(
        raw_wb2api.get("expiry_warn_days") or _env_int("WB2API_EXPIRY_WARN_DAYS", 7)
    )
    if wb2api_expiry_days < 0:
        raise ConfigError(f"Invalid wb2api expiry_warn_days: {wb2api_expiry_days}")
    wb2api_burn_reserve = int(
        raw_wb2api.get("burn_reserve_credits") or _env_int("WB2API_BURN_RESERVE_CREDITS", 10)
    )
    if wb2api_burn_reserve < 0:
        raise ConfigError(f"Invalid wb2api burn_reserve_credits: {wb2api_burn_reserve}")
    wb2api_burn_min = int(
        raw_wb2api.get("burn_min_credits") or _env_int("WB2API_BURN_MIN_CREDITS", 50)
    )
    if wb2api_burn_min < 0:
        raise ConfigError(f"Invalid wb2api burn_min_credits: {wb2api_burn_min}")
    wb2api_gate_wait = float(
        raw_wb2api.get("automation_gate_wait_seconds")
        or _env_float("WB2API_AUTOMATION_GATE_WAIT_SECONDS", 240.0)
    )
    if wb2api_gate_wait < 0:
        raise ConfigError(f"Invalid wb2api automation_gate_wait_seconds: {wb2api_gate_wait}")
    wb2api_step_gap = float(
        raw_wb2api.get("automation_step_gap_seconds")
        or _env_float("WB2API_AUTOMATION_STEP_GAP_SECONDS", 5.0)
    )
    if wb2api_step_gap < 0:
        raise ConfigError(f"Invalid wb2api automation_step_gap_seconds: {wb2api_step_gap}")
    wb2api_ops_tick = float(
        raw_wb2api.get("ops_tick_seconds") or _env_float("WB2API_OPS_TICK_SECONDS", 60.0)
    )
    if wb2api_ops_tick <= 0:
        raise ConfigError(f"Invalid wb2api ops_tick_seconds: {wb2api_ops_tick}")
    wb2api_watch = float(
        raw_wb2api.get("watch_seconds") or _env_float("WB2API_WATCH_SECONDS", 1800.0)
    )
    if wb2api_watch <= 0:
        raise ConfigError(f"Invalid wb2api watch_seconds: {wb2api_watch}")
    wb2api_expiry_alert = int(
        raw_wb2api.get("expiry_alert_credits") or _env_int("WB2API_EXPIRY_ALERT_CREDITS", 100)
    )
    if wb2api_expiry_alert < 0:
        raise ConfigError(f"Invalid wb2api expiry_alert_credits: {wb2api_expiry_alert}")
    wb2api_alert_cooldown = float(
        raw_wb2api.get("alert_cooldown_hours") or _env_float("WB2API_ALERT_COOLDOWN_HOURS", 24.0)
    )
    if wb2api_alert_cooldown < 0:
        raise ConfigError(f"Invalid wb2api alert_cooldown_hours: {wb2api_alert_cooldown}")
    wb2api = Wb2apiConfig(
        base_url=wb2api_url,
        api_key=str(raw_wb2api.get("api_key") or _env_str("WB2API_API_KEY")).strip(),
        timeout_seconds=wb2api_timeout,
        low_credit_threshold=wb2api_low_credit,
        expiry_warn_days=wb2api_expiry_days,
        burn_reserve_credits=wb2api_burn_reserve,
        burn_min_credits=wb2api_burn_min,
        automation_gate_wait_seconds=wb2api_gate_wait,
        automation_step_gap_seconds=wb2api_step_gap,
        ops_tick_seconds=wb2api_ops_tick,
        watch_seconds=wb2api_watch,
        expiry_alert_credits=wb2api_expiry_alert,
        alert_cooldown_hours=wb2api_alert_cooldown,
    )

    return AppConfig(
        host=_env_str("XLUMI_NOTIFY_HOST", "127.0.0.1"),
        port=_env_int("XLUMI_NOTIFY_PORT", 8787),
        db_path=_env_str("XLUMI_NOTIFY_DB", default_db),
        display_tz_offset_hours=_env_int("XLUMI_NOTIFY_TZ_OFFSET_HOURS", 8),
        github_webhook_secret=github_secret,
        github_repos=tuple(github_repos),
        projects=projects,
        public_base_url=_env_str("XLUMI_NOTIFY_PUBLIC_BASE_URL").rstrip("/"),
        github_app_id=_env_str("GITHUB_APP_ID"),
        github_app_installation_id=_env_str("GITHUB_APP_INSTALLATION_ID"),
        github_app_private_key_path=_env_str("GITHUB_APP_PRIVATE_KEY_PATH"),
        sources=sources,
        monitors=tuple(monitors),
        dingtalk=dingtalk,
        magpie=magpie,
        wb2api=wb2api,
        admin_token=admin_token,
        llm_base_url=_env_str("LLM_BASE_URL").rstrip("/"),
        llm_api_key=_env_str("LLM_API_KEY"),
        llm_model=_env_str("LLM_MODEL", "group/fast"),
        bot_chat_timeout_seconds=_env_float("BOT_CHAT_TIMEOUT_SECONDS", 45.0),
        worker_poll_seconds=_env_float("WORKER_POLL_SECONDS", 2.0),
        monitor_check_seconds=_env_float("MONITOR_CHECK_SECONDS", 30.0),
        retry_base_seconds=_env_float("RETRY_BASE_SECONDS", 15.0),
        retry_max_seconds=_env_float("RETRY_MAX_SECONDS", 300.0),
        max_delivery_attempts=_env_int("MAX_DELIVERY_ATTEMPTS", 8),
    )
