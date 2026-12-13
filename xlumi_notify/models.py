"""Core domain dataclasses."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


DEFAULT_COLLAB_EVENTS = ("pr_merged", "pr_opened", "issue_opened")


@dataclass(frozen=True)
class GitHubRepoRule:
    repo: str
    display_name: str
    branch: str
    workflow_path: str = ".github/workflows/deploy.yml"
    site_url: str | None = None
    environment: str = "prod"
    # 发版工作流（tag 触发时没有 head_branch，按 workflow 路径/名称命中即可）
    release_workflow_path: str | None = None
    release_workflow_name: str | None = None
    # PR / Issue 协作事件：默认关闭，仓库配置里显式打开才报
    collab_enabled: bool = False
    collab_events: tuple[str, ...] = DEFAULT_COLLAB_EVENTS


@dataclass(frozen=True)
class SystemdUnitConfig:
    unit: str
    allow_restart: bool = False
    description: str = ""


@dataclass(frozen=True)
class DockerContainerConfig:
    name: str
    allow_restart: bool = False
    description: str = ""


@dataclass(frozen=True)
class ProjectRuntimeConfig:
    project_id: str
    name: str
    github_repo: str | None = None
    default_branch: str | None = None
    site_url: str | None = None
    systemd_units: tuple[SystemdUnitConfig, ...] = ()
    docker_containers: tuple[DockerContainerConfig, ...] = ()
    health_urls: tuple[str, ...] = ()
    log_paths: tuple[str, ...] = ()
    wiki_folder: str | None = None
    todo_prefix: str | None = None
    monitor_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceConfig:
    source_id: str
    token: str
    allowed_event_types: tuple[str, ...] = ("*",)
    allowed_monitors: tuple[str, ...] = ()
    # new-api 类站点的 Webhook Secret：只用来验 X-Webhook-Signature，不进 URL。
    webhook_secret: str = ""


MONITOR_KINDS = ("heartbeat", "probe")
DEFAULT_MONITOR_KIND = "heartbeat"


@dataclass(frozen=True)
class MonitorConfig:
    id: str
    name: str
    source_id: str
    environment: str = "prod"
    expected_interval_seconds: int = 86400
    grace_seconds: int = 64800
    startup_grace_seconds: int = 151200
    runbook_hint: str = ""
    action_url: str | None = None
    # "heartbeat": dead-man's switch fed by source-reported backup.*/heartbeat.* events.
    # "probe": the service itself GETs probe_url on a timer and alerts on threshold failures.
    kind: str = DEFAULT_MONITOR_KIND
    project_id: str = ""
    probe_url: str | None = None
    probe_interval_seconds: int = 300
    probe_timeout_seconds: float = 8.0
    failure_threshold: int = 3
    cert_expiry_days: int = 14
    # Only when true do routine successes produce a "正常" card; default keeps them silent.
    alert_on_success: bool = False


@dataclass(frozen=True)
class DingTalkConfig:
    mode: str = "mock"  # "mock" | "webhook" | "app_oto"
    webhook_url: str | None = None
    secret: str | None = None
    keyword: str | None = None
    app_key: str | None = None
    app_secret: str | None = None
    robot_code: str | None = None
    oto_user_ids: tuple[str, ...] = ()
    card_template_id: str | None = None
    chat_card_template_id: str | None = None
    card_callback_route_key: str | None = None
    card_callback_secret: str | None = None
    projects_base_id: str = ""
    projects_sheet_id: str = ""
    wiki_root_node_id: str = ""
    operator_union_id: str = ""
    api_base: str = "https://api.dingtalk.com"
    mock_log_path: str = "data/mock-dingtalk.jsonl"
    timeout_seconds: float = 10.0
    max_per_minute: int = 18
    at_on_error: str = "none"  # "none" | "all" | "mobiles" | "user_ids"
    at_mobiles: tuple[str, ...] = ()
    at_user_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class MagpieConfig:
    """Gateway usage aggregation: poll /v1/magpie/usage and alert on sustained failure."""

    base_url: str = ""
    token: str = ""
    period: str = "30d"
    poll_seconds: float = 300.0
    error_rate_threshold: float = 0.05
    min_errors: int = 20
    action_url: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.base_url)


@dataclass(frozen=True)
class Wb2apiConfig:
    """WorkBuddy2API panel: read-only views plus the confirmation-gated write ops."""

    base_url: str = ""
    api_key: str = ""
    timeout_seconds: float = 8.0
    low_credit_threshold: int = 100
    expiry_warn_days: int = 7
    # 快过期调度把 reserve 压到的下限；只有到期量 ≥ burn_min_credits 的号才改路由。
    burn_reserve_credits: int = 10
    burn_min_credits: int = 50
    automation_gate_wait_seconds: float = 240.0
    automation_step_gap_seconds: float = 5.0
    ops_tick_seconds: float = 60.0
    # 主动告警：低余额/快过期/自动化部分失败/还原失败的轮询间隔与到期告警门槛。
    watch_seconds: float = 1800.0
    expiry_alert_credits: int = 100
    # 同一个账号/同一批到期的重复提醒冷却：默认一天内只提醒一次。
    alert_cooldown_hours: float = 24.0

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key)


@dataclass(frozen=True)
class AppConfig:
    host: str = "127.0.0.1"
    port: int = 8787
    db_path: str = "data/xlumi-notify.sqlite3"
    display_tz_offset_hours: int = 8
    github_webhook_secret: str = ""
    github_repos: tuple[GitHubRepoRule, ...] = ()
    projects: tuple[ProjectRuntimeConfig, ...] = ()
    public_base_url: str = ""
    github_app_id: str = ""
    github_app_installation_id: str = ""
    github_app_private_key_path: str = ""
    sources: dict[str, SourceConfig] = field(default_factory=dict)
    monitors: tuple[MonitorConfig, ...] = ()
    dingtalk: DingTalkConfig = field(default_factory=DingTalkConfig)
    magpie: MagpieConfig = field(default_factory=MagpieConfig)
    wb2api: Wb2apiConfig = field(default_factory=Wb2apiConfig)
    admin_token: str | None = None
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "group/fast"
    bot_chat_timeout_seconds: float = 45.0
    worker_poll_seconds: float = 2.0
    monitor_check_seconds: float = 30.0
    retry_base_seconds: float = 15.0
    retry_max_seconds: float = 300.0
    max_delivery_attempts: int = 8


@dataclass(frozen=True)
class NormalizedEvent:
    source_id: str
    event_key: str
    event_type: str
    environment: str
    severity: str  # "info" | "warning" | "error" | "recovery"
    title: str
    summary: str
    occurred_at: str
    url: str | None = None
    secondary_url: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    source_delivery_id: str | None = None
    monitor_id: str | None = None


@dataclass(frozen=True)
class IngestResult:
    status: str  # "enqueued" | "duplicate" | "suppressed" | "ignored"
    event_id: int | None = None
    delivery_id: int | None = None
    reason: str | None = None
    monitor_state: str | None = None


@dataclass(frozen=True)
class DeliveryRecord:
    id: int
    event_id: int
    channel: str
    status: str
    payload_json: str
    attempts: int
    max_attempts: int
    next_attempt_at: str
    last_error: str | None
    last_http_status: int | None
    last_errcode: int | None
    sent_at: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SendOutcome:
    ok: bool
    retryable: bool = False
    rate_limited: bool = False
    http_status: int | None = None
    errcode: int | None = None
    errmsg: str | None = None
