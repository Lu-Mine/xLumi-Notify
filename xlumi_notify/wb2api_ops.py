"""wb2api 受控操作层：日常自动化跑批、按号暂停/恢复、快过期积分调度。

三件事都落在「面板写接口 + 本服务自己的调度表」这一层，不碰任何上游私有接口：

- **自动化**：签到 → 猫猫旅行 → 活跃上报 → 保活 → 成长任务（扫描 + 队列）→ 余额刷新。
  面板的五个批量入口共用一把防重入闸门（409），所以这里串行跑、遇 409 退避重试，
  整体放后台线程，工具调用立刻返回 job，状态随时可查。
- **按号暂停**：面板的 pause 只关「参与选号」，签到/保活/余额刷新照常。面板本身没有
  「暂停几天」的语义，所以到期时间记在本服务里，由 worker 的 tick 到点自动 resume。
- **快过期积分调度**：先算要烧的账号（到期窗口内还挂着积分的号），再把面板里能改的
  路由/阈值键往「优先烧这些号」的方向调，并记下原值，到期窗口结束自动还原。
  改的键有白名单，且只做读-改-写，绝不回显面板 secret。

所有写动作都走 ``confirm``：未确认时只返回预检（要改什么、影响什么、什么时候还原）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import threading
import time
from typing import Any, Callable

from .clock import Clock, format_iso_datetime
from .db import NotifyStore
from .models import AppConfig, Wb2apiConfig
from .wb2api import (
    Wb2apiError,
    Wb2apiPanelClient,
    _as_float,
    _as_int,
    _format_credits,
    _parse_local_day,
    _short_date,
    read_dotted,
)

logger = logging.getLogger("xlumi_notify.wb2api_ops")

_KEY_NS = "wb2" + "api" + ".ops"
STATE_KEY = _KEY_NS + ".state"
JOB_SNAPSHOT_KEY = _KEY_NS + ".job"
MAX_REMEMBERED_STEPS = 12

# 到期调度只允许动这几个 pool 键（其余一律拒绝，防手滑改坏网关）。
ALLOWED_CONFIG_PATTERNS: set[str] = {
    "prefer_expiring",
    "reserve_credits_by_realm.*",
    "account_daily_credit_limit_by_realm.*",
    "account_priority.*",
    "account_daily_credit_limit_overrides.*",
}

AUTOMATION_STEPS: tuple[tuple[str, str], ...] = (
    ("checkin", "全量签到"),
    ("travel", "猫猫旅行巡检"),
    ("activity", "活跃上报"),
    ("keepalive", "Token 保活"),
    ("growth", "成长任务（扫描 + 队列）"),
    ("balance", "余额刷新"),
)
GATE_BOUND_STEPS = frozenset({"checkin", "travel", "activity", "keepalive", "growth"})


class Wb2apiOpsError(RuntimeError):
    """操作前置条件不满足（未配置、账号歧义、面板拒绝）。"""

    def __init__(self, message: str, *, candidates: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.candidates = candidates or []


@dataclass(frozen=True)
class _Account:
    uid: str
    nickname: str
    realm: str
    credits: int
    expiring: int
    earliest_expiry: str


class Wb2apiOps:
    """把面板写接口 + 本地调度表包成机器人可调的操作面。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: NotifyStore,
        clock: Clock,
        client: Wb2apiPanelClient | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._config = config
        self._wb = config.wb2api if isinstance(config.wb2api, Wb2apiConfig) else Wb2apiConfig()
        self._store = store
        self._clock = clock
        self._tz = timezone(timedelta(hours=config.display_tz_offset_hours))
        self._client = client or Wb2apiPanelClient(
            self._wb,
            tz_offset_hours=config.display_tz_offset_hours,
        )
        self._sleep = sleep_fn or time.sleep
        self._lock = threading.Lock()
        self._job: dict[str, Any] | None = None
        self._job_thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self._client.enabled

    # ------------------------------------------------------------------ 状态

    def _now(self) -> datetime:
        return self._clock.now().astimezone(self._tz)

    def _load_state(self) -> dict[str, Any]:
        raw = self._store.get_state(STATE_KEY)
        if not raw:
            return {"pauses": [], "overlay": None}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {"pauses": [], "overlay": None}
        if not isinstance(data, dict):
            return {"pauses": [], "overlay": None}
        data.setdefault("pauses", [])
        data.setdefault("overlay", None)
        return data

    def _save_state(self, state: dict[str, Any]) -> None:
        self._store.set_state(STATE_KEY, json.dumps(state, ensure_ascii=False), self._clock.now())

    # ---------------------------------------------------------------- 账号解析

    def _accounts(self) -> list[_Account]:
        overview = self._client.raw_overview()
        out: list[_Account] = []
        for item in overview.get("accounts") or []:
            if not isinstance(item, dict):
                continue
            expiring = 0
            for bucket in item.get("credits_expiry_buckets") or []:
                if isinstance(bucket, dict):
                    expiring += _as_int(bucket.get("remain"))
            out.append(
                _Account(
                    uid=str(item.get("uid") or ""),
                    nickname=str(item.get("nickname") or "") or str(item.get("uid") or "")[:8],
                    realm=str(item.get("realm") or ""),
                    credits=_as_int(item.get("credits")),
                    expiring=expiring,
                    earliest_expiry=str(item.get("credits_earliest_expiry") or ""),
                )
            )
        return out

    def _resolve_account(self, selector: str) -> _Account:
        needle = (selector or "").strip().lower()
        if not needle:
            raise Wb2apiOpsError("需要指定账号（昵称片段或 uid 前缀）")
        accounts = self._accounts()
        exact = [a for a in accounts if a.nickname.lower() == needle or a.uid.lower() == needle]
        if len(exact) == 1:
            return exact[0]
        matches = [
            a
            for a in accounts
            if needle in a.nickname.lower() or a.uid.lower().startswith(needle)
        ]
        if not matches:
            raise Wb2apiOpsError(f"没有匹配「{selector}」的账号")
        if len(matches) > 1:
            raise Wb2apiOpsError(
                f"「{selector}」匹配到 {len(matches)} 个账号，请给更精确的昵称或 uid 前缀",
                candidates=[
                    {"nickname": a.nickname, "uid": a.uid, "realm": a.realm, "credits": a.credits}
                    for a in matches[:5]
                ],
            )
        return matches[0]

    # ------------------------------------------------------------ 暂停与恢复

    def pause_account(
        self,
        *,
        account: str,
        days: int = 3,
        confirm: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        self._require_enabled()
        days = max(0, min(90, int(days)))
        target = self._resolve_account(account)
        now = self._now()
        until = now + timedelta(days=days) if days else None
        plan = {
            "action": "pause_account",
            "account": {"nickname": target.nickname, "uid": target.uid, "realm": target.realm, "credits": target.credits},
            "days": days,
            "resume_at": until.isoformat(timespec="seconds") if until else None,
            "effect": (
                f"暂停 {target.nickname} 参与选号"
                + (f"，{days} 天后（{until.strftime('%m-%d %H:%M')}）自动恢复" if until else "，直到手动恢复")
                + "；签到 / 保活 / 余额刷新照常，不计故障"
            ),
        }
        if not confirm:
            return {"confirmation_required": True, **plan, "markdown": self._pause_markdown(plan, applied=False)}

        self._client.pause_account(target.uid)
        state = self._load_state()
        pauses = [p for p in state["pauses"] if isinstance(p, dict) and p.get("uid") != target.uid]
        pauses.append(
            {
                "uid": target.uid,
                "nickname": target.nickname,
                "realm": target.realm,
                "days": days,
                "until": until.isoformat(timespec="seconds") if until else None,
                "reason": (reason or "单聊指令")[:120],
                "created_at": format_iso_datetime(self._clock.now()),
            }
        )
        state["pauses"] = pauses
        self._save_state(state)
        logger.info("wb2api pause uid=%s days=%s until=%s", target.uid, days, until)
        return {
            "ok": True,
            "paused": target.nickname,
            "uid": target.uid,
            "days": days,
            "resume_at": plan["resume_at"],
            "note": plan["effect"],
            "markdown": self._pause_markdown(plan, applied=True),
        }

    @staticmethod
    def _pause_markdown(plan: dict[str, Any], *, applied: bool) -> str:
        account = plan.get("account") or {}
        verb = "已暂停" if applied else "预检：暂停"
        resume_at = str(plan.get("resume_at") or "")[5:16].replace("T", " ")
        tail = f"{resume_at} 自动恢复" if resume_at else "直到手动恢复"
        lines = [
            f"**{verb} {account.get('nickname')}**（{account.get('realm') or '-'} · {account.get('credits')} 分）",
            f"uID {str(account.get('uid') or '')[:8]}… · {tail}",
            "签到 / 保活 / 余额刷新照常，不计故障",
        ]
        return "\n".join(lines)

    def resume_account(self, *, account: str, confirm: bool = False) -> dict[str, Any]:
        self._require_enabled()
        target = self._resolve_account(account)
        if not confirm:
            return {
                "confirmation_required": True,
                "action": "resume_account",
                "account": {"nickname": target.nickname, "uid": target.uid},
                "effect": f"恢复 {target.nickname} 参与选号（对未暂停的账号是空操作）",
                "markdown": f"**预检：恢复 {target.nickname} 参与选号**\n对未暂停的账号是空操作",
            }
        self._client.resume_account(target.uid)
        state = self._load_state()
        state["pauses"] = [p for p in state["pauses"] if isinstance(p, dict) and p.get("uid") != target.uid]
        self._save_state(state)
        logger.info("wb2api resume uid=%s", target.uid)
        return {
            "ok": True,
            "resumed": target.nickname,
            "uid": target.uid,
            "markdown": f"**{target.nickname} 已恢复参与选号**",
        }

    def list_scheduled(self) -> dict[str, Any]:
        """本服务当前挂着哪些调度：暂停、到期调度、自动化是否在跑。"""
        state = self._load_state()
        now = self._now()
        pauses = []
        for item in state.get("pauses") or []:
            if not isinstance(item, dict):
                continue
            until = _parse_local_day(item.get("until"))
            if until is not None:
                until = until.astimezone(self._tz)
            pauses.append(
                {
                    "nickname": item.get("nickname"),
                    "uid": item.get("uid"),
                    "until": until.isoformat(timespec="seconds") if until else None,
                    "remaining_hours": round((until - now).total_seconds() / 3600, 1) if until else None,
                    "days": item.get("days"),
                    "reason": item.get("reason"),
                }
            )
        overlay = state.get("overlay") or {}
        revert_at = _parse_local_day(overlay.get("revert_at")) if isinstance(overlay, dict) else None
        job = self.automation_status()
        return {
            "as_of": now.isoformat(timespec="seconds"),
            "pauses": pauses,
            "overlay": (
                {
                    "applied_at": overlay.get("applied_at"),
                    "revert_at": revert_at.isoformat(timespec="seconds") if revert_at else None,
                    "updates": overlay.get("updates") or {},
                    "note": overlay.get("note"),
                }
                if overlay
                else None
            ),
            "automation": {
                "state": job.get("state"),
                "finished_at": job.get("finished_at"),
                "steps": [{k: s.get(k) for k in ("name", "status", "detail")} for s in job.get("steps") or []],
            },
            "summary": self._scheduled_summary(pauses, overlay, job),
            "markdown": self._scheduled_markdown(pauses, overlay, job),
        }

    @staticmethod
    def _scheduled_summary(
        pauses: list[dict[str, Any]],
        overlay: dict[str, Any],
        job: dict[str, Any],
    ) -> str:
        bits = []
        bits.append(f"暂停 {len(pauses)} 个号" if pauses else "没有暂停中的账号")
        if overlay:
            bits.append(f"到期调度生效中，{overlay.get('revert_at') or '待定'} 自动还原")
        else:
            bits.append("没有进行中的阈值调度")
        bits.append(f"自动化 {job.get('state') or '未跑过'}")
        return "；".join(bits) + "。"

    @staticmethod
    def _scheduled_markdown(
        pauses: list[dict[str, Any]],
        overlay: dict[str, Any],
        job: dict[str, Any],
    ) -> str:
        lines: list[str] = []
        if pauses:
            lines.append(f"**暂停中 {len(pauses)} 个号**")
            lines.append("")
            lines.append("| 账号 | 剩余 | 恢复时间 |")
            lines.append("| --- | --- | --- |")
            for item in pauses[:6]:
                remaining = item.get("remaining_hours")
                left = f"{remaining}h" if remaining is not None else "手动"
                until = (item.get("until") or "")[5:16].replace("T", " ")
                lines.append(f"| {item.get('nickname')} | {left} | {until or '-'} |")
        else:
            lines.append("**当前没有暂停中的账号**")

        if overlay:
            lines.append("")
            lines.append(f"**到期调度生效中**（{str(overlay.get('revert_at') or '')[:16].replace('T', ' ')} 自动还原）")
            for key, value in list((overlay.get("updates") or {}).items())[:6]:
                lines.append(f"- {key} = {value if value is not None else '（删除）'}")

        lines.append("")
        state = job.get("state")
        if not job.get("steps"):
            lines.append("自动化：本次服务启动后没跑过")
        else:
            lines.append(f"自动化：{state}（{job.get('finished_at') or job.get('started_at') or ''}）")
            for step in job.get("steps") or []:
                detail = f" · {step['detail']}" if step.get("detail") else ""
                lines.append(f"- {step.get('name')}：{step.get('status')}{detail}")
        return "\n".join(lines).strip()

    # -------------------------------------------------------------- 自动化跑批

    def automation(self, *, confirm: bool = False, steps: list[str] | None = None) -> dict[str, Any]:
        self._require_enabled()
        requested = [s for s in (steps or [name for name, _ in AUTOMATION_STEPS]) if s]
        unknown = [s for s in requested if s not in dict(AUTOMATION_STEPS)]
        if unknown:
            return {
                "error": "invalid_steps",
                "message": f"未知步骤：{', '.join(unknown)}",
                "available": [name for name, _ in AUTOMATION_STEPS],
            }
        labels = dict(AUTOMATION_STEPS)
        plan = [
            {"name": name, "label": labels[name], "gate": name in GATE_BOUND_STEPS}
            for name in requested
        ]
        if not confirm:
            return {
                "confirmation_required": True,
                "action": "automation",
                "steps": plan,
                "effect": (
                    "在面板上依次触发：签到 → 旅行 → 活跃 → 保活 → 成长任务 → 余额刷新。"
                    "批量入口共用一把闸门，串行执行，遇「已有全量任务在跑」自动等下一轮。"
                    "全程只读回状态，失败步骤会单独标出，不影响其余步骤。"
                ),
                "markdown": "**预检：跑一轮日常自动化**\n"
                + " → ".join(step["label"] for step in plan)
                + "\n不改配置与账号权重，闸门被占的步骤会跳过而不是硬闯",
            }
        running = self._job_is_running()
        if running:
            return {
                "ok": False,
                "error": "automation_already_running",
                "message": "上一轮的自动化还在跑，用 automation_status 看进度",
                "job": self.automation_status(),
                "markdown": "**上一轮自动化还在跑**\n用 automation_status 看进度，不要重复触发",
            }
        job = {
            "id": f"auto-{self._now().strftime('%Y%m%d-%H%M%S')}",
            "state": "running",
            "started_at": self._now().isoformat(timespec="seconds"),
            "finished_at": None,
            "steps": [
                {"name": name, "label": labels[name], "status": "pending", "detail": "", "at": None}
                for name in requested
            ],
        }
        with self._lock:
            self._job = job
        self._persist_job(job)
        thread = threading.Thread(target=self._run_automation, args=(job,), name="xlumi-wb2api-automation", daemon=True)
        self._job_thread = thread
        thread.start()
        logger.info("wb2api automation started job=%s steps=%s", job["id"], requested)
        return {
            "ok": True,
            "started": True,
            "job": job["id"],
            "steps": [s["label"] for s in plan],
            "markdown": f"**自动化已启动**（{job['id']}）\n" + " → ".join(s["label"] for s in plan)
            + "\n进度用 automation_status 查，不改配置与账号权重",
        }

    def automation_status(self) -> dict[str, Any]:
        """跑批进度。线程在内存里推进，worker tick 把快照落到 SQLite（重启后给上次的残影）。"""
        with self._lock:
            job = self._job
        if job is None:
            raw = self._store.get_state(JOB_SNAPSHOT_KEY)
            if raw:
                try:
                    job = json.loads(raw)
                except json.JSONDecodeError:
                    job = None
        if isinstance(job, dict):
            job = dict(job)
            job["markdown"] = self._job_markdown(job)
            return job
        return {"state": "never_run", "steps": [], "markdown": "自动化：本次服务启动后没跑过"}

    @staticmethod
    def _job_markdown(job: dict[str, Any]) -> str:
        state = job.get("state") or "unknown"
        head = f"**自动化 {state}**（{job.get('started_at') or ''} 起"
        head += f"，{job.get('finished_at')} 结束" if job.get("finished_at") else "，进行中"
        head += "）"
        lines = [head]
        for step in job.get("steps") or []:
            detail = f" · {step['detail']}" if step.get("detail") else ""
            lines.append(f"- {step.get('label') or step.get('name')}：{step.get('status')}{detail}")
        queue = job.get("queue")
        if isinstance(queue, dict) and queue.get("total") is not None:
            lines.append(f"任务队列：{queue.get('done', 0)}/{queue.get('total', 0)} 完成，运行中 {bool(queue.get('running'))}")
        return "\n".join(lines).strip()

    def _job_is_running(self) -> bool:
        with self._lock:
            job = self._job
        if not isinstance(job, dict) or job.get("state") != "running":
            return False
        thread = self._job_thread
        return thread is not None and thread.is_alive()

    def _run_automation(self, job: dict[str, Any]) -> None:
        try:
            for step in job["steps"]:
                step["status"] = "running"
                step["at"] = self._now().isoformat(timespec="seconds")
                self._persist_job(job)
                try:
                    detail = self._run_step(step["name"])
                    step["status"] = "ok"
                    step["detail"] = detail
                except Wb2apiError as exc:
                    # 闸门一直没空出来不是故障：跳过这一步、继续后面的，别把整轮拖死。
                    if exc.busy:
                        step["status"] = "skipped"
                        step["detail"] = f"面板闸门被占 {int(self._wb.automation_gate_wait_seconds)}s，本轮跳过"
                    else:
                        step["status"] = "error"
                        step["detail"] = str(exc)[:160]
                        logger.warning("wb2api automation step %s failed: %s", step["name"], exc)
                except Exception as exc:  # noqa: BLE001 - 单步异常不该杀整轮
                    step["status"] = "error"
                    step["detail"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                    logger.exception("wb2api automation step %s crashed", step["name"])
                self._persist_job(job)
                self._sleep(max(0.0, self._wb.automation_step_gap_seconds))
            job["state"] = "done" if all(s["status"] == "ok" for s in job["steps"]) else "partial"
        except Exception:  # noqa: BLE001
            logger.exception("wb2api automation crashed")
            job["state"] = "error"
        finally:
            job["finished_at"] = self._now().isoformat(timespec="seconds")
            self._persist_job(job)

    def _run_step(self, name: str) -> str:
        if name == "balance":
            body = self._with_gate_retry("balance", self._client.balance_all)
            return f"{len(body.get('accounts') or [])} 个账号已刷新"
        if name == "checkin":
            body = self._with_gate_retry("checkin", self._client.checkin_all)
            return "已触发" if body.get("started") else "面板未启动"
        if name == "travel":
            body = self._with_gate_retry("travel", self._client.travel_all)
            return "已触发" if body.get("started") else "面板未启动"
        if name == "activity":
            body = self._with_gate_retry("activity", self._client.activity_all)
            return "已触发" if body.get("started") else "面板未启动"
        if name == "keepalive":
            body = self._with_gate_retry("keepalive", self._client.keepalive_all)
            return "已触发" if body.get("started") else "面板未启动"
        if name == "growth":
            scan = self._client.tasks_scan()
            pending = _as_int(scan.get("pending_count"))
            if pending <= 0:
                return "没有可自动化的待办"
            queue = self._with_gate_retry("growth", lambda: self._client.tasks_run_queue(1))
            total = _as_int(queue.get("total"))
            if queue.get("started"):
                return f"扫描 {pending} 项，队列已启动 {total} 项"
            return f"扫描 {pending} 项，队列未启动（{queue.get('message') or '未知原因'}）"
        raise Wb2apiOpsError(f"未知步骤 {name}")

    def _with_gate_retry(self, label: str, action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """批量闸门被占（409）时退避重试，直到超过等待上限。"""
        deadline = self._clock.monotonic() + max(0.0, self._wb.automation_gate_wait_seconds)
        attempt = 0
        while True:
            try:
                return action()
            except Wb2apiError as exc:
                attempt += 1
                if not exc.busy or self._clock.monotonic() >= deadline:
                    raise
                logger.info("wb2api %s waiting for panel batch gate (attempt %s)", label, attempt)
                self._sleep(8.0)

    def _persist_job(self, job: dict[str, Any]) -> None:
        snapshot = {
            key: value
            for key, value in job.items()
            if key in ("id", "state", "started_at", "finished_at", "steps")
        }
        snapshot["steps"] = [dict(step) for step in job.get("steps") or []][:MAX_REMEMBERED_STEPS]
        snapshot["updated_at"] = self._now().isoformat(timespec="seconds")
        self._store.set_state(JOB_SNAPSHOT_KEY, json.dumps(snapshot, ensure_ascii=False), self._clock.now())

    # ------------------------------------------------------- 快过期积分调度

    def burn_expiring(self, *, days: int = 0, confirm: bool = False) -> dict[str, Any]:
        self._require_enabled()
        window_days = days if days > 0 else self._wb.expiry_warn_days
        now = self._now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        until_day = today + timedelta(days=window_days)
        overview = self._client.raw_overview()
        targets: list[dict[str, Any]] = []
        realms: set[str] = set()
        last_expiry: datetime | None = None
        for item in overview.get("accounts") or []:
            if not isinstance(item, dict):
                continue
            remaining = 0
            expiry_day: datetime | None = None
            for bucket in item.get("credits_expiry_buckets") or []:
                if not isinstance(bucket, dict):
                    continue
                when = _parse_local_day(bucket.get("date") or bucket.get("expires_at"))
                remain = _as_int(bucket.get("remain"))
                if when is None or remain <= 0:
                    continue
                when = when.astimezone(self._tz)
                if when > until_day:
                    continue
                remaining += remain
                expiry_day = when if expiry_day is None else max(expiry_day, when)
            if remaining <= 0:
                continue
            realm = str(item.get("realm") or "")
            targets.append(
                {
                    "uid": str(item.get("uid") or ""),
                    "nickname": str(item.get("nickname") or ""),
                    "realm": realm,
                    "credits": _as_int(item.get("credits")),
                    "expiring": remaining,
                    "expiry_date": expiry_day.strftime("%m-%d") if expiry_day else "",
                }
            )
            if realm:
                realms.add(realm)
            if expiry_day is not None and (last_expiry is None or expiry_day > last_expiry):
                last_expiry = expiry_day

        if not targets:
            return {
                "ok": False,
                "error": "nothing_expiring",
                "message": f"{window_days} 天内没有要过期的积分，不需要调度。",
            }

        targets.sort(key=lambda row: (-row["expiring"], row["nickname"]))
        # 只有「到期量够大」的号值得改路由：每天签到攒下的零头也会在几天内到期，
        # 把它们全塞进先烧层会让整个池都变成优先层，等于没有优先级。
        floor = max(0, self._wb.burn_min_credits)
        burn_targets = [row for row in targets if row["expiring"] >= floor]
        burn_total = sum(row["expiring"] for row in burn_targets)
        total_expiring = sum(row["expiring"] for row in targets)
        if not burn_targets:
            return {
                "ok": False,
                "no_changes": True,
                "action": "burn_expiring",
                "window_days": window_days,
                "burn_min_credits": floor,
                "targets": [],
                "expiring_total_all": total_expiring,
                "summary": (
                    f"{len(targets)} 个号共 {total_expiring} 分要过期，但都低于 {floor} 分的调度下限，不动路由"
                ),
            }
        small_total = total_expiring - burn_total
        current_keys = ["prefer_expiring"]
        for realm in sorted(realms):
            current_keys.append(f"reserve_credits_by_realm.{realm}")
            current_keys.append(f"account_daily_credit_limit_by_realm.{realm}")
        for row in burn_targets:
            current_keys.append(f"account_priority.{row['uid']}")
            current_keys.append(f"account_daily_credit_limit_overrides.{row['uid']}")
        current = self._client.read_pool_config(current_keys)

        updates: dict[str, Any] = {"prefer_expiring": True}
        changes: list[dict[str, Any]] = []
        for realm in sorted(realms):
            reserve_key = f"reserve_credits_by_realm.{realm}"
            before = current[reserve_key]["value"] if current[reserve_key]["present"] else None
            after = min(_as_int(before), self._wb.burn_reserve_credits) if before is not None else self._wb.burn_reserve_credits
            if before != after:
                updates[reserve_key] = after
                changes.append({"key": reserve_key, "before": before, "after": after})
            daily_key = f"account_daily_credit_limit_by_realm.{realm}"
            daily_before = current[daily_key]["value"] if current[daily_key]["present"] else None
            if daily_before not in (None, 0):
                updates[daily_key] = 0
                changes.append({"key": daily_key, "before": daily_before, "after": 0})
        for row in burn_targets:
            pri_key = f"account_priority.{row['uid']}"
            pri_before = current[pri_key]["value"] if current[pri_key]["present"] else None
            if pri_before != 1:
                updates[pri_key] = 1
                changes.append({"key": pri_key, "before": pri_before, "after": 1, "account": row["nickname"]})
            limit_key = f"account_daily_credit_limit_overrides.{row['uid']}"
            limit_before = current[limit_key]["value"] if current[limit_key]["present"] else None
            if limit_before not in (None, 0):
                updates[limit_key] = 0
                changes.append({"key": limit_key, "before": limit_before, "after": 0, "account": row["nickname"]})

        revert_at = (last_expiry + timedelta(days=1)) if last_expiry else (now + timedelta(days=window_days))
        revert_at = revert_at.replace(hour=3, minute=0, second=0, microsecond=0)
        # 积分按域隔离：某个域没有请求，降阈值也只能保证「有请求时先烧这个号」。
        realm_traffic = self._realm_traffic_today()
        idle_realms = [realm for realm in sorted(realms) if not realm_traffic.get(realm, {}).get("requests")]
        constraint = ""
        if idle_realms:
            constraint = (
                f"{'、'.join(idle_realms)} 域今天没有请求；积分按域计费，阈值调完只保证有该域请求时优先烧这些号，"
                "真要烧掉需要这些域的模型被调用"
            )
        summary = (
            f"{len(burn_targets)} 个号 {burn_total} 分优先烧（{len(changes)} 项阈值调整，"
            f"{revert_at.strftime('%m-%d %H:%M')} 自动还原）"
            if changes
            else f"{len(burn_targets)} 个号 {burn_total} 分要过期，当前阈值已经是最优，无需改动"
        )
        if small_total:
            summary += f"，另有 {len(targets) - len(burn_targets)} 个小额到期共 {small_total} 分不动路由"
        plan = {
            "action": "burn_expiring",
            "window_days": window_days,
            "burn_min_credits": floor,
            "targets": burn_targets[:8],
            "targets_truncated": max(0, len(burn_targets) - 8),
            "target_count": len(burn_targets),
            "expiring_total": burn_total,
            "expiring_total_all": total_expiring,
            "changes": changes,
            "realm_traffic": realm_traffic,
            "constraint": constraint,
            "revert_at": revert_at.isoformat(timespec="seconds"),
            "summary": summary,
        }
        plan["markdown"] = self._burn_markdown(plan, applied=False)
        if not changes:
            return {"ok": False, "no_changes": True, **plan}
        if not confirm:
            return {"confirmation_required": True, **plan}

        self._client.patch_pool_config({k: v for k, v in updates.items()}, allowed=ALLOWED_CONFIG_PATTERNS)
        actual = self._client.read_pool_config(list(updates.keys()))
        previous = {
            key: {"present": current[key]["present"], "value": current[key]["value"]}
            for key in updates
        }
        state = self._load_state()
        state["overlay"] = {
            "updates": updates,
            "previous": previous,
            "applied_at": now.isoformat(timespec="seconds"),
            "revert_at": revert_at.isoformat(timespec="seconds"),
            "note": f"快过期调度：{len(burn_targets)} 个号 {burn_total} 分，窗口 {window_days} 天",
        }
        self._save_state(state)
        logger.info(
            "wb2api burn_expiring applied: %s changes, %s targets, revert at %s",
            len(updates),
            len(burn_targets),
            state["overlay"]["revert_at"],
        )
        return {
            "ok": True,
            "applied": updates,
            "verified": {k: actual[k]["value"] for k in actual},
            "revert_at": state["overlay"]["revert_at"],
            "summary": plan["summary"],
            "markdown": self._burn_markdown(plan, applied=True),
        }

    def _realm_traffic_today(self) -> dict[str, dict[str, Any]]:
        """今日各域的实际用量：判断「降阈值」能不能真的烧掉这些积分。"""
        try:
            usage = self._client.usage()
        except Wb2apiError as exc:
            logger.warning("wb2api usage unavailable while planning burn: %s", exc)
            return {}
        out: dict[str, dict[str, Any]] = {}
        for row in usage.get("by_realm") or []:
            if not isinstance(row, dict):
                continue
            realm = str(row.get("model") or row.get("name") or "").strip()
            if not realm:
                continue
            out[realm] = {
                "requests": _as_int(row.get("requests")),
                "credits": round(_as_float(row.get("credits")), 2),
            }
        return out

    def _burn_markdown(self, plan: dict[str, Any], *, applied: bool) -> str:
        verb = "已生效" if applied else "预检"
        count = plan.get("target_count") or len(plan.get("targets") or [])
        lines = [
            f"**{verb}：{plan.get('window_days')} 天内到期 {plan.get('expiring_total')} 分优先烧**（{count} 个号）",
        ]
        if plan.get("revert_at"):
            lines.append(f"还原时间 {str(plan['revert_at'])[5:16].replace('T', ' ')}")
        changes = [c for c in plan.get("changes") or [] if isinstance(c, dict)]
        if changes:
            lines.append("")
            lines.append("| 项 | 现在 | 改为 |")
            lines.append("| --- | --- | --- |")
            for item in changes[:5]:
                key = str(item.get("key") or "")
                label = item.get("account") or key.split(".")[0]
                lines.append(f"| {label} | {item.get('before') if item.get('before') is not None else '未设'} | {item.get('after')} |")
            if len(changes) > 5:
                lines.append(f"| 其余 {len(changes) - 5} 项 | | |")
        if plan.get("constraint"):
            lines.append("")
            lines.append(f"注意：{plan['constraint']}")
        return "\n".join(lines).strip()

    def revert_failure(self) -> dict[str, Any] | None:
        """到期调度还原失败的信息（供 watch 告警去重），没有失败返回 None。"""
        overlay = self._load_state().get("overlay") or {}
        if not isinstance(overlay, dict):
            return None
        if not overlay.get("revert_failed_at"):
            return None
        return {
            "at": overlay.get("revert_failed_at"),
            "error": overlay.get("revert_error"),
            "revert_at": overlay.get("revert_at"),
        }

    def _note_revert_failure(self, exc: Exception) -> None:
        state = self._load_state()
        overlay = state.get("overlay")
        if not isinstance(overlay, dict):
            return
        overlay["revert_failed_at"] = self._now().isoformat(timespec="seconds")
        overlay["revert_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        state["overlay"] = overlay
        self._save_state(state)

    def revert(self, *, confirm: bool = False) -> dict[str, Any]:
        self._require_enabled()
        state = self._load_state()
        overlay = state.get("overlay") or None
        pauses = [p for p in state.get("pauses") or [] if isinstance(p, dict)]
        if not overlay and not pauses:
            return {"ok": False, "error": "nothing_to_revert", "message": "没有由本服务改过的东西需要还原。"}
        plan = {
            "action": "revert",
            "config_keys": list((overlay or {}).get("updates") or {}),
            "pauses": [p.get("nickname") for p in pauses],
            "effect": "把阈值调度改过的键恢复原值（原来没有的键直接删除），并恢复由本服务暂停的账号",
        }
        if not confirm:
            return {
                "confirmation_required": True,
                **plan,
                "markdown": "**预检：还原本服务的改动**\n"
                f"配置 {len(plan['config_keys'])} 项"
                + (f"，账号 {'、'.join(plan['pauses'])}" if plan["pauses"] else ""),
            }

        restored: list[str] = []
        if overlay:
            previous = overlay.get("previous") or {}
            restore_map: dict[str, Any] = {}
            for key, item in previous.items():
                if not isinstance(item, dict):
                    continue
                restore_map[key] = item.get("value") if item.get("present") else None
            if restore_map:
                self._client.patch_pool_config(restore_map, allowed=ALLOWED_CONFIG_PATTERNS)
                restored = sorted(restore_map)
            state["overlay"] = None
        resumed: list[str] = []
        for item in pauses:
            uid = str(item.get("uid") or "")
            if not uid:
                continue
            try:
                self._client.resume_account(uid)
                resumed.append(str(item.get("nickname") or uid))
            except Wb2apiError as exc:
                logger.warning("wb2api resume on revert failed uid=%s: %s", uid, exc)
        state["pauses"] = []
        self._save_state(state)
        return {
            "ok": True,
            "restored_keys": restored,
            "resumed": resumed,
            "summary": f"已还原 {len(restored)} 个配置键、恢复 {len(resumed)} 个账号。",
            "markdown": (
                f"**已还原**（配置 {len(restored)} 项"
                + (f"，账号 {len(resumed)} 个：{'、'.join(resumed)}" if resumed else "")
                + "）"
            ),
        }

    # -------------------------------------------------------------- worker tick

    def run_due(self) -> list[str]:
        """worker 周期调用：到点的暂停自动恢复、到期的阈值调度自动还原。"""
        if not self.enabled:
            return []
        done: list[str] = []
        state = self._load_state()
        now = self._now()

        remaining: list[dict[str, Any]] = []
        for item in state.get("pauses") or []:
            if not isinstance(item, dict):
                continue
            until = _parse_local_day(item.get("until"))
            if until is None:
                remaining.append(item)
                continue
            if until.astimezone(self._tz) > now:
                remaining.append(item)
                continue
            uid = str(item.get("uid") or "")
            try:
                self._client.resume_account(uid)
                done.append(f"恢复 {item.get('nickname') or uid}")
                logger.info("wb2api scheduled resume uid=%s", uid)
            except Wb2apiError as exc:
                logger.warning("wb2api scheduled resume failed uid=%s: %s", uid, exc)
                remaining.append(item)
        if len(remaining) != len(state.get("pauses") or []):
            state["pauses"] = remaining
            self._save_state(state)

        overlay = state.get("overlay") or None
        if overlay:
            revert_at = _parse_local_day(overlay.get("revert_at"))
            if revert_at is not None and revert_at.astimezone(self._tz) <= now:
                try:
                    self.revert(confirm=True)
                    done.append("还原到期阈值调度")
                except Wb2apiError as exc:
                    # 还不上就记下来（watch 会出一次告警），下一个 tick 继续重试。
                    logger.warning("wb2api scheduled revert failed: %s", exc)
                    self._note_revert_failure(exc)

        if self._job is not None:
            self._persist_job(self._job)
        else:
            self._mark_stale_job(now)
        return done

    def _mark_stale_job(self, now: datetime) -> None:
        """进程重启后残留的「running」快照要标成中断，否则状态会永远显示在跑。

        判据取快照自己的 ``updated_at``（作业线程每推进一步就写一次）：活着的作业会持续
        刷新时间戳，线程随进程一起死了才会停在原地。
        """
        raw = self._store.get_state(JOB_SNAPSHOT_KEY)
        if not raw:
            return
        try:
            snapshot = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(snapshot, dict) or snapshot.get("state") != "running":
            return
        seen = _parse_local_day(snapshot.get("updated_at") or snapshot.get("started_at"))
        if seen is None:
            return
        limit = max(300.0, self._wb.automation_gate_wait_seconds + 120.0)
        age = (now - seen.astimezone(self._tz)).total_seconds()
        if age <= limit:
            return
        snapshot["state"] = (
            "done" if all(isinstance(s, dict) and s.get("status") == "ok" for s in snapshot.get("steps") or []) else "interrupted"
        )
        snapshot["finished_at"] = now.isoformat(timespec="seconds")
        snapshot["updated_at"] = snapshot["finished_at"]
        self._store.set_state(JOB_SNAPSHOT_KEY, json.dumps(snapshot, ensure_ascii=False), self._clock.now())
        logger.info("wb2api automation snapshot marked interrupted (last write %s)", seen.isoformat())

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise Wb2apiOpsError("未配置 wb2api 面板（WB2API_BASE_URL / WB2API_API_KEY），写操作不可用")
