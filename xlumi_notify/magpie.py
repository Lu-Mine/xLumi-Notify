"""Magpie 网关用量聚合：把持续失败折成一条事件，而不是逐次上报。

`/v1/magpie/usage` 返回的是滚动窗口内的累计量（calls/errors/canceled 以及按 provider、
model 分组的累计数）。采集器每轮取一次快照，与上一轮相减得到这一窗口内的真实增量：

- 取消（canceled，典型是 499 agent_canceled）是调用方主动打断，不计入失败率；
- 增量为负说明滚动窗口滑走了一段旧数据，这一轮只用来重设基线，不判定；
- 失败数达到 min_errors 且失败率超过 error_rate_threshold 才算降级，降级期间保持静默；
- 恢复到阈值以下再出一条恢复卡。

状态存在 SQLite 的 internal_state 里，重启后基线仍在，不会因为一次重启丢窗口。
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .clock import Clock, format_iso_datetime
from .db import NotifyStore
from .models import MagpieConfig, NormalizedEvent

logger = logging.getLogger(__name__)

USAGE_PATH = "/v1/magpie/usage"
BASELINE_KEY = "magpie.usage.baseline"
INCIDENT_KEY = "magpie.incident"
SNAPSHOT_TIMEOUT_SECONDS = 20.0
MAX_LISTED_SOURCES = 2


@dataclass(frozen=True)
class UsageSnapshot:
    """One reading of the gateway's rolling totals."""

    calls: int
    errors: int
    canceled: int
    retried: int
    cost: float
    providers: dict[str, int] = field(default_factory=dict)
    models: dict[str, int] = field(default_factory=dict)

    def to_state(self, *, at: str) -> dict[str, Any]:
        return {
            "at": at,
            "calls": self.calls,
            "errors": self.errors,
            "canceled": self.canceled,
            "retried": self.retried,
            "cost": round(self.cost, 4),
            "providers": self.providers,
            "models": self.models,
        }


def _as_count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _as_error_map(entries: Any, id_keys: tuple[str, ...]) -> dict[str, int]:
    """Collapse a per-provider / per-model breakdown into {label: error count}."""
    mapped: dict[str, int] = {}
    if not isinstance(entries, list):
        return mapped
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        errors = _as_count(entry.get("errors"))
        if errors <= 0:
            continue
        label = ""
        for key in id_keys:
            candidate = str(entry.get(key) or "").strip()
            if candidate:
                label = candidate
                break
        if label:
            mapped[label] = mapped.get(label, 0) + errors
    return mapped


def parse_usage(payload: Any) -> UsageSnapshot | None:
    if not isinstance(payload, dict):
        return None
    calls = _as_count(payload.get("calls"))
    if calls <= 0:
        return None
    return UsageSnapshot(
        calls=calls,
        errors=_as_count(payload.get("errors")),
        canceled=_as_count(payload.get("canceled")),
        retried=_as_count(payload.get("retried")),
        cost=float(payload.get("cost") or 0.0) if isinstance(payload.get("cost"), (int, float)) else 0.0,
        providers=_as_error_map(payload.get("providerKeys"), ("provider", "id")),
        models=_as_error_map(payload.get("models"), ("id", "model")),
    )


