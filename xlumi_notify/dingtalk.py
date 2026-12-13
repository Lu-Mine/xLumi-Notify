"""DingTalk payload formatting, HMAC signing, rate limiting, and webhook/mock senders."""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
from pathlib import Path
import threading
from typing import Any, Callable, Protocol
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from .clock import Clock, format_display_time, format_iso_datetime, parse_iso_datetime
from .models import DingTalkConfig, NormalizedEvent, SendOutcome
from .run_view import build_mobile_run_url


logger = logging.getLogger("xlumi_notify.dingtalk")

RETRYABLE_DINGTALK_ERRCODES = {
    -1,      # system busy
    88,      # system busy / transient
    90018,   # transient throttle
    130101,  # custom robot send rate limit (20 messages / min)
}

RATE_LIMIT_DINGTALK_ERRCODES = {
    130101,
    90018,
}


def compute_dingtalk_signature(secret: str, timestamp_ms: int) -> str:
    """Compute URL-encoded base64 HMAC-SHA256 signature for DingTalk custom robot."""
    string_to_sign = f"{timestamp_ms}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    return urllib.parse.quote_plus(base64.b64encode(digest).decode("utf-8"))


def sign_dingtalk_url(webhook_url: str, secret: str | None, timestamp_ms: int) -> str:
    """Attach timestamp and sign query parameters when secret is configured."""
    if not secret:
        return webhook_url
    sign = compute_dingtalk_signature(secret, timestamp_ms)
    parsed = urllib.parse.urlsplit(webhook_url)
    query_items = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    # Remove any pre-existing timestamp/sign before re-signing.
    filtered = [(k, v) for k, v in query_items if k not in ("timestamp", "sign")]
    base_query = urllib.parse.urlencode(filtered)
    suffix = f"timestamp={timestamp_ms}&sign={sign}"
    new_query = f"{base_query}&{suffix}" if base_query else suffix
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def _escape_md_inline(text: str) -> str:
    return text.replace("\r", " ").replace("\n", " ").strip()


def _format_links_line(event: NormalizedEvent) -> str | None:
    links: list[str] = []
    if event.event_type == "deploy.succeeded":
        if event.url:
            links.append(f"[打开站点]({event.url})")
        if event.secondary_url:
            links.append(f"[查看运行记录]({event.secondary_url})")
    elif event.event_type == "deploy.failed":
        if event.url:
            links.append(f"[查看运行记录]({event.url})")
        if event.secondary_url:
            links.append(f"[打开站点]({event.secondary_url})")
    else:
        if event.url:
            links.append(f"[查看详情]({event.url})")
        if event.secondary_url:
            links.append(f"[关联入口]({event.secondary_url})")
    if not links:
        return None
    return "- 入口：" + " · ".join(links)


def render_dingtalk_payload(
    event: NormalizedEvent,
    config: DingTalkConfig,
    *,
    tz_offset_hours: int = 8,
    public_base_url: str = "",
    run_view_secret: str = "",
) -> dict[str, Any]:
    """Render a NormalizedEvent into a DingTalk custom-robot markdown payload."""
    occurred_display = format_display_time(parse_iso_datetime(event.occurred_at), tz_offset_hours)
    lines: list[str] = []

    if event.event_type in ("deploy.succeeded", "deploy.failed"):
        is_ok = event.event_type == "deploy.succeeded"
        label = "部署成功" if is_ok else "部署失败"
        display_name = str(event.meta.get("display_name") or event.meta.get("repo") or event.title)
        branch = str(event.meta.get("branch") or "")
        attempt = event.meta.get("run_attempt")
        commit_sha = str(event.meta.get("commit_sha") or "")
        commit_msg = _escape_md_inline(str(event.meta.get("commit_message") or ""))
        actor = str(event.meta.get("actor") or "")
        conclusion = str(event.meta.get("conclusion") or "")
        duration_sec = event.meta.get("duration_seconds")

        title = f"[{label}] {display_name}" + (f" ({branch})" if branch else "")
        lines.append(f"### {label} · {display_name}")

        meta_parts = [f"环境：`{event.environment}`"]
        if branch:
            meta_parts.append(f"分支：`{branch}`")
        if attempt:
            meta_parts.append(f"第 {attempt} 次尝试")
        if not is_ok and conclusion:
            meta_parts.append(f"结论：`{conclusion}`")
        lines.append("- " + " · ".join(meta_parts))

        if commit_sha or commit_msg:
            commit_text = f"`{commit_sha}` {commit_msg}".strip() if commit_sha else commit_msg
            lines.append(f"- 提交：{commit_text}")

        tail_parts: list[str] = []
        if actor:
            tail_parts.append(f"触发：{actor}")
        if isinstance(duration_sec, (int, float)) and duration_sec >= 0:
            tail_parts.append(f"耗时：{int(duration_sec)}s")
        tail_parts.append(f"时间：{occurred_display}")
        lines.append("- " + " · ".join(tail_parts))

        link_line = _format_links_line(event)
        if link_line:
            lines.append(link_line)

    elif event.event_type in ("monitor.overdue", "monitor.failed", "monitor.recovered"):
        label_map = {
            "monitor.overdue": "备份逾期" if "backup" in (event.monitor_id or "") else "监控逾期",
            "monitor.failed": "备份失败" if "backup" in (event.monitor_id or "") else "监控失败",
            "monitor.recovered": "备份恢复" if "backup" in (event.monitor_id or "") else "监控恢复",
        }
        label = label_map[event.event_type]
        monitor_name = str(event.meta.get("monitor_name") or event.title)
        title = f"[{label}] {monitor_name}"
        lines.append(f"### {label} · {monitor_name}")
        lines.append(f"- 环境：`{event.environment}` · 时间：{occurred_display}")
        lines.append(f"- 摘要：{_escape_md_inline(event.summary)}")

        last_success_at = event.meta.get("last_success_at")
        if event.event_type == "monitor.overdue":
            if last_success_at:
                last_ok_display = format_display_time(parse_iso_datetime(str(last_success_at)), tz_offset_hours)
                elapsed_h = event.meta.get("elapsed_hours")
                threshold_h = event.meta.get("threshold_hours")
                lines.append(
                    f"- 上次成功：{last_ok_display}（已过 {elapsed_h}h，阈值 {threshold_h}h）"
                )
            else:
                lines.append("- 上次成功：尚无成功心跳（已过首次上线宽限期）")
        elif event.event_type == "monitor.recovered":
            prev_state = event.meta.get("previous_state")
            downtime_h = event.meta.get("incident_duration_hours")
            if prev_state:
                detail = f"{prev_state}"
                if downtime_h is not None:
                    detail += f"，持续 {downtime_h}h"
                lines.append(f"- 恢复前状态：{detail}")
            if "backup" in (event.monitor_id or ""):
                lines.append("- 说明：仅确认最新快照已保存，不含恢复演练校验")

        runbook_hint = str(event.meta.get("runbook_hint") or "").strip()
        if runbook_hint and event.event_type != "monitor.recovered":
            lines.append(f"- 排查：{runbook_hint}")

        link_line = _format_links_line(event)
        if link_line:
            lines.append(link_line)

    else:
        ctx = build_card_context(
            event,
            tz_offset_hours=tz_offset_hours,
            public_base_url=public_base_url,
            run_view_secret=run_view_secret,
        )
        _matched_key, layout = render_card_layout(event, ctx=ctx)
        label = layout.label or SEVERITY_LABELS.get(event.severity, "通知")
        title = f"[{label}] {_escape_md_inline(layout.header_title) or _escape_md_inline(event.title)}"
        lines.extend(_markdown_lines_from_layout(layout, event, ctx))

    at_payload: dict[str, Any] = {
        "atMobiles": [],
        "atUserIds": [],
        "isAtAll": False,
    }
    if event.severity == "error":
        if config.at_on_error == "all":
            at_payload["isAtAll"] = True
        elif config.at_on_error == "mobiles" and config.at_mobiles:
            at_payload["atMobiles"] = list(config.at_mobiles)
            lines.append("\n" + " ".join(f"@{m}" for m in config.at_mobiles))
        elif config.at_on_error == "user_ids" and config.at_user_ids:
            at_payload["atUserIds"] = list(config.at_user_ids)
            lines.append("\n" + " ".join(f"@{u}" for u in config.at_user_ids))

    text = "\n".join(lines)
    if config.keyword and config.keyword not in text:
        text = f"{config.keyword}\n{text}"

    return {
        "msgtype": "markdown",
        "markdown": {
            "title": title[:120],
            "text": text,
        },
        "at": at_payload,
        "card": render_card_params(
            event,
            summary_title=title[:120],
            tz_offset_hours=tz_offset_hours,
            public_base_url=public_base_url,
            run_view_secret=run_view_secret,
        ),
    }


