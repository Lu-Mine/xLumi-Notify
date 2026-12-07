"""DingTalk interactive card HTTP callback verification and in-place expand rendering."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from typing import Any

from .clock import format_display_time, parse_iso_datetime


OUT_TRACK_ID_RE = re.compile(r"^xlumi-notify-d(\d+)-e(\d+)-u(\d+)$")


def compute_card_callback_signature(api_secret: str, timestamp: str) -> str:
    """Compute Base64(HMAC-SHA256(apiSecret, timestamp)) per DingTalk card callback spec."""
    digest = hmac.new(
        api_secret.encode("utf-8"),
        timestamp.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("utf-8")


def verify_card_callback_signature(
    api_secret: str | None,
    timestamp: str | None,
    signature: str | None,
) -> bool:
    """Constant-time verification of DingTalk x-ddpaas-signature header."""
    if not api_secret or not timestamp or not signature:
        return False
    expected = compute_card_callback_signature(api_secret, timestamp.strip())
    return hmac.compare_digest(expected, signature.strip())


def parse_out_track_id(out_track_id: str) -> tuple[int, int, int] | None:
    """Extract (delivery_id, event_id, user_idx) from deterministic outTrackId."""
    match = OUT_TRACK_ID_RE.match(out_track_id.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def build_expanded_detail_text(
    event_row: dict[str, Any] | None,
    *,
    tz_offset_hours: int = 8,
) -> str:
    """Build concise multi-line detail text for in-place card expansion."""
    if event_row is None:
        return "未找到该卡片对应的事件记录。"

    lines: list[str] = []
    summary = str(event_row.get("summary") or "").strip()
    if summary:
        lines.append(f"摘要：{summary}")

    event_type = str(event_row.get("event_type") or "")
    source_id = str(event_row.get("source_id") or "")
    environment = str(event_row.get("environment") or "")
    severity = str(event_row.get("severity") or "")
    lines.append(f"来源：{source_id} / {event_type}（{environment} · {severity}）")

    occurred_raw = str(event_row.get("occurred_at") or "")
    if occurred_raw:
        try:
            occurred_str = format_display_time(parse_iso_datetime(occurred_raw), tz_offset_hours)
        except ValueError:
            occurred_str = occurred_raw
        lines.append(f"时间：{occurred_str}")

    monitor_id = str(event_row.get("monitor_id") or "").strip()
    if monitor_id:
        lines.append(f"监控：{monitor_id}")

    meta_raw = event_row.get("meta_json")
    meta: dict[str, Any] = {}
    if isinstance(meta_raw, str) and meta_raw.strip():
        try:
            parsed = json.loads(meta_raw)
            if isinstance(parsed, dict):
                meta = parsed
        except json.JSONDecodeError:
            meta = {}
    elif isinstance(meta_raw, dict):
        meta = meta_raw

    for key, val in meta.items():
        if val is None or val == "":
            continue
        lines.append(f"{key}：{val}")

    event_key = str(event_row.get("event_key") or "").strip()
    if event_key:
        lines.append(f"事件键：{event_key}")

    text = "\n".join(lines)
    if len(text) > 1500:
        return text[:1499] + "…"
    return text


def build_card_callback_response(
    *,
    card_template_id: str,
    out_track_id: str,
    expanded: bool,
    detail_body: str,
    base_card_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build synchronous DingTalk card callback response preserving all card fields."""
    merged: dict[str, Any] = {}
    if isinstance(base_card_params, dict):
        merged.update(base_card_params)
    merged["detail_expanded"] = "true" if expanded else "false"
    merged["detail_body"] = detail_body if expanded else ""
    merged["expand_btn_text"] = "收起详情" if expanded else "展开详情"

    is_full_payload = isinstance(base_card_params, dict) and bool(base_card_params)
    update_opts = {
        "updateCardDataByKey": not is_full_payload,
        "updatePrivateDataByKey": True,
    }
    return {
        "cardTemplateId": card_template_id,
        "outTrackId": out_track_id,
        "cardUpdateOptions": dict(update_opts),
        "cardOptions": dict(update_opts),
        "cardData": {
            "cardParamMap": merged,
        },
    }
