"""Configuration loader combining environment variables and sources JSON."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .models import AppConfig, DingTalkConfig, GitHubRepoRule, MonitorConfig, SourceConfig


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
        github_repos.append(
            GitHubRepoRule(
                repo=repo,
                display_name=display_name,
                branch=branch,
                workflow_path=workflow_path,
                site_url=site_url,
                environment=environment,
            )
        )

    sources: dict[str, SourceConfig] = {}
    for item in raw.get("sources", []):
        source_id = str(item.get("source_id", "")).strip()
        if not source_id:
            raise ConfigError(f"Invalid source entry missing source_id: {item!r}")
        token_env = str(item.get("token_env", "")).strip()
        token = _env_str(token_env) if token_env else str(item.get("token", "")).strip()
        if not token and dev_enabled:
            token = f"dev-token-{source_id}"
        if not token:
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
        )

    monitors: list[MonitorConfig] = []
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
            )
        )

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

    return AppConfig(
        host=_env_str("XLUMI_NOTIFY_HOST", "127.0.0.1"),
        port=_env_int("XLUMI_NOTIFY_PORT", 8787),
        db_path=_env_str("XLUMI_NOTIFY_DB", default_db),
        display_tz_offset_hours=_env_int("XLUMI_NOTIFY_TZ_OFFSET_HOURS", 8),
        github_webhook_secret=github_secret,
        github_repos=tuple(github_repos),
        public_base_url=_env_str("XLUMI_NOTIFY_PUBLIC_BASE_URL").rstrip("/"),
        github_app_id=_env_str("GITHUB_APP_ID"),
        github_app_installation_id=_env_str("GITHUB_APP_INSTALLATION_ID"),
        github_app_private_key_path=_env_str("GITHUB_APP_PRIVATE_KEY_PATH"),
        sources=sources,
        monitors=tuple(monitors),
        dingtalk=dingtalk,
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