DEFAULT_ICON_BASE_URL = "https://n0t1fy.xlumi.cn/icons"
ICON_ASSET_VERSION = "2"

HEADER_COLOR_TOKENS: dict[str, tuple[str, str]] = {
    "green": ("extended_green0_color", "common_green1_color"),
    "red": ("extended_red0_color", "common_red1_color"),
    "orange": ("extended_yellow0_color", "common_orange1_color"),
    "blue": ("extended_blue0_color", "common_blue1_color"),
}

SEVERITY_LABELS: dict[str, str] = {
    "info": "通知",
    "warning": "告警",
    "error": "故障",
    "recovery": "恢复",
}

SEVERITY_STYLES: dict[str, tuple[str, str]] = {
    "info": ("blue", "status-info"),
    "warning": ("orange", "status-warn"),
    "error": ("red", "status-err"),
    "recovery": ("green", "status-ok"),
}

EVENT_FAMILY_LABELS: dict[str, str] = {
    "deploy": "部署",
    "monitor": "监控",
    "backup": "备份",
    "heartbeat": "探活",
    "service": "服务",
    "task": "任务",
    "review": "审核",
    "app": "应用",
    "collab": "协作",
    "magpie": "网关",
    "wb2api": "网关",
}


# --------------------------------------------------------------------------------------------
# Shared card layout primitives
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CardLayout:
    """Renderer-independent card content produced by a registered event-type style."""

    header_color: str = "blue"
    type_icon_key: str = "status-info"
    header_title: str = ""
    headline: str = ""
    source_label: str = ""
    label: str = ""
    # Each slot: (lucide_key, 2-char label, value)
    grid_items: tuple[tuple[str, str, str], ...] = ()
    detail_item: tuple[str, str, str] = ("", "", "")
    # Each button: (label <= 4 chars, pc_url, mobile_url, lucide_btn_key)
    buttons: tuple[tuple[str, str, str, str], ...] = ()


@dataclass(frozen=True)
class CardContext:
    """Rendering context shared by markdown and card payloads."""

    occurred_display: str
    time_label: str
    tz_offset_hours: int = 8
    public_base_url: str = ""
    run_view_secret: str = ""


@dataclass(frozen=True)
class TypeStyle:
    """Registry entry: one family label plus the function that lays out the card."""

    label: str
    render: Callable[[NormalizedEvent, CardContext], CardLayout]


def _meta_str(meta: dict[str, Any], key: str, default: str = "-") -> str:
    value = meta.get(key)
    if value is None or value == "":
        return default
    return _escape_md_inline(str(value))


def _meta_int(meta: dict[str, Any], key: str) -> int | None:
    value = meta.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _format_size_bytes(raw: Any) -> str:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
        return "-"
    size = float(raw)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return "-"


def _format_duration(raw: Any) -> str:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
        return "-"
    total = int(round(float(raw)))
    if total < 60:
        return f"{total}s"
    minutes, seconds = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _short_url(url: str | None) -> str:
    """Trim a URL down to host + path so it fits a card value cell."""
    if not url:
        return "-"
    parsed = urllib.parse.urlsplit(url)
    text = f"{parsed.netloc}{parsed.path}" if parsed.netloc else parsed.path
    text = text.rstrip("/") or parsed.netloc or "-"
    return text[:40] + "…" if len(text) > 40 else text


def _tls_remaining_text(meta: dict[str, Any]) -> str:
    days = _meta_int(meta, "tls_days_left")
    if days is None:
        return "-"
    if days < 0:
        return f"已过期 {-days} 天"
    return f"剩 {days} 天"


def _is_failure_event(event: NormalizedEvent) -> bool:
    """Classify a family event (e.g. backup.started) without relying on a raw type string."""
    tail = event.event_type.rsplit(".", 1)[-1]
    if tail in ("failed", "fail", "down", "error", "expired"):
        return True
    if tail in ("succeeded", "success", "up", "finished", "ok", "recovered"):
        return False
    return event.severity == "error"


def _display_name(event: NormalizedEvent) -> str:
    """Preferred human name for the header; never the raw dotted event type."""
    for key in ("monitor_name", "project_id", "display_name"):
        candidate = str(event.meta.get(key) or "").strip()
        if candidate:
            return candidate
    title = event.title.strip()
    if title.lower() == event.event_type:
        return ""
    return title


def _with_suffix(base: str, suffix: str) -> str:
    """Compose a card header title; card headers never use middot separators."""
    return f"{base} {suffix}" if suffix else base


def _notice_name(event: NormalizedEvent) -> str:
    """Human name for notice-style headers: prefer the real title, then the project."""
    title = event.title.strip()
    if title and title.lower() != event.event_type:
        return title
    return _meta_str(event.meta, "project_id", default="")


def _standard_buttons(event: NormalizedEvent) -> tuple[tuple[str, str, str, str], ...]:
    buttons: list[tuple[str, str, str, str]] = []
    if event.url:
        buttons.append(("打开站点", event.url, event.url, "btn-site"))
    if event.secondary_url:
        buttons.append(("关联入口", event.secondary_url, event.secondary_url, "btn-link"))
    return tuple(buttons)


# --------------------------------------------------------------------------------------------
# Per-type styles (each one is registered in TYPE_STYLES below)
# --------------------------------------------------------------------------------------------