def fetch_usage(cfg: MagpieConfig, *, timeout: float = SNAPSHOT_TIMEOUT_SECONDS) -> UsageSnapshot | None:
    """Read one usage snapshot. Any failure is logged once and treated as "no reading"."""
    url = cfg.base_url.rstrip("/") + USAGE_PATH
    if cfg.period:
        url = f"{url}?period={cfg.period}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {cfg.token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("Magpie usage poll failed: %s", type(exc).__name__)
        return None
    try:
        return parse_usage(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("Magpie usage poll returned invalid JSON")
        return None


@dataclass(frozen=True)
class Delta:
    calls: int
    errors: int
    canceled: int
    cost: float
    providers: dict[str, int]
    models: dict[str, int]

    @property
    def effective_calls(self) -> int:
        return max(0, self.calls - self.canceled)

    @property
    def error_rate(self) -> float:
        return (self.errors / self.effective_calls) if self.effective_calls > 0 else 0.0


def compute_delta(previous: dict[str, Any], current: UsageSnapshot) -> Delta | None:
    """Difference against the last reading; None when counters went backwards."""
    fields = ("calls", "errors", "canceled")
    deltas: dict[str, int] = {}
    for name in fields:
        before = _as_count(previous.get(name))
        after = _as_count(getattr(current, name))
        if after < before:
            return None
        deltas[name] = after - before
    before_cost = previous.get("cost")
    cost_before = float(before_cost) if isinstance(before_cost, (int, float)) else 0.0
    cost_delta = max(0.0, current.cost - cost_before)

    def _map_delta(previous_map: Any, current_map: dict[str, int]) -> dict[str, int]:
        if not isinstance(previous_map, dict):
            return dict(current_map)
        out: dict[str, int] = {}
        for label, count in current_map.items():
            before = _as_count(previous_map.get(label))
            change = count - before
            if change > 0:
                out[label] = change
        return out

    return Delta(
        calls=deltas["calls"],
        errors=deltas["errors"],
        canceled=deltas["canceled"],
        cost=cost_delta,
        providers=_map_delta(previous.get("providers"), current.providers),
        models=_map_delta(previous.get("models"), current.models),
    )


def _top_sources(mapping: dict[str, int], limit: int = MAX_LISTED_SOURCES) -> list[tuple[str, int]]:
    return sorted(mapping.items(), key=lambda item: (-item[1], item[0]))[:limit]


def _format_rate(rate: float) -> str:
    return f"{rate * 100:.1f}%"


def _format_window(seconds: float) -> str:
    minutes = max(1, int(round(seconds / 60)))
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, rest = divmod(minutes, 60)
    return f"{hours} 小时" if rest == 0 else f"{hours} 小时 {rest} 分"


def _summarize_failures(delta: Delta) -> str:
    parts = []
    for label, count in _top_sources(delta.providers):
        parts.append(f"{label} {count}")
    if not parts:
        for label, count in _top_sources(delta.models):
            parts.append(f"{label} {count}")
    return " · ".join(parts) if parts else "-"


def poll_magpie_usage(
    store: NotifyStore,
    cfg: MagpieConfig,
    clock: Clock,
) -> NormalizedEvent | None:
    """Poll once and return an event only when the verdict changes."""
    if not cfg.enabled:
        return None
    snapshot = fetch_usage(cfg)
    now = clock.now()
    now_iso = format_iso_datetime(now)
    if snapshot is None:
        return None

    raw_previous = store.get_state(BASELINE_KEY)
    store.set_state(BASELINE_KEY, json.dumps(snapshot.to_state(at=now_iso), ensure_ascii=False), now)
    if not raw_previous:
        return None
    try:
        previous = json.loads(raw_previous)
    except json.JSONDecodeError:
        return None
    if not isinstance(previous, dict):
        return None

    delta = compute_delta(previous, snapshot)
    if delta is None or delta.calls <= 0:
        return None

    degraded = delta.errors >= cfg.min_errors and delta.error_rate >= cfg.error_rate_threshold
    was_degraded = store.get_state(INCIDENT_KEY) == "degraded"
    bucket = now.strftime("%Y%m%dT%H%M")
    window = _format_window(cfg.poll_seconds)

    if degraded and not was_degraded:
        store.set_state(INCIDENT_KEY, "degraded", now)
        sources = _summarize_failures(delta)
        return NormalizedEvent(
            source_id="magpie",
            event_key=f"magpie:degraded:{bucket}",
            event_type="magpie.degraded",
            environment="prod",
            severity="error",
            title="网关调用失败率上升",
            summary=(
                f"{window}内 {delta.effective_calls} 次调用失败 {delta.errors} 次"
                f"（{_format_rate(delta.error_rate)}），取消 {delta.canceled} 次已排除"
            ),
            occurred_at=now_iso,
            url=cfg.action_url,
            meta={
                "project_id": "magpie",
                "window_seconds": int(cfg.poll_seconds),
                "window": window,
                "calls": delta.calls,
                "effective_calls": delta.effective_calls,
                "errors": delta.errors,
                "canceled": delta.canceled,
                "error_rate": round(delta.error_rate, 4),
                "cost": round(delta.cost, 4),
                "top_sources": sources,
                "threshold": round(cfg.error_rate_threshold, 4),
                "min_errors": cfg.min_errors,
            },
        )

    if not degraded and was_degraded:
        store.set_state(INCIDENT_KEY, "healthy", now)
        return NormalizedEvent(
            source_id="magpie",
            event_key=f"magpie:recovered:{bucket}",
            event_type="magpie.recovered",
            environment="prod",
            severity="recovery",
            title="网关调用恢复正常",
            summary=(
                f"{window}内 {delta.effective_calls} 次调用失败 {delta.errors} 次"
                f"（{_format_rate(delta.error_rate)}），已低于 {_format_rate(cfg.error_rate_threshold)} 阈值"
            ),
            occurred_at=now_iso,
            url=cfg.action_url,
            meta={
                "project_id": "magpie",
                "window_seconds": int(cfg.poll_seconds),
                "window": window,
                "calls": delta.calls,
                "effective_calls": delta.effective_calls,
                "errors": delta.errors,
                "canceled": delta.canceled,
                "error_rate": round(delta.error_rate, 4),
                "cost": round(delta.cost, 4),
                "top_sources": _summarize_failures(delta),
                "threshold": round(cfg.error_rate_threshold, 4),
                "min_errors": cfg.min_errors,
            },
        )

    return None
