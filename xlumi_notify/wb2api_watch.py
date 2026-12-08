"""wb2api 主动告警：低余额、快过期、自动化部分失败、到期调度还原失败。

采集器每 ``watch_seconds`` 跑一轮，用 SQLite ``internal_state`` 记住「已经报过什么」，
同一状态不重复报；恢复时只报一次恢复。判断口径直接复用 ``wb2api`` 的 credits 视图与
``wb2api_ops`` 的调度状态，不另建一套阈值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any

from .clock import Clock, format_iso_datetime
from .db import NotifyStore
from .models import NormalizedEvent, Wb2apiConfig
from .wb2api import Wb2apiError, Wb2apiPanelClient
from .wb2api_ops import Wb2apiOps

logger = logging.getLogger("xlumi_notify.wb2api_watch")

_STATE_NS = "wb2" + "api" + ".watch"
STATE_KEY = _STATE_NS + ".state"
MAX_NAMED_ACCOUNTS = 3
# 面板的到期批次只给日期（无时区），服务固定部署在 UTC+8
_LOCAL_TZ = timezone(timedelta(hours=8))


@dataclass
class WatchState:
    # uid → 本轮「低余额事件」首次报出的时间；只用来记住已经报过，不按时间重报。
    # 账号回到阈值以上就从这里删掉，下次再跌破才算新事件。
    low_alerted: dict[str, str] = field(default_factory=dict)
    # 窗口内的到期日期集合；集合变化 = 出现新批次，才值得再报一次。
    expiry_key: str = ""
    expiry_alerted_at: str = ""
    job_id: str = ""
    job_state: str = ""
    revert_stamp: str = ""

    @classmethod
    def load(cls, store: NotifyStore) -> "WatchState":
        raw = store.get_state(STATE_KEY)
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return cls()
        if not isinstance(data, dict):
            return cls()
        alerted = data.get("low_alerted")
        if not isinstance(alerted, dict):
            # 兼容旧状态：只有 low_uids 的那一版，视为「已经报过」
            stamp = str(data.get("expiry_alerted_at") or "")
            alerted = {str(uid): stamp for uid in data.get("low_uids") or []}
        return cls(
            low_alerted={str(k): str(v or "") for k, v in alerted.items()},
            expiry_key=str(data.get("expiry_key") or ""),
            expiry_alerted_at=str(data.get("expiry_alerted_at") or ""),
            job_id=str(data.get("job_id") or ""),
            job_state=str(data.get("job_state") or ""),
            revert_stamp=str(data.get("revert_stamp") or ""),
        )

    def save(self, store: NotifyStore, clock: Clock) -> None:
        store.set_state(
            STATE_KEY,
            json.dumps(
                {
                    "low_alerted": self.low_alerted,
                    "expiry_key": self.expiry_key,
                    "expiry_alerted_at": self.expiry_alerted_at,
                    "job_id": self.job_id,
                    "job_state": self.job_state,
                    "revert_stamp": self.revert_stamp,
                },
                ensure_ascii=False,
            ),
            clock.now(),
        )


def poll_wb2api_alerts(
    store: NotifyStore,
    config: Wb2apiConfig,
    client: Wb2apiPanelClient,
    clock: Clock,
    *,
    ops: Wb2apiOps | None = None,
) -> list[NormalizedEvent]:
    """Run one watch round and return the events whose verdict just changed."""
    if not config.enabled:
        return []
    state = WatchState.load(store)
    now = clock.now()
    now_iso = format_iso_datetime(now)
    events: list[NormalizedEvent] = []
    bucket = now.strftime("%Y%m%dT%H%M")

    try:
        view = client.credits()
    except Wb2apiError as exc:
        logger.warning("wb2api watch: credits unavailable: %s", exc)
        view = None

    if isinstance(view, dict) and view.get("total_credits") is not None:
        events.extend(_low_credit_events(view, config, state, now_iso, bucket))
        events.extend(_expiry_events(view, config, state, now_iso, bucket, now))

    if ops is not None:
        events.extend(_automation_events(store, ops, config, state, now_iso, bucket, now))
        events.extend(_revert_failure_events(store, ops, config, state, now_iso, bucket))

    state.save(store, clock)
    return events


def _low_credit_events(
    view: dict[str, Any],
    config: Wb2apiConfig,
    state: WatchState,
    now_iso: str,
    bucket: str,
) -> list[NormalizedEvent]:
    """低余额：只在「账号从健康跌破阈值」这个边沿报一次，绝不再按时间重报。

    每天只涨 100 分，24h 后再报一次毫无意义——主人看到时也无法立刻缓解。
    所以状态里记的是「哪些号已经报过」，账号回到阈值以上才把它从账本里划掉；
    只有在那之后再次跌破，才算新事件。
    """
    rows = [row for row in view.get("accounts") or [] if isinstance(row, dict)]
    low = sorted(
        (row for row in rows if int(row.get("credits") or 0) < config.low_credit_threshold),
        key=lambda row: int(row.get("credits") or 0),
    )
    low_uids = {str(row.get("uid") or "") for row in low}

    # 已经恢复的账号从账本划掉；这样它下次再跌破才会重新提醒
    recovered = [uid for uid in state.low_alerted if uid not in low_uids]
    for uid in recovered:
        state.low_alerted.pop(uid, None)

    fresh = [row for row in low if str(row.get("uid") or "") not in state.low_alerted]
    if fresh:
        for row in fresh:
            state.low_alerted[str(row.get("uid") or "")] = now_iso
        named = "、".join(f"{row.get('nickname')} {row.get('credits')}" for row in fresh[:MAX_NAMED_ACCOUNTS])
        more = f" 等 {len(fresh)} 个" if len(fresh) > MAX_NAMED_ACCOUNTS else ""
        steady = len(low) - len(fresh)
        summary = f"{len(fresh)} 个账号跌破 {config.low_credit_threshold} 分：{named}{more}"
        if steady:
            summary += f"（另有 {steady} 个仍在低位，之前已提醒过）"
        return [
            NormalizedEvent(
                source_id="wb2api",
                event_key=f"wb2api:credits_low:{bucket}",
                event_type="wb2api.credits_low",
                environment="prod",
                severity="warning",
                title="wb2api 账号积分偏低",
                summary=summary,
                occurred_at=now_iso,
                meta={
                    "project_id": "infra",
                    "count": len(fresh),
                    "threshold": config.low_credit_threshold,
                    "accounts": named + more,
                    "total_credits": view.get("total_credits"),
                },
            )
        ]

    if recovered and low_uids:
        # 有账号恢复了但还有别的在低位：只发一条「部分恢复」，不重复催
        return [
            NormalizedEvent(
                source_id="wb2api",
                event_key=f"wb2api:credits_partial_ok:{bucket}",
                event_type="wb2api.credits_ok",
                environment="prod",
                severity="recovery",
                title="wb2api 部分账号积分恢复",
                summary=f"{len(recovered)} 个账号已回到阈值以上；其余 {len(low)} 个仍在低位，不再重复提醒",
                occurred_at=now_iso,
                meta={"project_id": "infra", "recovered_count": len(recovered), "still_low": len(low)},
            )
        ]
    if recovered and not low:
        return [
            NormalizedEvent(
                source_id="wb2api",
                event_key=f"wb2api:credits_ok:{bucket}",
                event_type="wb2api.credits_ok",
                environment="prod",
                severity="recovery",
                title="wb2api 账号积分全部恢复",
                summary=f"已无账号低于 {config.low_credit_threshold} 分，总积分 {view.get('total_credits')}",
                occurred_at=now_iso,
                meta={"project_id": "infra", "threshold": config.low_credit_threshold},
            )
        ]
    return []


def _expiry_events(
    view: dict[str, Any],
    config: Wb2apiConfig,
    state: WatchState,
    now_iso: str,
    bucket: str,
    now: datetime,
) -> list[NormalizedEvent]:
    """积分到期：只在窗口内出现新到期批次时报一次，金额漂移与固定日期都不重报。"""
    rows = [row for row in view.get("accounts") or [] if isinstance(row, dict)]
    expiring = [row for row in rows if int(row.get("expiring_within_days") or 0) > 0]
    total = int(view.get("expiring_within_days") or 0)
    if not expiring or total < config.expiry_alert_credits:
        state.expiry_key = ""
        return []
    from .wb2api import _parse_local_day

    window_end = now + timedelta(days=config.expiry_warn_days)
    dates = set()
    for row in expiring:
        for bucket_entry in row.get("expiry_buckets") or []:
            if not isinstance(bucket_entry, dict):
                continue
            raw_date = str(bucket_entry.get("date") or "")
            parsed = _parse_local_day(raw_date)
            if parsed is not None and parsed.tzinfo is None:
                # 面板只给 2026-12-13 这种日期：按服务所在时区（UTC+8）理解
                parsed = parsed.replace(tzinfo=_LOCAL_TZ)
            # 只把窗口内的到期日算作「批次」：2027 年的远期批次漂移不该触发提醒
            if not raw_date or parsed is None:
                continue
            if parsed <= window_end:
                dates.add(raw_date)
    dates = sorted(dates)
    key = "|".join(dates) or f"total:{total}"
    if key == state.expiry_key:
        return []
    state.expiry_key = key
    state.expiry_alerted_at = now_iso
    nearest = dates[0] if dates else "-"
    detail = "、".join(
        f"{row.get('nickname')} {row.get('expiring_within_days')} 分" for row in expiring[:MAX_NAMED_ACCOUNTS]
    )
    more = f" 等 {len(expiring)} 个号" if len(expiring) > MAX_NAMED_ACCOUNTS else ""
    return [
        NormalizedEvent(
            source_id="wb2api",
            event_key=f"wb2api:expiry_soon:{bucket}",
            event_type="wb2api.expiry_soon",
            environment="prod",
            severity="warning",
            title="wb2api 积分临近过期",
            summary=f"{config.expiry_warn_days} 天内到期 {total} 分（最近 {nearest}）：{detail}{more}",
            occurred_at=now_iso,
            meta={
                "project_id": "infra",
                "total": total,
                "nearest": nearest,
                "window_days": config.expiry_warn_days,
                "accounts": detail + more,
            },
        )
    ]


def _automation_events(
    store: NotifyStore,
    ops: Wb2apiOps,
    config: Wb2apiConfig,
    state: WatchState,
    now_iso: str,
    bucket: str,
    now: datetime,
) -> list[NormalizedEvent]:
    job = ops.automation_status()
    job_state = str(job.get("state") or "")
    job_id = str(job.get("id") or "")
    if not job_id or job_state in ("never_run", "running"):
        return []
    previous_state = state.job_state
    if job_id == state.job_id and job_state == previous_state:
        return []
    state.job_id = job_id
    state.job_state = job_state
    steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
    bad = [step for step in steps if step.get("status") in ("error", "skipped")]
    if job_state == "done" or not bad:
        if previous_state in ("partial", "interrupted") and job_state == "done":
            return [
                NormalizedEvent(
                    source_id="wb2api",
                    event_key=f"wb2api:automation_ok:{bucket}",
                    event_type="wb2api.automation_ok",
                    environment="prod",
                    severity="recovery",
                    title="wb2api 自动化恢复正常",
                    summary=f"上一轮（{job_id}）有步骤失败，这一轮 {len(steps)} 步全部完成",
                    occurred_at=now_iso,
                    meta={"project_id": "infra", "job": job_id},
                )
            ]
        return []
    detail = "、".join(f"{step.get('label') or step.get('name')} {step.get('status')}" for step in bad[:3])
    return [
        NormalizedEvent(
            source_id="wb2api",
            event_key=f"wb2api:automation_partial:{bucket}",
            event_type="wb2api.automation_partial",
            environment="prod",
            severity="warning",
            title="wb2api 自动化没有全部完成",
            summary=f"{job_id}：{detail}",
            occurred_at=now_iso,
            meta={
                "project_id": "infra",
                "job": job_id,
                "state": job_state,
                "bad_steps": detail,
                "steps": len(steps),
            },
        )
    ]


def _revert_failure_events(
    store: NotifyStore,
    ops: Wb2apiOps,
    config: Wb2apiConfig,
    state: WatchState,
    now_iso: str,
    bucket: str,
) -> list[NormalizedEvent]:
    failure = ops.revert_failure()
    if not failure:
        state.revert_stamp = ""
        return []
    stamp = str(failure.get("at") or "")
    if stamp and stamp == state.revert_stamp:
        return []
    state.revert_stamp = stamp
    return [
        NormalizedEvent(
            source_id="wb2api",
            event_key=f"wb2api:revert_failed:{bucket}",
            event_type="wb2api.revert_failed",
            environment="prod",
            severity="error",
            title="wb2api 到期调度还原失败",
            summary=f"阈值调度到点还原失败：{str(failure.get('error') or '未知原因')[:120]}；下个 tick 继续重试",
            occurred_at=now_iso,
            meta={
                "project_id": "infra",
                "revert_at": failure.get("revert_at"),
                "error": str(failure.get("error") or "")[:200],
            },
        )
    ]
