"""DingTalk interactive card HTTP callback verification and in-place expand rendering."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from typing import Any

from .dingtalk import build_card_context, render_card_layout
from .models import NormalizedEvent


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


def event_from_row(event_row: dict[str, Any]) -> NormalizedEvent:
    """Rebuild a NormalizedEvent from an events-table row for layout rendering."""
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
    return NormalizedEvent(
        source_id=str(event_row.get("source_id") or ""),
        event_key=str(event_row.get("event_key") or ""),
        event_type=str(event_row.get("event_type") or ""),
        environment=str(event_row.get("environment") or ""),
        severity=str(event_row.get("severity") or ""),
        title=str(event_row.get("title") or ""),
        summary=str(event_row.get("summary") or ""),
        occurred_at=str(event_row.get("occurred_at") or ""),
        url=event_row.get("url"),
        secondary_url=event_row.get("secondary_url"),
        meta=meta,
        source_delivery_id=event_row.get("source_delivery_id"),
        monitor_id=event_row.get("monitor_id"),
    )


def build_expanded_detail_text(
    event_row: dict[str, Any] | None,
    *,
    tz_offset_hours: int = 8,
) -> str:
    """Show the card's own fields in full — never a raw meta key/value dump.

    The card face truncates headline (240), each grid value (80) and the detail
    value (160). Expansion must reveal exactly those values in full, with the
    same human labels the face uses. Rebuilding the registered layout is the
    single source of truth, so expansion and face can never drift apart.
    """
    if event_row is None:
        return "未找到该卡片对应的事件记录。"

    event = event_from_row(event_row)
    ctx = build_card_context(event, tz_offset_hours=tz_offset_hours)
    _matched_key, layout = render_card_layout(event, ctx=ctx)

    lines: list[str] = []
    headline = (layout.headline or "").strip()
    if headline:
        lines.append(f"详情：{headline}")
    for _icon, key, value in layout.grid_items:
        if key and value and value != "-":
            lines.append(f"{key}：{value}")
    _icon, key, value = layout.detail_item
    if key and value and value != "-":
        lines.append(f"{key}：{value}")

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
