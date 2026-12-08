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


def build_full_card_fields(
    event_row: dict[str, Any] | None,
    *,
    tz_offset_hours: int = 8,
) -> dict[str, str]:
    """CardParamMap overrides that show the card's own fields in full, in place.

    The face truncates headline (240), each grid value (80) and the detail value
    (160). On expand we push the untruncated values back into the *same* fields
    the face renders, so the card grows in place — no separate grey detail block.
    Rebuilding the registered layout keeps expansion and face in lockstep.
    """
    if event_row is None:
        return {}

    event = event_from_row(event_row)
    ctx = build_card_context(event, tz_offset_hours=tz_offset_hours)
    _matched_key, layout = render_card_layout(event, ctx=ctx)

    fields: dict[str, str] = {"headline": (layout.headline or event.summary or "").strip()}
    grid = list(layout.grid_items)
    while len(grid) < 4:
        grid.append(("", "", ""))
    for idx, (_icon, key, value) in enumerate(grid[:4], start=1):
        fields[f"k{idx}"] = key
        fields[f"v{idx}"] = value
    _icon, key, value = layout.detail_item
    fields["k5"] = key
    fields["v5"] = value
    return fields


def build_card_callback_response(
    *,
    card_template_id: str,
    out_track_id: str,
    expanded: bool,
    full_fields: dict[str, str] | None = None,
    base_card_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the DingTalk callback response, expanding fields in place on the card.

    On expand, overwrite headline/v1..v5 with the untruncated values so the
    original card grows in place; on collapse, the base (truncated) card params
    are kept. No separate grey detail block is used.
    """
    merged: dict[str, Any] = {}
    if isinstance(base_card_params, dict):
        merged.update(base_card_params)
    if expanded and full_fields:
        merged.update(full_fields)
    # Never open the template's separate grey detail region: expansion happens
    # in place via the headline/v fields above.
    merged["detail_expanded"] = "false"
    merged["detail_body"] = ""
    if expanded:
        merged["expand_btn_text"] = "收起全文"
    else:
        # Restore the face's own button state: cards with no truncated field
        # never show an expand button in the first place.
        base_text = ""
        if isinstance(base_card_params, dict):
            base_text = str(base_card_params.get("expand_btn_text") or "")
        merged["expand_btn_text"] = base_text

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