def _style_deploy(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    is_release = event.event_type in ("deploy.released", "deploy.release_published", "deploy.release_failed")
    is_ok = event.event_type in ("deploy.succeeded", "deploy.released", "deploy.release_published")
    display_name = str(event.meta.get("display_name") or event.meta.get("repo") or event.title)
    branch = str(event.meta.get("branch") or event.meta.get("tag") or "-")
    branch_icon, branch_label = ("cat-tag", "版本") if is_release else ("cat-branch", "分支")
    attempt = event.meta.get("run_attempt")
    commit_sha = str(event.meta.get("commit_sha") or "-")
    commit_msg = _escape_md_inline(str(event.meta.get("commit_message") or ""))
    actor = str(event.meta.get("actor") or "-")
    conclusion = str(event.meta.get("conclusion") or "")
    duration_sec = event.meta.get("duration_seconds")
    duration_text = f"{int(duration_sec)}s" if isinstance(duration_sec, (int, float)) and duration_sec >= 0 else "-"
    ok_label = ("发版成功" if is_release else "部署成功") if is_ok else ("发版失败" if is_release else "部署失败")

    detail_item: tuple[str, str, str] = ("", "", "")
    if attempt and int(attempt) > 1:
        detail_item = ("cat-user", "触发", f"{actor}（第 {attempt} 次）")
    elif actor and actor != "-":
        detail_item = ("cat-user", "触发", actor)

    mobile_run_url = build_mobile_run_url(
        ctx.public_base_url,
        ctx.run_view_secret,
        str(event.meta.get("repo") or ""),
        event.meta.get("run_id"),
        attempt or 1,
    )

    buttons: list[tuple[str, str, str, str]] = []
    if is_ok:
        if event.url:
            buttons.append(("打开站点", event.url, event.url, "btn-site"))
        if event.secondary_url and event.meta.get("run_id"):
            buttons.append(("运行记录", event.secondary_url, mobile_run_url or event.secondary_url, "btn-log"))
    else:
        if event.url:
            buttons.append(("运行记录", event.url, mobile_run_url or event.url, "btn-log"))
        if event.secondary_url:
            buttons.append(("打开站点", event.secondary_url, event.secondary_url, "btn-site"))

    return CardLayout(
        header_color="green" if is_ok else "red",
        type_icon_key="status-ok" if is_ok else "status-err",
        label=ok_label,
        header_title=f"{display_name} {ok_label}",
        headline=commit_msg
        or (
            f"{display_name} {branch} 发版完成"
            if is_release and is_ok
            else (f"{display_name} 生产部署已完成" if is_ok else f"{display_name} {ok_label}（{conclusion}）")
        ),
        source_label="GitHub Actions",
        grid_items=(
            (branch_icon, branch_label, branch),
            ("cat-env", "环境", event.environment),
            ("cat-commit", "提交", commit_sha),
            ("cat-clock", "耗时", duration_text if is_ok else (conclusion or duration_text)),
        ),
        detail_item=detail_item,
        buttons=tuple(buttons),
    )


def _style_collab(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    """PR / Issue 协作事件：谁在哪个仓库动了哪一条。"""
    kind = event.event_type.rsplit(".", 1)[-1]
    label = {
        "pr_merged": "PR 已合并",
        "pr_opened": "新 PR",
        "pr_closed": "PR 已关闭",
        "issue_opened": "新 Issue",
        "issue_closed": "Issue 已关闭",
    }.get(kind, "协作事件")
    display_name = str(event.meta.get("display_name") or event.meta.get("repo") or event.title)
    number = event.meta.get("number")
    author = str(event.meta.get("author") or "-")
    title = _escape_md_inline(str(event.meta.get("title") or ""))
    return CardLayout(
        header_color="blue",
        type_icon_key="status-info",
        label=label,
        header_title=f"{display_name} {label}" + (f" #{number}" if number else ""),
        headline=title or event.title,
        source_label="GitHub",
        grid_items=(
            ("cat-info", "类型", "Pull Request" if kind.startswith("pr_") else "Issue"),
            ("cat-user", "作者", author),
            ("cat-source", "仓库", str(event.meta.get("repo") or "-")),
            ("cat-env", "环境", event.environment),
        ),
        detail_item=("", "", ""),
        buttons=tuple(
            [
                ("查看", event.url, event.url, "btn-site"),
            ]
            if event.url
            else []
        ),
    )


def _style_monitor(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    is_backup = "backup" in (event.monitor_id or "")
    monitor_name = str(event.meta.get("monitor_name") or event.title)
    short_name = monitor_name.replace("Windows -> LumiNAS 备份", "Windows 备份")
    source_label = "LumiNAS 备份" if is_backup else "定时监控"
    status_cat = "cat-backup" if is_backup else "cat-layers"
    detail_item: tuple[str, str, str] = ("", "", "")

    if event.event_type == "monitor.overdue":
        header_color = "orange"
        type_icon_key = "status-warn"
        label = "逾期"
        header_title = f"{short_name} 逾期"
        elapsed_h = event.meta.get("elapsed_hours")
        threshold_h = event.meta.get("threshold_hours")
        last_ok = event.meta.get("last_success_at")
        last_ok_short = (
            format_display_time(parse_iso_datetime(str(last_ok)), ctx.tz_offset_hours)[5:16]
            if last_ok
            else "无记录"
        )
        grid_items = [
            ("cat-env", "环境", event.environment),
            (status_cat, "状态", "超过宽限"),
            ("cat-clock", "上次", last_ok_short),
            ("cat-clock", "已过", f"{elapsed_h}h / {threshold_h}h" if elapsed_h is not None else "首装逾期"),
        ]
        hint = str(event.meta.get("runbook_hint") or "").strip()
        if hint:
            detail_item = ("cat-wrench", "排查", hint)
    elif event.event_type == "monitor.failed":
        header_color = "red"
        type_icon_key = "status-err"
        label = "失败"
        header_title = f"{short_name} 失败"
        grid_items = [
            ("cat-env", "环境", event.environment),
            (status_cat, "状态", "执行出错"),
            ("", "", ""),
            ("", "", ""),
        ]
        hint = str(event.meta.get("runbook_hint") or "").strip()
        if hint:
            detail_item = ("cat-wrench", "排查", hint)
    else:
        header_color = "green"
        type_icon_key = "status-recover"
        label = "恢复"
        header_title = f"{short_name} 恢复"
        prev_state = str(event.meta.get("previous_state") or "异常")
        downtime_h = event.meta.get("incident_duration_hours")
        grid_items = [
            ("cat-env", "环境", event.environment),
            (status_cat, "状态", "已恢复"),
            ("cat-layers", "原状", prev_state),
            ("cat-clock", "持续", f"{downtime_h}h" if downtime_h is not None else "-"),
        ]
        if is_backup:
            detail_item = ("cat-info", "说明", "仅确认最新快照已保存，不含恢复演练校验")

    return CardLayout(
        header_color=header_color,
        type_icon_key=type_icon_key,
        label=label,
        header_title=header_title,
        headline=_escape_md_inline(event.summary),
        source_label=source_label,
        grid_items=tuple(grid_items),
        detail_item=detail_item,
        buttons=_standard_buttons(event),
    )


def _style_backup(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    is_ok = not _is_failure_event(event)
    status_text = "成功" if is_ok else "失败"
    label = f"备份{status_text}"
    target = _meta_str(event.meta, "target")
    snapshot = _meta_str(event.meta, "snapshot_id")
    detail_item: tuple[str, str, str] = ("", "", "")
    hint = str(event.meta.get("runbook_hint") or event.meta.get("reason") or "").strip()
    if not is_ok and hint:
        detail_item = ("cat-wrench", "排查", _escape_md_inline(hint))
    return CardLayout(
        header_color="green" if is_ok else "red",
        type_icon_key="status-ok" if is_ok else "status-err",
        label=label,
        header_title=_with_suffix(label, "" if target == "-" else target),
        headline=_escape_md_inline(event.summary),
        source_label="备份任务",
        grid_items=(
            ("cat-info", "状态", status_text),
            ("cat-backup", "快照", snapshot),
            ("cat-layers", "大小", _format_size_bytes(event.meta.get("size_bytes"))),
            ("cat-source", "目标", target),
        ),
        detail_item=detail_item,
        buttons=_standard_buttons(event),
    )


def _style_heartbeat(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    is_ok = not _is_failure_event(event)
    label = "探活正常" if is_ok else "探活失败"
    probe_url = str(event.meta.get("probe_url") or event.url or "")
    host = _short_url(probe_url or None)
    latency_ms = _meta_int(event.meta, "latency_ms")
    latency_text = f"{latency_ms}ms" if latency_ms is not None else "-"
    return CardLayout(
        header_color="green" if is_ok else "red",
        type_icon_key="status-ok" if is_ok else "status-err",
        label=label,
        header_title=_with_suffix(label, "" if host == "-" else host),
        headline=_escape_md_inline(event.summary),
        source_label="定时探活",
        grid_items=(
            ("cat-info", "状态", "正常" if is_ok else "失败"),
            ("cat-source", "探址", host),
            ("cat-clock", "耗时", latency_text),
            ("cat-env", "环境", event.environment),
        ),
        detail_item=("cat-source", "地址", probe_url) if probe_url else ("", "", ""),
        buttons=_standard_buttons(event),
    )


def _style_service(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    project = _meta_str(event.meta, "project_id")
    service_url = str(event.meta.get("url") or event.url or "")
    status_code = event.meta.get("status_code")
    status_code_text = (
        str(int(status_code))
        if isinstance(status_code, (int, float)) and not isinstance(status_code, bool)
        else "-"
    )
    tls_text = _tls_remaining_text(event.meta)
    tail = event.event_type.rsplit(".", 1)[-1]

    if tail == "cert_expiring" or "expiring" in tail:
        header_color, type_icon_key, label = "orange", "status-warn", "证书将到期"
        grid_items = [
            ("cat-clock", "剩余", tls_text),
            ("cat-layers", "项目", project),
            ("cat-env", "环境", event.environment),
            ("cat-info", "状态", "将到期"),
        ]
    elif _is_failure_event(event):
        header_color, type_icon_key, label = "red", "status-err", "服务不可达"
        grid_items = [
            ("cat-info", "状态", "不可达"),
            ("cat-layers", "项目", project),
            ("cat-env", "状态码", status_code_text),
            ("cat-clock", "证书", tls_text),
        ]
    else:
        header_color, type_icon_key, label = "green", "status-recover", "服务恢复"
        grid_items = [
            ("cat-info", "状态", "已恢复"),
            ("cat-layers", "项目", project),
            ("cat-env", "状态码", status_code_text),
            ("cat-clock", "证书", tls_text),
        ]

    return CardLayout(
        header_color=header_color,
        type_icon_key=type_icon_key,
        label=label,
        header_title=_with_suffix(label, "" if project == "-" else project),
        headline=_escape_md_inline(event.summary),
        source_label="服务探活",
        grid_items=tuple(grid_items),
        detail_item=("cat-source", "地址", service_url) if service_url else ("", "", ""),
        buttons=_standard_buttons(event),
    )


def _style_task(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    is_ok = not _is_failure_event(event)
    label = "任务完成" if is_ok else "任务失败"
    project = _meta_str(event.meta, "project_id")
    task_id = _meta_str(event.meta, "task_id")
    return CardLayout(
        header_color="green" if is_ok else "red",
        type_icon_key="status-ok" if is_ok else "status-err",
        label=label,
        header_title=_with_suffix(label, "" if task_id == "-" else task_id),
        headline=_escape_md_inline(event.summary),
        source_label="任务",
        grid_items=(
            ("cat-info", "状态", "完成" if is_ok else "失败"),
            ("cat-layers", "项目", project),
            ("cat-commit", "任务", task_id),
            ("cat-clock", "耗时", _format_duration(event.meta.get("duration_seconds"))),
        ),
        detail_item=("", "", ""),
        buttons=_standard_buttons(event),
    )


def _style_review(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    project = _meta_str(event.meta, "project_id")
    item_id = _meta_str(event.meta, "item_id")
    count = _meta_int(event.meta, "count")
    count_text = f"{count} 条" if count is not None else "-"
    return CardLayout(
        header_color="orange",
        type_icon_key="status-warn",
        label="待审",
        header_title=_with_suffix("待审", "" if project == "-" else project),
        headline=_escape_md_inline(event.summary),
        source_label="审核",
        grid_items=(
            ("cat-info", "状态", "待审"),
            ("cat-layers", "项目", project),
            ("cat-commit", "条目", item_id),
            ("cat-clock", "数量", count_text),
        ),
        detail_item=("", "", ""),
        buttons=_standard_buttons(event),
    )


def _style_app(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    project = _meta_str(event.meta, "project_id")
    kind = _meta_str(event.meta, "kind")
    # Routine notices are blue; an error/warning notice must still read as one at a glance.
    header_color, type_icon_key = SEVERITY_STYLES.get(event.severity, ("blue", "status-info"))
    if event.severity not in ("error", "warning"):
        header_color, type_icon_key = "blue", "status-info"
    return CardLayout(
        header_color=header_color,
        type_icon_key=type_icon_key,
        label="应用通知",
        header_title=_with_suffix("应用通知", _notice_name(event)),
        headline=_escape_md_inline(event.summary),
        source_label="应用",
        grid_items=(
            ("cat-info", "类别", kind),
            ("cat-layers", "项目", project),
            ("cat-env", "环境", event.environment),
            ("cat-source", "来源", event.source_id),
        ),
        detail_item=("", "", ""),
        buttons=_standard_buttons(event),
    )


def _style_magpie(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    """网关用量聚合：只报失败率结论，细节落在摘要与「主要来源」里。"""
    is_recovery = event.event_type.endswith("recovered") or event.severity == "recovery"
    errors = _meta_int(event.meta, "errors") or 0
    canceled = _meta_int(event.meta, "canceled") or 0
    effective = _meta_int(event.meta, "effective_calls") or 0
    rate = event.meta.get("error_rate")
    rate_text = f"{float(rate) * 100:.1f}%" if isinstance(rate, (int, float)) and not isinstance(rate, bool) else "-"
    threshold = event.meta.get("threshold")
    threshold_text = (
        f"{float(threshold) * 100:.1f}%"
        if isinstance(threshold, (int, float)) and not isinstance(threshold, bool)
        else "-"
    )
    label = "网关恢复" if is_recovery else "网关降级"
    return CardLayout(
        header_color="green" if is_recovery else "orange",
        type_icon_key="status-recover" if is_recovery else "status-warn",
        label=label,
        header_title=_with_suffix(label, "magpie"),
        headline=_escape_md_inline(event.summary),
        source_label="网关",
        grid_items=(
            ("cat-info", "失败", f"{errors} 次 / {rate_text}"),
            ("cat-layers", "窗口调用", f"{effective} 次"),
            ("cat-clock", "窗口", _meta_str(event.meta, "window")),
            ("cat-branch", "主要来源", _meta_str(event.meta, "top_sources")),
        ),
        detail_item=("cat-source", "取消与阈值", f"取消 {canceled} 次已排除 · 阈值 {threshold_text}"),
        buttons=_standard_buttons(event),
    )


def _style_wb2api(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    """wb2api 主动告警：积分/到期/自动化/还原失败四类共用一套版式。"""
    kind = event.event_type.rsplit(".", 1)[-1]
    style = {
        "credits_low": ("orange", "status-warn", "积分偏低", "cat-info", "低余额"),
        "credits_ok": ("green", "status-recover", "积分恢复", "cat-info", "低余额"),
        "expiry_soon": ("orange", "status-warn", "积分将过期", "cat-clock", "到期"),
        "automation_ok": ("green", "status-recover", "自动化恢复", "cat-info", "轮次"),
        "automation_partial": ("orange", "status-warn", "自动化未完成", "cat-info", "轮次"),
        "revert_failed": ("red", "status-error", "调度还原失败", "cat-clock", "还原"),
    }.get(kind, ("blue", "status-info", "网关状态", "cat-info", "信息"))
    color, icon, label, item_icon, item_label = style
    if kind == "credits_low":
        detail_value = f"低于 {_meta_int(event.meta, 'threshold')} 分 · 总 {_meta_int(event.meta, 'total_credits')}"
    elif kind == "expiry_soon":
        detail_value = f"{_meta_int(event.meta, 'total')} 分 · 最近 {_meta_str(event.meta, 'nearest')}"
    elif kind == "revert_failed":
        detail_value = _meta_str(event.meta, "error")[:80]
    elif kind == "automation_partial":
        detail_value = f"{_meta_str(event.meta, 'job')} · {_meta_str(event.meta, 'bad_steps')}"
    else:
        detail_value = f"{_meta_str(event.meta, 'job') or '-'}"
    return CardLayout(
        header_color=color,
        type_icon_key=icon,
        label=label,
        header_title=_with_suffix(label, "wb2api"),
        headline=_escape_md_inline(event.summary),
        source_label="wb2api",
        grid_items=(
            ("cat-info", "账号", _meta_str(event.meta, "accounts")[:60] or "-"),
            ("cat-clock", "窗口", _meta_str(event.meta, "window_days") or "-"),
            ("cat-env", "环境", event.environment),
            ("cat-source", "来源", event.source_id),
        ),
        detail_item=(item_icon, item_label, detail_value or "-"),
        buttons=_standard_buttons(event),
    )


def _style_dsm(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    """NAS（DSM）原生告警：正文是 DSM 自己写的一句话，不套探活那套状态码字段。"""
    project = _meta_str(event.meta, "project_id")
    origin = _meta_str(event.meta, "source")
    return CardLayout(
        header_color="orange",
        type_icon_key="status-warn",
        label="NAS 告警",
        header_title=_with_suffix("NAS 告警", "" if project == "-" else project),
        headline=_escape_md_inline(event.summary),
        source_label="NAS",
        grid_items=(
            ("cat-info", "状态", "告警"),
            ("cat-layers", "项目", project),
            ("cat-source", "来源", origin),
            ("cat-clock", "时间", ctx.time_label),
        ),
        detail_item=("", "", ""),
        buttons=_standard_buttons(event),
    )


def _style_balance(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    """中转站额度提醒：站点、剩余额度、类型，按钮直达充值页。"""
    site = _meta_str(event.meta, "site")
    balance = _meta_str(event.meta, "balance")
    kind = _meta_str(event.meta, "kind")
    buttons = (
        (("去充值", event.url, event.url, "btn-site"),) if event.url else ()
    )
    return CardLayout(
        header_color="orange",
        type_icon_key="status-warn",
        label="余额提醒",
        header_title=_with_suffix("余额提醒", "" if site == "-" else site),
        headline=_escape_md_inline(event.summary),
        source_label="额度",
        grid_items=(
            ("cat-info", "余额", balance),
            ("cat-layers", "类型", kind),
            ("cat-source", "站点", site),
            ("cat-clock", "时间", ctx.time_label),
        ),
        detail_item=("", "", ""),
        buttons=buttons,
    )


def _style_severity(event: NormalizedEvent, ctx: CardContext) -> CardLayout:
    """Fallback for unregistered event types: readable severity layout, never the raw type string."""
    header_color, type_icon_key = SEVERITY_STYLES.get(event.severity, ("blue", "status-info"))
    family = event.event_type.split(".", 1)[0]
    family_label = EVENT_FAMILY_LABELS.get(family, family if "." in event.event_type else "通用")
    return CardLayout(
        header_color=header_color,
        type_icon_key=type_icon_key,
        label=SEVERITY_LABELS.get(event.severity, "通知"),
        header_title=_escape_md_inline(event.title),
        headline=_escape_md_inline(event.summary),
        source_label=event.source_id,
        grid_items=(
            ("cat-env", "环境", event.environment),
            ("cat-info", "级别", SEVERITY_LABELS.get(event.severity, "通知")),
            ("cat-source", "来源", event.source_id),
            ("cat-layers", "类别", family_label),
        ),
        detail_item=("cat-source", "地址", _short_url(event.url)) if event.url else ("", "", ""),
        buttons=_standard_buttons(event),
    )


TYPE_STYLES: dict[str, TypeStyle] = {
    "deploy.succeeded": TypeStyle("部署", _style_deploy),
    "deploy.failed": TypeStyle("部署", _style_deploy),
    "deploy.released": TypeStyle("部署", _style_deploy),
    "deploy.release_failed": TypeStyle("部署", _style_deploy),
    "deploy.release_published": TypeStyle("部署", _style_deploy),
    "collab": TypeStyle("协作", _style_collab),
    "collab.pr_opened": TypeStyle("协作", _style_collab),
    "collab.pr_merged": TypeStyle("协作", _style_collab),
    "collab.pr_closed": TypeStyle("协作", _style_collab),
    "collab.issue_opened": TypeStyle("协作", _style_collab),
    "collab.issue_closed": TypeStyle("协作", _style_collab),
    "monitor.overdue": TypeStyle("监控", _style_monitor),
    "monitor.failed": TypeStyle("监控", _style_monitor),
    "monitor.recovered": TypeStyle("监控", _style_monitor),
    "backup": TypeStyle("备份", _style_backup),
    "backup.succeeded": TypeStyle("备份", _style_backup),
    "backup.failed": TypeStyle("备份", _style_backup),
    "heartbeat": TypeStyle("探活", _style_heartbeat),
    "heartbeat.ok": TypeStyle("探活", _style_heartbeat),
    "heartbeat.failed": TypeStyle("探活", _style_heartbeat),
    "service": TypeStyle("服务", _style_service),
    "service.down": TypeStyle("服务", _style_service),
    "service.up": TypeStyle("服务", _style_service),
    "service.cert_expiring": TypeStyle("服务", _style_service),
    "service.dsm_alert": TypeStyle("NAS", _style_dsm),
    "service.balance_low": TypeStyle("余额", _style_balance),
    "task": TypeStyle("任务", _style_task),
    "task.finished": TypeStyle("任务", _style_task),
    "task.failed": TypeStyle("任务", _style_task),
    "review": TypeStyle("审核", _style_review),
    "review.pending": TypeStyle("审核", _style_review),
    "app": TypeStyle("应用", _style_app),
    "app.notice": TypeStyle("应用", _style_app),
    "magpie": TypeStyle("网关", _style_magpie),
    "magpie.degraded": TypeStyle("网关", _style_magpie),
    "magpie.recovered": TypeStyle("网关", _style_magpie),
    "wb2api": TypeStyle("网关", _style_wb2api),
    "wb2api.credits_low": TypeStyle("网关", _style_wb2api),
    "wb2api.credits_ok": TypeStyle("网关", _style_wb2api),
    "wb2api.expiry_soon": TypeStyle("网关", _style_wb2api),
    "wb2api.automation_partial": TypeStyle("网关", _style_wb2api),
    "wb2api.automation_ok": TypeStyle("网关", _style_wb2api),
    "wb2api.revert_failed": TypeStyle("网关", _style_wb2api),
}


def resolve_type_style(event_type: str) -> tuple[str, TypeStyle] | None:
    """Match an event_type against the registry by the longest registered prefix."""
    best_key = ""
    for key in TYPE_STYLES:
        if event_type == key or event_type.startswith(key + "."):
            if len(key) > len(best_key):
                best_key = key
    if not best_key:
        return None
    return best_key, TYPE_STYLES[best_key]


def build_card_context(
    event: NormalizedEvent,
    *,
    tz_offset_hours: int = 8,
    public_base_url: str = "",
    run_view_secret: str = "",
) -> CardContext:
    occurred_display = format_display_time(parse_iso_datetime(event.occurred_at), tz_offset_hours)
    return CardContext(
        occurred_display=occurred_display,
        time_label=occurred_display[5:16] if len(occurred_display) >= 16 else occurred_display,
        tz_offset_hours=tz_offset_hours,
        public_base_url=public_base_url,
        run_view_secret=run_view_secret,
    )


def render_card_layout(event: NormalizedEvent, *, ctx: CardContext) -> tuple[str | None, CardLayout]:
    """Return (matched registry key or None, layout) for an event."""
    resolved = resolve_type_style(event.event_type)
    if resolved is None:
        return None, _style_severity(event, ctx)
    key, style = resolved
    return key, style.render(event, ctx)


def _markdown_lines_from_layout(layout: CardLayout, event: NormalizedEvent, ctx: CardContext) -> list[str]:
    """Render the same registered layout into DingTalk markdown lines (webhook/fallback channel)."""
    heading = _escape_md_inline(layout.header_title) or _escape_md_inline(event.title)
    lines = [f"### {heading}"]
    for _icon_key, key, value in layout.grid_items:
        if key and value:
            lines.append(f"- {key}：{value}")
    detail_icon, detail_key, detail_value = layout.detail_item
    if detail_key and detail_value:
        lines.append(f"- {detail_key}：{detail_value}")
    lines.append(f"- 摘要：{_escape_md_inline(event.summary)}")
    lines.append(f"- 时间：{ctx.occurred_display}")
    link_line = _format_links_line(event)
    if link_line:
        lines.append(link_line)
    return lines


def _lucide_pair(icon_key: str, *, base_url: str = DEFAULT_ICON_BASE_URL) -> tuple[str, str]:
    """Return (light_url, dark_url) for a status or category Lucide PNG icon."""
    if not icon_key:
        return ("", "")
    root = base_url.rstrip("/")
    return (
        f"{root}/{icon_key}-light.png?v={ICON_ASSET_VERSION}",
        f"{root}/{icon_key}-dark.png?v={ICON_ASSET_VERSION}",
    )


def _lucide_btn(icon_key: str, *, primary: bool, base_url: str = DEFAULT_ICON_BASE_URL) -> tuple[str, str]:
    """Return (light_url, dark_url) for a primary (DingTalk blue) or secondary (slate) button Lucide icon."""
    if not icon_key:
        return ("", "")
    root = base_url.rstrip("/")
    if primary:
        return (
            f"{root}/{icon_key}-blue-light.png?v={ICON_ASSET_VERSION}",
            f"{root}/{icon_key}-blue-dark.png?v={ICON_ASSET_VERSION}",
        )
    return (
        f"{root}/{icon_key}-light.png?v={ICON_ASSET_VERSION}",
        f"{root}/{icon_key}-dark.png?v={ICON_ASSET_VERSION}",
    )


# Card-face data caps. These only bound the payload itself; the face clips
# visually far sooner (see the column budgets below).
HEADLINE_LIMIT = 240
GRID_VALUE_LIMIT = 80
DETAIL_VALUE_LIMIT = 160

# What the v5 template actually shows before the client ellipsizes: the headline
# is a two-line text, every info value a single-line one. Measured in display
# columns (CJK/full-width/emoji = 2, Latin = 1) at the card's fixed width.
HEADLINE_VISIBLE_COLUMNS = 56
GRID_VALUE_VISIBLE_COLUMNS = 21
DETAIL_VALUE_VISIBLE_COLUMNS = 21


def display_columns(text: str) -> int:
    """Approximate rendered width in columns for a single-line measurement."""
    columns = 0
    for char in text:
        if unicodedata.combining(char):
            continue
        columns += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return columns


def _card_has_more(
    headline: str,
    grid_items: list[tuple[str, str, str]],
    detail_value: str,
) -> bool:
    """True when the face clips a field, so the expand toggle must be offered."""
    if display_columns(headline) > HEADLINE_VISIBLE_COLUMNS:
        return True
    for _icon, _key, value in grid_items[:4]:
        if display_columns(value) > GRID_VALUE_VISIBLE_COLUMNS:
            return True
    return display_columns(detail_value) > DETAIL_VALUE_VISIBLE_COLUMNS


def render_card_params(
    event: NormalizedEvent,
    *,
    summary_title: str,
    tz_offset_hours: int = 8,
    icon_base_url: str = DEFAULT_ICON_BASE_URL,
    public_base_url: str = "",
    run_view_secret: str = "",
) -> dict[str, Any]:
    """Build structured cardParamMap for DingTalk Card Platform v5 template (createAndDeliver).

    Layout conventions:
    - Custom Lucide PNG icons (light + dark variants) rendered natively inside BaseText & SingleButton
      so vertical baseline alignment is handled directly by DingTalk's client renderer.
    - Message-type status icon sits before the top header title (inside a themed header banner).
    - No middot ('·') text separators: single-column info rows (one item per row) + split left/right footer.
    - 2-character field labels for tight label columns.
    - Button labels <= 4 CJK characters so DingTalk never clips them.
    """
    ctx = build_card_context(
        event,
        tz_offset_hours=tz_offset_hours,
        public_base_url=public_base_url,
        run_view_secret=run_view_secret,
    )
    time_label = ctx.time_label
    _, layout = render_card_layout(event, ctx=ctx)

    header_color = layout.header_color or "blue"
    type_icon_key = layout.type_icon_key or "status-info"
    header_title = _escape_md_inline(layout.header_title) or _escape_md_inline(event.title)
    headline = _escape_md_inline(layout.headline) or _escape_md_inline(event.summary)
    source_label = layout.source_label or event.source_id
    # Each slot: (lucide_key, 2-char label, value)
    grid_items: list[tuple[str, str, str]] = list(layout.grid_items)
    detail_item: tuple[str, str, str] = layout.detail_item
    # Each button: (label <= 4 chars, pc_url, mobile_url, lucide_btn_key)
    buttons: list[tuple[str, str, str, str]] = list(layout.buttons)

    while len(grid_items) < 4:
        grid_items.append(("", "", ""))

    type_l, type_d = _lucide_pair(type_icon_key, base_url=icon_base_url)
    i1_l, i1_d = _lucide_pair(grid_items[0][0], base_url=icon_base_url)
    i2_l, i2_d = _lucide_pair(grid_items[1][0], base_url=icon_base_url)
    i3_l, i3_d = _lucide_pair(grid_items[2][0], base_url=icon_base_url)
    i4_l, i4_d = _lucide_pair(grid_items[3][0], base_url=icon_base_url)
    i5_l, i5_d = _lucide_pair(detail_item[0], base_url=icon_base_url)

    btn1_text, btn1_url, btn1_mobile_url, btn1_key = buttons[0] if len(buttons) >= 1 else ("", "", "", "")
    btn2_text, btn2_url, btn2_mobile_url, btn2_key = buttons[1] if len(buttons) >= 2 else ("", "", "", "")
    btn1_l, btn1_d = _lucide_btn(btn1_key, primary=False, base_url=icon_base_url)
    btn2_l, btn2_d = _lucide_btn(btn2_key, primary=False, base_url=icon_base_url)

    header_bg_color, header_text_color = HEADER_COLOR_TOKENS.get(
        header_color, HEADER_COLOR_TOKENS["blue"]
    )

    has_more = _card_has_more(headline, grid_items, detail_item[2])

    card_param_map: dict[str, str] = {
        "header_title": header_title[:80],
        "header_color": header_color,
        "header_bg_color": header_bg_color,
        "header_text_color": header_text_color,
        "type_icon_light": type_l,
        "type_icon_dark": type_d,
        "headline": headline[:HEADLINE_LIMIT],
        "i1_l": i1_l,
        "i1_d": i1_d,
        "k1": grid_items[0][1],
        "v1": grid_items[0][2][:GRID_VALUE_LIMIT],
        "i2_l": i2_l,
        "i2_d": i2_d,
        "k2": grid_items[1][1],
        "v2": grid_items[1][2][:GRID_VALUE_LIMIT],
        "i3_l": i3_l,
        "i3_d": i3_d,
        "k3": grid_items[2][1],
        "v3": grid_items[2][2][:GRID_VALUE_LIMIT],
        "i4_l": i4_l,
        "i4_d": i4_d,
        "k4": grid_items[3][1],
        "v4": grid_items[3][2][:GRID_VALUE_LIMIT],
        "i5_l": i5_l,
        "i5_d": i5_d,
        "k5": detail_item[1],
        "v5": detail_item[2][:DETAIL_VALUE_LIMIT],
        "source_label": source_label[:40],
        "time_label": time_label,
        "btn1_text": btn1_text[:4],
        "btn1_url": btn1_url,
        "btn1_mobile_url": btn1_mobile_url,
        "btn1_i_l": btn1_l,
        "btn1_i_d": btn1_d,
        "btn2_text": btn2_text[:4],
        "btn2_url": btn2_url,
        "btn2_mobile_url": btn2_mobile_url,
        "btn2_i_l": btn2_l,
        "btn2_i_d": btn2_d,
        "detail_expanded": "false",
        "detail_body": "",
        "expand_btn_text": "展开全文" if has_more else "",
    }
    return {
        "summary": summary_title[:120],
        "cardParamMap": card_param_map,
    }


def classify_dingtalk_response(http_status: int, raw_body: bytes) -> SendOutcome:
    """Interpret DingTalk HTTP status + business JSON body (errcode)."""
    text_body = raw_body.decode("utf-8", errors="replace").strip()
    parsed: dict[str, Any] | None = None
    if text_body:
        try:
            candidate = json.loads(text_body)
            if isinstance(candidate, dict):
                parsed = candidate
        except json.JSONDecodeError:
            parsed = None

    errcode = parsed.get("errcode") if parsed is not None else None
    errmsg = str(parsed.get("errmsg")) if parsed is not None and "errmsg" in parsed else text_body[:240]

    if http_status == 200:
        if errcode == 0:
            return SendOutcome(ok=True, http_status=200, errcode=0, errmsg=errmsg or "ok")
        if isinstance(errcode, int):
            retryable = errcode in RETRYABLE_DINGTALK_ERRCODES
            rate_limited = errcode in RATE_LIMIT_DINGTALK_ERRCODES
            return SendOutcome(
                ok=False,
                retryable=retryable,
                rate_limited=rate_limited,
                http_status=200,
                errcode=errcode,
                errmsg=errmsg or f"dingtalk errcode {errcode}",
            )
        return SendOutcome(
            ok=False,
            retryable=True,
            http_status=200,
            errmsg=f"unexpected non-JSON 200 response: {text_body[:160]}",
        )

    if http_status == 429:
        return SendOutcome(
            ok=False,
            retryable=True,
            rate_limited=True,
            http_status=429,
            errcode=errcode if isinstance(errcode, int) else None,
            errmsg=errmsg or "HTTP 429 Too Many Requests",
        )

    if 500 <= http_status < 600:
        return SendOutcome(
            ok=False,
            retryable=True,
            http_status=http_status,
            errcode=errcode if isinstance(errcode, int) else None,
            errmsg=errmsg or f"HTTP {http_status}",
        )

    return SendOutcome(
        ok=False,
        retryable=False,
        http_status=http_status,
        errcode=errcode if isinstance(errcode, int) else None,
        errmsg=errmsg or f"HTTP {http_status}",
    )


class SlidingWindowRateLimiter:
    """Thread-safe sliding window limiter to stay below DingTalk's 20 msg/min cap."""

    def __init__(self, max_per_minute: int, clock: Clock) -> None:
        self._max = max(1, max_per_minute)
        self._clock = clock
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def try_acquire(self) -> float:
        """Return 0.0 if allowed (and record send), else seconds until next slot opens."""
        with self._lock:
            now = self._clock.monotonic()
            cutoff = now - 60.0
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) < self._max:
                self._timestamps.append(now)
                return 0.0
            wait_for = max(1.0, (self._timestamps[0] + 60.0) - now)
            return wait_for


class DingTalkSender(Protocol):
    def send(self, payload: dict[str, Any], *, delivery_id: int, event_id: int) -> SendOutcome:
        ...


class WebhookDingTalkSender:
    """Real DingTalk custom webhook sender with HMAC-SHA256 signing and error classification."""

    def __init__(self, config: DingTalkConfig, clock: Clock) -> None:
        if not config.webhook_url:
            raise ValueError("WebhookDingTalkSender requires config.webhook_url")
        self._config = config
        self._clock = clock

    def send(self, payload: dict[str, Any], *, delivery_id: int, event_id: int) -> SendOutcome:
        timestamp_ms = int(self._clock.now().timestamp() * 1000)
        url = sign_dingtalk_url(self._config.webhook_url or "", self._config.secret, timestamp_ms)
        webhook_payload = {k: v for k, v in payload.items() if k != "card"}
        body_bytes = json.dumps(webhook_payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url=url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "xLumi-Notify/0.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._config.timeout_seconds) as resp:
                status = int(resp.status)
                resp_bytes = resp.read()
                return classify_dingtalk_response(status, resp_bytes)
        except urllib.error.HTTPError as exc:
            resp_bytes = exc.read() if exc.fp is not None else b""
            return classify_dingtalk_response(int(exc.code), resp_bytes)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return SendOutcome(
                ok=False,
                retryable=True,
                errmsg=f"network error: {exc}",
            )


class MockDingTalkSender:
    """Local no-secret DingTalk sink that writes JSONL and logs readable messages."""

    def __init__(
        self,
        config: DingTalkConfig,
        clock: Clock,
        *,
        fault_injector: Callable[[dict[str, Any], int], SendOutcome | None] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._fault_injector = fault_injector
        self._lock = threading.Lock()
        self.sent_records: list[dict[str, Any]] = []

    def send(self, payload: dict[str, Any], *, delivery_id: int, event_id: int) -> SendOutcome:
        if self._fault_injector is not None:
            injected = self._fault_injector(payload, delivery_id)
            if injected is not None:
                return injected

        record = {
            "sent_at": format_iso_datetime(self._clock.now()),
            "delivery_id": delivery_id,
            "event_id": event_id,
            "payload": payload,
        }
        with self._lock:
            self.sent_records.append(record)
            log_path = Path(self._config.mock_log_path)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

        title = payload.get("markdown", {}).get("title", "")
        logger.info("[MOCK DINGTALK] delivery=%s event=%s title=%s", delivery_id, event_id, title)
        return SendOutcome(ok=True, http_status=200, errcode=0, errmsg="mock-ok")


def classify_dingtalk_openapi_response(
    http_status: int,
    raw_body: bytes,
    *,
    target_user_ids: tuple[str, ...],
) -> SendOutcome:
    """Interpret DingTalk OpenAPI v1.0 response (/v1.0/robot/oToMessages/batchSend)."""
    text_body = raw_body.decode("utf-8", errors="replace").strip()
    parsed: dict[str, Any] | None = None
    if text_body:
        try:
            candidate = json.loads(text_body)
            if isinstance(candidate, dict):
                parsed = candidate
        except json.JSONDecodeError:
            parsed = None

    if http_status == 200 and parsed is not None:
        code = parsed.get("code")
        if code is not None and str(code) != "0":
            msg = str(parsed.get("message") or code)
            retryable = str(code).lower() in ("systemerror", "serviceunavailable", "ratelimitexceeded")
            return SendOutcome(
                ok=False,
                retryable=retryable,
                rate_limited="rate" in str(code).lower(),
                http_status=200,
                errmsg=f"{code}: {msg}",
            )

        target_set = set(target_user_ids)
        flow_controlled = set(str(x) for x in (parsed.get("flowControlledStaffIdList") or []))
        invalid_ids = set(str(x) for x in (parsed.get("invalidStaffIdList") or []))

        if target_set and target_set.issubset(flow_controlled):
            return SendOutcome(
                ok=False,
                retryable=True,
                rate_limited=True,
                http_status=200,
                errmsg=f"flowControlledStaffIdList: {sorted(flow_controlled)}",
            )
        if target_set and target_set.issubset(invalid_ids):
            return SendOutcome(
                ok=False,
                retryable=False,
                http_status=200,
                errmsg=f"invalidStaffIdList: {sorted(invalid_ids)}",
            )
        if invalid_ids:
            logger.warning("DingTalk oTo batchSend partial invalidStaffIdList=%s", sorted(invalid_ids))

        query_key = str(parsed.get("processQueryKey") or "ok")
        return SendOutcome(ok=True, http_status=200, errcode=0, errmsg=query_key)

    code_str = str(parsed.get("code") or "") if parsed else ""
    msg_str = str(parsed.get("message") or text_body[:240]) if parsed else text_body[:240]
    detail = f"{code_str}: {msg_str}".strip(": ") if code_str else msg_str

    if http_status == 429 or "ratelimit" in code_str.lower() or "throttl" in code_str.lower():
        return SendOutcome(
            ok=False,
            retryable=True,
            rate_limited=True,
            http_status=http_status,
            errmsg=detail or f"HTTP {http_status}",
        )
    if 500 <= http_status < 600:
        return SendOutcome(
            ok=False,
            retryable=True,
            http_status=http_status,
            errmsg=detail or f"HTTP {http_status}",
        )
    return SendOutcome(
        ok=False,
        retryable=False,
        http_status=http_status,
        errmsg=detail or f"HTTP {http_status}",
    )


def classify_dingtalk_card_response(http_status: int, raw_body: bytes) -> SendOutcome:
    """Interpret DingTalk Card Platform createAndDeliver response."""
    text_body = raw_body.decode("utf-8", errors="replace").strip()
    parsed: dict[str, Any] | None = None
    if text_body:
        try:
            candidate = json.loads(text_body)
            if isinstance(candidate, dict):
                parsed = candidate
        except json.JSONDecodeError:
            parsed = None

    if http_status == 200 and parsed is not None:
        if parsed.get("success") is False:
            msg = str(parsed.get("message") or parsed.get("code") or text_body[:200])
            return SendOutcome(ok=False, retryable=False, http_status=200, errmsg=msg)
        result = parsed.get("result") if isinstance(parsed.get("result"), dict) else parsed
        deliver_results = result.get("deliverResults") if isinstance(result, dict) else None
        if isinstance(deliver_results, list) and deliver_results:
            failures = [r for r in deliver_results if isinstance(r, dict) and r.get("success") is False]
            if len(failures) == len(deliver_results):
                err_msg = "; ".join(str(f.get("errorMsg") or "deliver failed") for f in failures)
                retryable = any(w in err_msg.lower() for w in ("rate", "limit", "timeout", "busy", "system"))
                return SendOutcome(
                    ok=False,
                    retryable=retryable,
                    rate_limited=("rate" in err_msg.lower() or "limit" in err_msg.lower()),
                    http_status=200,
                    errmsg=err_msg[:240],
                )
        out_track = str(result.get("outTrackId") or "ok") if isinstance(result, dict) else "ok"
        return SendOutcome(ok=True, http_status=200, errcode=0, errmsg=out_track)

    return classify_dingtalk_openapi_response(http_status, raw_body, target_user_ids=())


class DingTalkTokenManager:
    """Thread-safe DingTalk Enterprise Internal App accessToken cache (/v1.0/oauth2/accessToken)."""

    def __init__(self, config: DingTalkConfig, clock: Clock) -> None:
        self._config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._cached_token: str | None = None
        self._expires_mono: float = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self._config.app_key and self._config.app_secret)

    def invalidate(self) -> None:
        with self._lock:
            self._cached_token = None
            self._expires_mono = 0.0

    def get_access_token(self, *, force_refresh: bool = False) -> tuple[str | None, SendOutcome | None]:
        if not self._config.app_key or not self._config.app_secret:
            return None, SendOutcome(
                ok=False,
                retryable=False,
                errmsg="DINGTALK_APP_KEY and DINGTALK_APP_SECRET are not configured",
            )
        with self._lock:
            now_mono = self._clock.monotonic()
            if not force_refresh and self._cached_token and now_mono < (self._expires_mono - 60.0):
                return self._cached_token, None

            url = f"{self._config.api_base.rstrip('/')}/v1.0/oauth2/accessToken"
            req_body = json.dumps(
                {
                    "appKey": self._config.app_key,
                    "appSecret": self._config.app_secret,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            req = urllib.request.Request(
                url=url,
                data=req_body,
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": "xLumi-Notify/0.1",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self._config.timeout_seconds) as resp:
                    raw = resp.read()
                    parsed = json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                raw = exc.read() if exc.fp is not None else b""
                status = int(exc.code)
                retryable = status == 429 or (500 <= status < 600)
                return None, SendOutcome(
                    ok=False,
                    retryable=retryable,
                    rate_limited=(status == 429),
                    http_status=status,
                    errmsg=f"accessToken HTTP {status}: {raw.decode('utf-8', errors='replace')[:200]}",
                )
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                return None, SendOutcome(
                    ok=False,
                    retryable=True,
                    errmsg=f"accessToken error: {exc}",
                )

            token = parsed.get("accessToken")
            expire_in = int(parsed.get("expireIn") or 7200)
            if not isinstance(token, str) or not token:
                return None, SendOutcome(
                    ok=False,
                    retryable=False,
                    http_status=200,
                    errmsg=f"accessToken missing in response: {str(parsed)[:200]}",
                )

            self._cached_token = token
            self._expires_mono = self._clock.monotonic() + max(120, expire_in)
            return token, None


class AppOToDingTalkSender:
    """DingTalk Enterprise Internal App 1-on-1 robot sender (no group required).

    Uses:
    - POST {api_base}/v1.0/oauth2/accessToken
    - POST {api_base}/v1.0/robot/oToMessages/batchSend (msgKey=sampleMarkdown)
    """

    def __init__(
        self,
        config: DingTalkConfig,
        clock: Clock,
        *,
        token_manager: DingTalkTokenManager | None = None,
    ) -> None:
        if not config.app_key or not config.app_secret:
            raise ValueError("AppOToDingTalkSender requires config.app_key and config.app_secret")
        if not config.oto_user_ids:
            raise ValueError("AppOToDingTalkSender requires config.oto_user_ids")
        self._config = config
        self._clock = clock
        self.token_manager = token_manager or DingTalkTokenManager(config, clock)

    def _invalidate_token(self) -> None:
        self.token_manager.invalidate()

    def _get_access_token(self, *, force_refresh: bool = False) -> tuple[str | None, SendOutcome | None]:
        return self.token_manager.get_access_token(force_refresh=force_refresh)

    def _post_oto(self, token: str, payload: dict[str, Any]) -> tuple[int | None, bytes, SendOutcome | None]:
        md = payload.get("markdown") if isinstance(payload.get("markdown"), dict) else {}
        title = str(md.get("title") or "xLumi Notify")[:120]
        text = str(md.get("text") or title)

        url = f"{self._config.api_base.rstrip('/')}/v1.0/robot/oToMessages/batchSend"
        body = {
            "robotCode": self._config.robot_code or self._config.app_key,
            "userIds": list(self._config.oto_user_ids),
            "msgKey": "sampleMarkdown",
            "msgParam": json.dumps({"title": title, "text": text}, ensure_ascii=False),
        }
        req = urllib.request.Request(
            url=url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "x-acs-dingtalk-access-token": token,
                "User-Agent": "xLumi-Notify/0.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._config.timeout_seconds) as resp:
                return int(resp.status), resp.read(), None
        except urllib.error.HTTPError as exc:
            raw = exc.read() if exc.fp is not None else b""
            return int(exc.code), raw, None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return None, b"", SendOutcome(ok=False, retryable=True, errmsg=f"network error: {exc}")

    def _post_card_oto(
        self,
        token: str,
        payload: dict[str, Any],
        *,
        user_id: str,
        out_track_id: str,
    ) -> tuple[int | None, bytes, SendOutcome | None]:
        card_block = payload.get("card") if isinstance(payload.get("card"), dict) else {}
        md = payload.get("markdown") if isinstance(payload.get("markdown"), dict) else {}
        summary = str(card_block.get("summary") or md.get("title") or "xLumi Notify")[:120]
        raw_params = card_block.get("cardParamMap") if isinstance(card_block.get("cardParamMap"), dict) else {
            "header_title": summary,
            "header_color": "blue",
            "header_bg_color": HEADER_COLOR_TOKENS["blue"][0],
            "header_text_color": HEADER_COLOR_TOKENS["blue"][1],
            "headline": str(md.get("text") or summary)[:240],
            "k1": "",
            "v1": "",
            "k2": "",
            "v2": "",
            "k3": "",
            "v3": "",
            "show_r2": "false",
            "show_r3": "false",
            "footer": "xLumi Notify",
            "show_btns": "false",
            "show_btn2": "false",
            "btn1_text": "",
            "btn1_url": "",
            "btn2_text": "",
            "btn2_url": "",
        }
        card_param_map = {str(k): str(v) for k, v in raw_params.items()}

        url = f"{self._config.api_base.rstrip('/')}/v1.0/card/instances/createAndDeliver"
        body = {
            "cardTemplateId": self._config.card_template_id,
            "outTrackId": out_track_id,
            "cardData": {
                "cardParamMap": card_param_map,
            },
            "openSpaceId": f"dtv1.card//IM_ROBOT.{user_id}",
            "imRobotOpenSpaceModel": {
                "supportForward": True,
                "lastMessageI18n": {
                    "ZH_CN": summary,
                },
            },
            "imRobotOpenDeliverModel": {
                "spaceType": "IM_ROBOT",
                "robotCode": self._config.robot_code or self._config.app_key,
            },
        }
        if self._config.card_callback_route_key:
            body["callbackType"] = "HTTP"
            body["callbackRouteKey"] = self._config.card_callback_route_key
        req = urllib.request.Request(
            url=url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "x-acs-dingtalk-access-token": token,
                "User-Agent": "xLumi-Notify/0.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._config.timeout_seconds) as resp:
                return int(resp.status), resp.read(), None
        except urllib.error.HTTPError as exc:
            raw = exc.read() if exc.fp is not None else b""
            return int(exc.code), raw, None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return None, b"", SendOutcome(ok=False, retryable=True, errmsg=f"network error: {exc}")

    def send(self, payload: dict[str, Any], *, delivery_id: int, event_id: int) -> SendOutcome:
        token, err = self._get_access_token(force_refresh=False)
        if err is not None or not token:
            return err or SendOutcome(ok=False, retryable=True, errmsg="missing access token")

        if self._config.card_template_id:
            last_outcome = SendOutcome(ok=True, http_status=200, errcode=0, errmsg="ok")
            for idx, user_id in enumerate(self._config.oto_user_ids):
                track_id = f"xlumi-notify-d{delivery_id}-e{event_id}-u{idx}"
                status, raw, net_err = self._post_card_oto(
                    token, payload, user_id=user_id, out_track_id=track_id
                )
                if net_err is not None:
                    return net_err
                if status == 401:
                    self._invalidate_token()
                    token, err = self._get_access_token(force_refresh=True)
                    if err is not None or not token:
                        return err or SendOutcome(
                            ok=False, retryable=False, http_status=401, errmsg="token refresh failed"
                        )
                    status, raw, net_err = self._post_card_oto(
                        token, payload, user_id=user_id, out_track_id=track_id
                    )
                    if net_err is not None:
                        return net_err
                assert status is not None
                outcome = classify_dingtalk_card_response(status, raw)
                if not outcome.ok:
                    return outcome
                last_outcome = outcome
            return last_outcome

        status, raw, net_err = self._post_oto(token, payload)
        if net_err is not None:
            return net_err

        # If token expired or invalidated on DingTalk side, refresh once and retry immediately.
        if status == 401:
            self._invalidate_token()
            token, err = self._get_access_token(force_refresh=True)
            if err is not None or not token:
                return err or SendOutcome(ok=False, retryable=False, http_status=401, errmsg="token refresh failed")
            status, raw, net_err = self._post_oto(token, payload)
            if net_err is not None:
                return net_err

        assert status is not None
        return classify_dingtalk_openapi_response(
            status,
            raw,
            target_user_ids=self._config.oto_user_ids,
        )


def create_sender(config: DingTalkConfig, clock: Clock) -> DingTalkSender:
    if config.mode == "webhook":
        return WebhookDingTalkSender(config, clock)
    if config.mode == "app_oto":
        return AppOToDingTalkSender(config, clock)
    return MockDingTalkSender(config, clock)
