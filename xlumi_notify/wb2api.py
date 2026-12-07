"""WorkBuddy2API（wb2api）面板客户端：只读视图 + 受控写接口原语。

鉴权就是网关自己的 ``api_key``（``Authorization: Bearer``）。读接口（overview /
credit_history / usage / request_metrics）折成三份视图；写接口（签到、活跃、旅行、
保活、余额刷新、任务队列、暂停/恢复选号、配置保存）只在这里做成薄原语，
调度与确认策略放在 ``wb2api_ops.py``。

面板返回的是原始结构（每个账号一条、每个请求一条），这里折成三份视图：

- ``credits``：池总量 + 每号余额与到期批次 + 今日流水与今日计费；
- ``usage``：一个窗口内的请求、token、缓存命中、耗时与按模型/账号的积分分摊；
- ``health``：请求成功率、近期失败、账号池与代理出口状态。

每份视图都带 ``summary`` 与 ``markdown``：数字与排版由代码算好，模型只负责转述，
避免它把 12000 积分说成 1200，也避免每次回答的版式都不一样。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import time
from typing import Any, Callable
import urllib.error
from urllib.parse import urlencode
import urllib.request

from .models import Wb2apiConfig

logger = logging.getLogger("xlumi_notify.wb2api")

OVERVIEW_PATH = "/panel/api/overview"
CREDIT_HISTORY_PATH = "/panel/api/credit_history"
USAGE_PATH = "/panel/api/usage"
REQUEST_METRICS_PATH = "/panel/api/request_metrics"
TASKS_QUEUE_PATH = "/panel/api/tasks/queue"
CONFIG_PATH = "/panel/api/config"

LEDGER_MAX_ENTRIES = 1000
MAX_ACCOUNT_ROWS = 20
MAX_BREAKDOWN_ROWS = 5
CACHE_TTL_SECONDS = 15.0


class Wb2apiError(RuntimeError):
    """面板不可达、鉴权失败、批量闸门被占或返回体不是预期结构。"""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    @property
    def busy(self) -> bool:
        """面板的批量闸门被占（409）——同一步稍后重试即可。"""
        return self.status == 409


def _as_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _as_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _format_credits(value: float) -> str:
    if abs(value - round(value)) < 0.005:
        return str(int(round(value)))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _format_tokens(value: int) -> str:
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.2f}B"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return str(value)


def _parse_local_day(value: Any) -> datetime | None:
    """``2027-01-03`` / ``2027-01-03T09:09:46+08:00`` 都解成 aware datetime。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _apply_dotted(root: dict[str, Any], dotted: str, value: Any) -> None:
    """按点路径写入/删除：``reserve_credits_by_realm.global``；``None`` = 删键。

    删完顺带剪掉变空的父级字典：还原时不该在配置里留一堆空对象。
    """
    parts = [part for part in dotted.split(".") if part]
    if not parts:
        raise Wb2apiError("空的配置路径")
    chain: list[tuple[dict[str, Any], str]] = []
    cursor: dict[str, Any] = root
    for part in parts[:-1]:
        nxt = cursor.get(part)
        if nxt is None:
            nxt = {}
            cursor[part] = nxt
        if not isinstance(nxt, dict):
            raise Wb2apiError(f"配置路径 {dotted} 的 {part} 不是对象")
        chain.append((cursor, part))
        cursor = nxt
    if value is None:
        cursor.pop(parts[-1], None)
        for parent, key in reversed(chain):
            child = parent.get(key)
            if isinstance(child, dict) and not child:
                parent.pop(key, None)
            else:
                break
    else:
        cursor[parts[-1]] = value


def read_dotted(root: Any, dotted: str) -> tuple[bool, Any]:
    """读点路径：返回 (是否存在, 值)。"""
    cursor = root
    for part in [p for p in dotted.split(".") if p]:
        if not isinstance(cursor, dict) or part not in cursor:
            return (False, None)
        cursor = cursor[part]
    return (True, cursor)


def _short_date(value: Any) -> str:
    parsed = _parse_local_day(value)
    return parsed.strftime("%m-%d") if parsed else ""


def _config_key_allowed(key: str, allowed: set[str]) -> bool:
    """白名单匹配：精确键，或 ``前缀.*`` 形式。"""
    for pattern in allowed:
        if pattern.endswith(".*"):
            if key.startswith(pattern[:-1]):
                return True
        elif key == pattern:
            return True
    return False


def _default_http_get(url: str, timeout: float, headers: dict[str, str]) -> Any:
    request = urllib.request.Request(url, method="GET", headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    return json.loads(raw.decode("utf-8"))


def _default_http_post(url: str, timeout: float, headers: dict[str, str], body: Any) -> Any:
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    merged = dict(headers)
    merged["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=payload, method="POST", headers=merged)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


@dataclass(frozen=True)
class _CachedBody:
    at: float
    body: Any


class Wb2apiPanelClient:
    """Read-only view over the wb2api panel; every failure surfaces as ``Wb2apiError``."""

    def __init__(
        self,
        config: Wb2apiConfig,
        *,
        tz_offset_hours: int = 8,
        http_get: Callable[[str, float, dict[str, str]], Any] | None = None,
        http_post: Callable[[str, float, dict[str, str], Any], Any] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._config = config
        self._tz = timezone(timedelta(hours=tz_offset_hours))
        self._http_get = http_get or _default_http_get
        self._http_post = http_post or _default_http_post
        self._monotonic = monotonic_fn or time.monotonic
        self._now_fn = now_fn
        self._cache: dict[str, _CachedBody] = {}

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    # ------------------------------------------------------------------ HTTP

    def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        if not self.enabled:
            raise Wb2apiError("wb2api 未配置：缺少 WB2API_BASE_URL / WB2API_API_KEY")
        url = self._config.base_url.rstrip("/") + path
        if params:
            url = f"{url}?{urlencode(params)}"
        cached = self._cache.get(url)
        now = self._monotonic()
        if cached is not None and now - cached.at < CACHE_TTL_SECONDS:
            return cached.body

        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._config.api_key}",
            "User-Agent": "xLumi-Notify-Wb2api/1.0",
        }
        try:
            body = self._http_get(url, self._config.timeout_seconds, headers)
        except urllib.error.HTTPError as exc:
            raise self._http_error(path, exc) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise Wb2apiError(f"面板不可达（{path}）：{type(exc).__name__}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise Wb2apiError(f"面板接口 {path} 返回的不是 JSON") from exc

        self._cache[url] = _CachedBody(at=now, body=body)
        return body

    def _post(self, path: str, body: Any = None) -> Any:
        """写接口原语：不缓存，成功后整片清掉读缓存（面板状态已变）。"""
        if not self.enabled:
            raise Wb2apiError("wb2api 未配置：缺少 WB2API_BASE_URL / WB2API_API_KEY")
        url = self._config.base_url.rstrip("/") + path
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._config.api_key}",
            "User-Agent": "xLumi-Notify-Wb2apiOps/1.0",
        }
        try:
            result = self._http_post(url, self._config.timeout_seconds, headers, body)
        except urllib.error.HTTPError as exc:
            raise self._http_error(path, exc) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise Wb2apiError(f"面板不可达（{path}）：{type(exc).__name__}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise Wb2apiError(f"面板接口 {path} 返回的不是 JSON") from exc
        self._cache.clear()
        return result

    @staticmethod
    def _http_error(path: str, exc: urllib.error.HTTPError) -> Wb2apiError:
        detail = ""
        code = None
        try:
            raw = exc.read() or b""
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            if isinstance(payload, dict):
                detail = str(payload.get("error") or payload.get("message") or "")[:200]
                code = str(payload.get("code") or "") or None
        except Exception:  # noqa: BLE001 - 错误体解析失败不影响主判定
            detail = ""
        if exc.code == 401:
            return Wb2apiError("面板鉴权失败：WB2API_API_KEY 与面板 api_key 不一致（401）", status=401, code="unauthorized")
        if exc.code == 409:
            return Wb2apiError(
                f"面板繁忙：{detail or '已有全量任务在执行中'}",
                status=409,
                code="batch_busy",
            )
        suffix = f"（{detail}）" if detail else ""
        return Wb2apiError(f"面板接口 {path} 返回 HTTP {exc.code}{suffix}", status=exc.code, code=code)

    def _now(self) -> datetime:
        if self._now_fn is not None:
            return self._now_fn()
        return datetime.now(self._tz)

    # ------------------------------------------------------------- 写接口原语

    def pause_account(self, uid: str) -> dict[str, Any]:
        return self._ensure_dict(
            self._post(f"/panel/api/accounts/{uid}/pause"),
            "pause_account",
        )

    def resume_account(self, uid: str) -> dict[str, Any]:
        return self._ensure_dict(
            self._post(f"/panel/api/accounts/{uid}/resume"),
            "resume_account",
        )

    def checkin_all(self) -> dict[str, Any]:
        return self._ensure_dict(self._post("/panel/api/checkin_all"), "checkin_all")

    def travel_all(self) -> dict[str, Any]:
        return self._ensure_dict(self._post("/panel/api/travel_all"), "travel_all")

    def activity_all(self) -> dict[str, Any]:
        return self._ensure_dict(self._post("/panel/api/activity_all"), "activity_all")

    def keepalive_all(self) -> dict[str, Any]:
        return self._ensure_dict(self._post("/panel/api/keepalive_all"), "keepalive_all")

    def balance_all(self) -> dict[str, Any]:
        return self._ensure_dict(self._post("/panel/api/balance_all"), "balance_all")

    def tasks_scan(self) -> dict[str, Any]:
        return self._ensure_dict(self._post("/panel/api/tasks/scan_all"), "tasks_scan")

    def tasks_run_queue(self, concurrency: int = 1) -> dict[str, Any]:
        concurrency = max(1, min(4, int(concurrency)))
        return self._ensure_dict(
            self._post("/panel/api/tasks/run_queue", {"concurrency": concurrency}),
            "tasks_run_queue",
        )

    def tasks_queue_status(self) -> dict[str, Any]:
        body = self._get(TASKS_QUEUE_PATH)
        return body if isinstance(body, dict) else {}

    def fetch_config(self) -> dict[str, Any]:
        """当前配置原文。返回值含面板 secret（api_key），调用方不得落到日志或工具输出。"""
        body = self._get(CONFIG_PATH)
        config = body.get("config") if isinstance(body, dict) else None
        if not isinstance(config, dict):
            raise Wb2apiError("面板 config 结构异常")
        return config

    def raw_overview(self) -> dict[str, Any]:
        """池总览原文（不含凭证），供 ops 侧自行按更长的到期窗口计算。"""
        body = self._get(OVERVIEW_PATH)
        if not isinstance(body, dict):
            raise Wb2apiError("面板 overview 结构异常")
        return body

    def read_pool_config(self, keys: list[str]) -> dict[str, dict[str, Any]]:
        """读 pool 下若干点路径当前值：{key: {present, value}}，用于改动前快照与改动后回读。"""
        pool = self.fetch_config().get("pool")
        root = pool if isinstance(pool, dict) else {}
        out: dict[str, dict[str, Any]] = {}
        for key in keys:
            present, value = read_dotted(root, key)
            out[key] = {"present": present, "value": value}
        return out

    def patch_pool_config(self, updates: dict[str, Any], *, allowed: set[str]) -> dict[str, Any]:
        """按点路径改 ``pool`` 下白名单键后整份回写；``None`` 表示删除该键。

        白名单支持 ``account_priority.*`` 这类前缀写法。读到的 api_key 只在这一次请求
        里存在，不返回、不落盘。
        """
        unknown = sorted(key for key in updates if not _config_key_allowed(key, allowed))
        if unknown:
            raise Wb2apiError(f"不允许改动的配置键：{', '.join(unknown)}")
        config = self.fetch_config()
        pool = config.get("pool")
        if not isinstance(pool, dict):
            raise Wb2apiError("面板 config.pool 结构异常")
        for dotted, value in updates.items():
            _apply_dotted(pool, dotted, value)
        result = self._post(CONFIG_PATH, config)
        if isinstance(result, dict) and result.get("ok") is False:
            raise Wb2apiError(f"面板拒绝保存配置：{result.get('error') or result}")
        return {
            "ok": True,
            "restart_required": list((result or {}).get("restart_required") or []),
        }

    @staticmethod
    def _ensure_dict(body: Any, action: str) -> dict[str, Any]:
        if isinstance(body, dict):
            if body.get("ok") is False and body.get("error"):
                raise Wb2apiError(f"{action} 失败：{body.get('error')}")
            return body
        raise Wb2apiError(f"{action} 返回结构异常")

    def _today_start(self) -> datetime:
        now = self._now()
        return now.replace(hour=0, minute=0, second=0, microsecond=0)

    # --------------------------------------------------------------- credits

    def credits(self, *, account: str | None = None) -> dict[str, Any]:
        overview = self._get(OVERVIEW_PATH)
        if not isinstance(overview, dict):
            raise Wb2apiError("面板 overview 结构异常")

        accounts = [item for item in overview.get("accounts") or [] if isinstance(item, dict)]
        today_start = self._today_start()
        now = self._now()
        warn_days = self._config.expiry_warn_days
        warn_until = today_start + timedelta(days=warn_days)
        ledger = self._ledger(today_start)
        needle = (account or "").strip().lower()

        rows: list[dict[str, Any]] = []
        for item in accounts:
            uid = str(item.get("uid") or "")
            nickname = str(item.get("nickname") or "") or uid[:8]
            if needle and needle not in nickname.lower() and not uid.lower().startswith(needle):
                continue
            credits_value = _as_int(item.get("credits"))
            expiring = 0
            buckets: list[dict[str, Any]] = []
            for bucket in item.get("credits_expiry_buckets") or []:
                if not isinstance(bucket, dict):
                    continue
                when = _parse_local_day(bucket.get("date"))
                remain = _as_int(bucket.get("remain"))
                if remain <= 0:
                    continue
                buckets.append({"date": str(bucket.get("date") or ""), "remain": remain})
                if when is not None and when.replace(tzinfo=self._tz) <= warn_until:
                    expiring += remain
            buckets.sort(key=lambda b: b["date"])
            flow = ledger.get(uid, {"spend": 0.0, "earn": 0.0, "changes": 0})
            rows.append(
                {
                    "uid": uid,
                    "nickname": nickname,
                    "realm": str(item.get("realm") or ""),
                    "credits": credits_value,
                    "expiring_within_days": expiring,
                    "earliest_expiry": str(item.get("credits_earliest_expiry") or ""),
                    "expiry_buckets": buckets[:8],
                    "today_spend": round(flow["spend"], 2),
                    "today_earn": round(flow["earn"], 2),
                    "today_changes": flow["changes"],
                    "low": credits_value < self._config.low_credit_threshold,
                    "auth_state": str(item.get("auth_state") or ""),
                    "cooling": bool(item.get("cooling")),
                    "disabled": bool(item.get("disabled")),
                    "last_success": str(item.get("last_success") or ""),
                }
            )

        rows.sort(key=lambda row: (row["credits"], row["nickname"]))
        total_credits = sum(row["credits"] for row in rows)
        by_realm: dict[str, int] = {}
        for row in rows:
            if row["realm"]:
                by_realm[row["realm"]] = by_realm.get(row["realm"], 0) + row["credits"]
        today_spend = sum(row["today_spend"] for row in rows)
        today_earn = sum(row["today_earn"] for row in rows)
        expiring_total = sum(row["expiring_within_days"] for row in rows)
        low_rows = [row for row in rows if row["low"]]
        refreshed_at = _parse_local_day(overview.get("balance_refreshed_at"))
        stale_minutes = int((now - refreshed_at).total_seconds() // 60) if refreshed_at else None
        # 余额流水（上游账号层面的加减分，含网页端等其他来源）与网关计费是两套口径，
        # 两个都给出并各自标注，避免回答「今天用了多少积分」时把其中一个当成另一个。
        billed_credits: float | None = None
        billed_requests: int | None = None
        try:
            usage_today = self.usage()
            billed_credits = round(_as_float(usage_today.get("credits")), 2)
            billed_requests = _as_int(usage_today.get("requests"))
        except Wb2apiError as exc:
            logger.warning("wb2api usage unavailable while reading credits: %s", exc)

        summary_parts = [
            f"{len(rows)} 个账号共 {total_credits} 积分"
            + ("（" + " / ".join(f"{k} {v}" for k, v in sorted(by_realm.items())) + "）" if by_realm else "")
        ]
        if billed_credits is not None:
            summary_parts.append(f"今日网关计费 {_format_credits(billed_credits)} 积分（{billed_requests} 次请求）")
        if today_spend or today_earn:
            summary_parts.append(
                f"余额流水 -{_format_credits(today_spend)} / +{_format_credits(today_earn)}"
            )
        if expiring_total:
            summary_parts.append(f"{warn_days} 天内到期 {expiring_total}")
        if low_rows:
            summary_parts.append(
                f"{len(low_rows)} 个账号低于 {self._config.low_credit_threshold} 分（"
                + "、".join(f"{row['nickname']} {row['credits']}" for row in low_rows[:3])
                + "）"
            )
        else:
            summary_parts.append(f"无账号低于 {self._config.low_credit_threshold} 分")

        view: dict[str, Any] = {
            "as_of": now.isoformat(timespec="seconds"),
            "summary": "；".join(summary_parts) + "。",
            "total_credits": total_credits,
            "credits_by_realm": by_realm,
            "expiring_within_days": expiring_total,
            "expiry_warn_days": warn_days,
            "low_credit_threshold": self._config.low_credit_threshold,
            "low_accounts": [row["nickname"] for row in low_rows],
            "today_spend": round(today_spend, 2),
            "today_earn": round(today_earn, 2),
            "today_billed_credits": billed_credits,
            "today_billed_requests": billed_requests,
            "pool": {
                "total": _as_int(overview.get("total")),
                "healthy": _as_int(overview.get("healthy")),
                "cooling": _as_int(overview.get("cooling")),
                "disabled": _as_int(overview.get("disabled")),
                "paused": _as_int(overview.get("paused")),
                "model_locks": len(overview.get("model_locks") or []),
            },
            "balance_refreshed_at": overview.get("balance_refreshed_at"),
            "balance_stale_minutes": stale_minutes,
            "version": overview.get("version"),
            "uptime_seconds": _as_int(overview.get("uptime_sec")),
            "accounts": rows[:MAX_ACCOUNT_ROWS],
            "accounts_truncated": max(0, len(rows) - MAX_ACCOUNT_ROWS),
        }
        view["markdown"] = render_credits_markdown(view)
        return view

    def _ledger(self, since: datetime) -> dict[str, dict[str, float]]:
        """今日积分流水：每号消耗（负向之和）与入账（正向之和）。"""
        try:
            body = self._get(CREDIT_HISTORY_PATH, {"limit": str(LEDGER_MAX_ENTRIES)})
        except Wb2apiError as exc:
            logger.warning("wb2api credit history unavailable: %s", exc)
            return {}
        if not isinstance(body, dict):
            return {}
        out: dict[str, dict[str, float]] = {}
        for entry in body.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            when = _parse_local_day(entry.get("time"))
            if when is None or when < since:
                continue
            uid = str(entry.get("uid") or "")
            if not uid:
                continue
            delta = _as_float(entry.get("delta"))
            slot = out.setdefault(uid, {"spend": 0.0, "earn": 0.0, "changes": 0})
            slot["changes"] = int(slot["changes"]) + 1
            if delta < 0:
                slot["spend"] = float(slot["spend"]) + abs(delta)
            else:
                slot["earn"] = float(slot["earn"]) + delta
        return out

    # ----------------------------------------------------------------- usage

    def usage(self, *, hours: int | None = None) -> dict[str, Any]:
        """默认统计本地时区「今日」，``hours`` 给定时改用滚动窗口。"""
        now = self._now()
        if hours is not None and hours > 0:
            params = {"hours": str(int(hours))}
            window_label = f"近 {int(hours)} 小时"
        else:
            params = {
                "from": str(int(self._today_start().timestamp())),
                "to": str(int(now.timestamp())),
            }
            window_label = "今日"

        body = self._get(USAGE_PATH, params)
        if not isinstance(body, dict):
            raise Wb2apiError("面板 usage 结构异常")
        totals = body.get("totals") if isinstance(body.get("totals"), dict) else {}
        requests = _as_int(totals.get("requests"))
        errors = _as_int(totals.get("errors"))
        credits_used = round(_as_float(totals.get("credits")), 2)
        total_tokens = _as_int(totals.get("total_tokens"))
        cache_hit_rate = round(_as_float(totals.get("cache_hit_rate")), 1)
        avg_latency_ms = int(round(_as_float(totals.get("avg_latency_ms"))))
        avg_tps = round(_as_float(totals.get("avg_tokens_per_second")), 1)
        error_rate = round(errors / requests * 100, 2) if requests else 0.0

        models = self._breakdown(body.get("credit_by_model") or [], "key")
        accounts = self._breakdown(body.get("credit_by_account") or [], "nickname")
        realms = self._breakdown(body.get("by_realm") or [], "key")

        series = [item for item in body.get("series") or [] if isinstance(item, dict)]
        recent_hours = [
            {
                "t": str(item.get("t") or ""),
                "requests": _as_int(item.get("requests")),
                "credits": round(_as_float(item.get("credits")), 2),
                "errors": _as_int(item.get("errors")),
            }
            for item in series[-6:]
        ]
        peak = max(series, key=lambda item: _as_float(item.get("credits")), default=None)

        summary = (
            f"{window_label} {requests} 次请求、{_format_tokens(total_tokens)} token、"
            f"{_format_credits(credits_used)} 积分"
        )
        if error_rate:
            summary += f"；失败 {errors} 次（{error_rate:.1f}%）"
        if cache_hit_rate:
            summary += f"；缓存命中 {cache_hit_rate:.1f}%"
        if avg_latency_ms:
            summary += f"；平均首字到完成 {avg_latency_ms / 1000:.1f}s"
        if models:
            summary += f"；最贵模型 {models[0]['model']}（{_format_credits(models[0]['credits'])} 分）"
        summary += "。"

        view: dict[str, Any] = {
            "as_of": now.isoformat(timespec="seconds"),
            "window": window_label,
            "summary": summary,
            "requests": requests,
            "errors": errors,
            "error_rate_percent": error_rate,
            "total_tokens": total_tokens,
            "prompt_tokens": _as_int(totals.get("prompt_tokens")),
            "completion_tokens": _as_int(totals.get("completion_tokens")),
            "cache_hit_tokens": _as_int(totals.get("cache_hit_tokens")),
            "cache_hit_rate_percent": cache_hit_rate,
            "credits": credits_used,
            "credits_per_1m_tokens": round(_as_float(totals.get("credits_per_1m_tokens")), 3),
            "avg_latency_ms": avg_latency_ms,
            "avg_tokens_per_second": avg_tps,
            "by_realm": realms,
            "top_models": models,
            "top_accounts": accounts,
            "recent_hours": recent_hours,
            "peak_hour": (
                {
                    "t": str(peak.get("t") or ""),
                    "credits": round(_as_float(peak.get("credits")), 2),
                    "requests": _as_int(peak.get("requests")),
                }
                if peak
                else None
            ),
        }
        view["markdown"] = render_usage_markdown(view)
        return view

    @staticmethod
    def _breakdown(entries: Any, label_key: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            label = str(item.get(label_key) or item.get("key") or "").strip()
            if not label:
                continue
            rows.append(
                {
                    "model" if label_key == "key" else "name": label,
                    "requests": _as_int(item.get("requests")),
                    "credits": round(_as_float(item.get("credits")), 2),
                    "cache_hit_rate_percent": round(_as_float(item.get("cache_hit_rate")), 1),
                }
            )
        rows.sort(key=lambda row: (-row["credits"], row["requests"]))
        return rows[:MAX_BREAKDOWN_ROWS]

    # ---------------------------------------------------------------- health

    def health(self) -> dict[str, Any]:
        overview = self._get(OVERVIEW_PATH)
        if not isinstance(overview, dict):
            raise Wb2apiError("面板 overview 结构异常")
        metrics = self._get(REQUEST_METRICS_PATH)
        if not isinstance(metrics, dict):
            metrics = {}

        recent = [item for item in metrics.get("recent") or [] if isinstance(item, dict)]
        failures = [item for item in recent if item.get("ok") is False]
        proxies = []
        proxy_pool = overview.get("proxy_pool") if isinstance(overview.get("proxy_pool"), dict) else {}
        for item in proxy_pool.get("proxies") or []:
            if not isinstance(item, dict):
                continue
            proxies.append(
                {
                    "name": str(item.get("name") or item.get("id") or ""),
                    "status": str(item.get("status") or ""),
                    "enabled": bool(item.get("enabled", True)),
                    "latency_ms": _as_int(item.get("latency_ms")),
                    "bound_accounts": _as_int(item.get("bound_count")),
                    "last_error": str(item.get("last_error") or ""),
                }
            )

        success_rate = round(_as_float(metrics.get("success_rate")), 1)
        failed = _as_int(metrics.get("failed"))
        completed = _as_int(metrics.get("completed"))
        summary_parts = [
            f"{completed} 次请求成功率 {success_rate}%"
            + (f"、失败 {failed} 次" if failed else "")
            + f"；账号池 {_as_int(overview.get('healthy'))}/{_as_int(overview.get('total'))} 可用"
            + (
                f"（冷却 {_as_int(overview.get('cooling'))}、停用 {_as_int(overview.get('disabled'))}）"
                if _as_int(overview.get("cooling")) or _as_int(overview.get("disabled"))
                else ""
            )
        ]
        bad_proxies = [p for p in proxies if p["status"] and p["status"] != "healthy"]
        if bad_proxies:
            summary_parts.append("异常出口 " + "、".join(f"{p['name']}（{p['status']}）" for p in bad_proxies))
        if failures:
            summary_parts.append(f"最近 100 条记录里 {len(failures)} 条失败")

        view: dict[str, Any] = {
            "as_of": self._now().isoformat(timespec="seconds"),
            "summary": "；".join(summary_parts) + "。",
            "success_rate_percent": success_rate,
            "completed": completed,
            "failed": failed,
            "in_flight": _as_int(metrics.get("in_flight")),
            "avg_duration_ms": int(round(_as_float(metrics.get("avg_duration_ms")))),
            "pool": {
                "total": _as_int(overview.get("total")),
                "healthy": _as_int(overview.get("healthy")),
                "cooling": _as_int(overview.get("cooling")),
                "disabled": _as_int(overview.get("disabled")),
                "paused": _as_int(overview.get("paused")),
                "in_flight_full": bool(overview.get("in_flight_full")),
                "model_locks": len(overview.get("model_locks") or []),
            },
            "proxies": proxies,
            "recent_failures": [
                {
                    "time": str(item.get("time") or ""),
                    "path": str(item.get("path") or ""),
                    "status": item.get("status"),
                    "model": str(item.get("model_eff") or item.get("model") or ""),
                    "account": str(item.get("account") or ""),
                    "outcome": str(item.get("outcome") or ""),
                    "duration_ms": _as_int(item.get("duration_ms")),
                }
                for item in failures[:5]
            ],
            "balance_refreshed_at": overview.get("balance_refreshed_at"),
            "version": overview.get("version"),
            "uptime_seconds": _as_int(overview.get("uptime_sec")),
        }
        view["markdown"] = render_health_markdown(view)
        return view

    # ---------------------------------------------------------------- router

    def query(
        self,
        *,
        scope: str = "credits",
        hours: int | None = None,
        account: str | None = None,
    ) -> dict[str, Any]:
        """Bot 工具入口：按 scope 出视图，未配置时返回可读原因而不是抛异常。"""
        if not self.enabled:
            return {
                "error": "wb2api_not_configured",
                "message": "未配置 WorkBuddy2API 面板：需要 WB2API_BASE_URL 与 WB2API_API_KEY。",
            }
        normalized = (scope or "credits").strip().lower()
        try:
            if normalized == "usage":
                return self.usage(hours=hours)
            if normalized == "health":
                return self.health()
            if normalized not in ("credits", ""):
                return {"error": "invalid_scope", "message": f"未知 scope：{scope}（可选 credits/usage/health）"}
            return self.credits(account=account)
        except Wb2apiError as exc:
            logger.warning("wb2api query failed (%s): %s", normalized, exc)
            return {"error": "wb2api_unavailable", "message": str(exc)}


# ---------------------------------------------------------------------------
# 回答排版：数字与结构在代码里定好，模型只负责转述（手机端 ≤3 列、短行）
# ---------------------------------------------------------------------------


def _clip(text: Any, limit: int = 16) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _join_bits(bits: list[str]) -> str:
    parts = [bit for bit in bits if bit]
    return " · ".join(parts)


def render_credits_markdown(view: dict[str, Any]) -> str:
    accounts = [row for row in view.get("accounts") or [] if isinstance(row, dict)]
    pool = view.get("pool") or {}
    realms = view.get("credits_by_realm") or {}
    lines: list[str] = []

    realm_part = "（" + " · ".join(f"{k} {v}" for k, v in sorted(realms.items())) + "）" if realms else ""
    lines.append(f"**{len(accounts)} 个号 {view.get('total_credits', 0)} 分**" + realm_part)
    pool_bits = [f"池 {pool.get('healthy', 0)}/{pool.get('total', 0)} 可用"]
    if pool.get("cooling"):
        pool_bits.append(f"冷却 {pool['cooling']}")
    if pool.get("disabled"):
        pool_bits.append(f"停用 {pool['disabled']}")
    if pool.get("paused"):
        pool_bits.append(f"暂停 {pool['paused']}")
    stale = view.get("balance_stale_minutes")
    if isinstance(stale, int):
        pool_bits.append(f"余额 {stale} 分钟前刷新" if stale else "余额刚刷新")
    lines.append(_join_bits(pool_bits))

    billed = view.get("today_billed_credits")
    if billed is not None:
        lines.append(
            f"今日计费 {_format_credits(float(billed))} 分 / {view.get('today_billed_requests') or 0} 次"
            f" · 余额流水 -{_format_credits(_as_float(view.get('today_spend')))}"
            f" / +{_format_credits(_as_float(view.get('today_earn')))}"
        )

    expiring_rows = [row for row in accounts if _as_int(row.get("expiring_within_days")) > 0]
    if expiring_rows:
        expiring_rows.sort(key=lambda row: (-_as_int(row["expiring_within_days"]), row.get("nickname") or ""))
        lines.append("")
        lines.append(f"**{view.get('expiry_warn_days', 7)} 天内到期 {view.get('expiring_within_days', 0)} 分**")
        lines.append("")
        lines.append("| 账号 | 到期 | 分 |")
        lines.append("| --- | --- | --- |")
        for row in expiring_rows[:4]:
            buckets = [b for b in row.get("expiry_buckets") or [] if isinstance(b, dict)]
            when = _short_date(buckets[0].get("date")) if buckets else _short_date(row.get("earliest_expiry"))
            if len(buckets) > 1:
                when = f"{when} 起"
            lines.append(f"| {_clip(row.get('nickname'))} | {when or '-'} | {row.get('expiring_within_days')} |")
        if len(expiring_rows) > 4:
            rest = sum(_as_int(row.get("expiring_within_days")) for row in expiring_rows[4:])
            lines.append(f"| 另 {len(expiring_rows) - 4} 个号 | | {rest} |")

    low = [row for row in accounts if row.get("low")]
    if low:
        names = "、".join(f"{_clip(row.get('nickname'), 12)} {row.get('credits')}" for row in low[:4])
        more = f" 等 {len(low)} 个" if len(low) > 4 else ""
        lines.append("")
        lines.append(f"低余额（<{view.get('low_credit_threshold', 100)}）：{names}{more}")
    return "\n".join(lines).strip()


def render_usage_markdown(view: dict[str, Any]) -> str:
    lines: list[str] = []
    window = view.get("window") or "今日"
    head = f"**{window} {view.get('requests', 0)} 次 · {_format_credits(_as_float(view.get('credits')))} 分**"
    errors = _as_int(view.get("errors"))
    if errors:
        head += f"，失败 {errors} 次（{_as_float(view.get('error_rate_percent')):.2f}%）"
    lines.append(head)
    lines.append(
        _join_bits(
            [
                f"token {_format_tokens(_as_int(view.get('total_tokens')))}",
                f"缓存命中 {_as_float(view.get('cache_hit_rate_percent')):.1f}%",
                f"{_as_float(view.get('avg_tokens_per_second')):.1f} tok/s",
                f"平均 {_as_float(view.get('avg_latency_ms')) / 1000:.1f}s",
            ]
        )
    )

    models = [row for row in view.get("top_models") or [] if isinstance(row, dict) and row.get("credits")]
    if models:
        lines.append("")
        lines.append("| 模型 | 次数 | 分 |")
        lines.append("| --- | --- | --- |")
        for row in models[:3]:
            lines.append(
                f"| {_clip(row.get('model'), 22)} | {row.get('requests')} | {_format_credits(_as_float(row.get('credits')))} |"
            )

    accounts = [row for row in view.get("top_accounts") or [] if isinstance(row, dict) and row.get("credits")]
    if accounts:
        lines.append("")
        lines.append("主力账号：" + "、".join(
            f"{_clip(row.get('name'), 12)} {_format_credits(_as_float(row.get('credits')))} 分" for row in accounts[:3]
        ))

    peak = view.get("peak_hour") or {}
    if isinstance(peak, dict) and peak.get("t"):
        lines.append(_join_bits([f"峰值 {str(peak.get('t'))[-2:]} 点", f"{_format_credits(_as_float(peak.get('credits')))} 分"]))
    return "\n".join(lines).strip()


def render_health_markdown(view: dict[str, Any]) -> str:
    pool = view.get("pool") or {}
    lines: list[str] = []
    head = (
        f"**成功率 {_as_float(view.get('success_rate_percent')):.1f}%**"
        f"（{view.get('completed', 0)} 次完成，失败 {view.get('failed', 0)}，在途 {view.get('in_flight', 0)}）"
    )
    lines.append(head)
    bits = [f"池 {pool.get('healthy', 0)}/{pool.get('total', 0)} 可用"]
    if pool.get("cooling"):
        bits.append(f"冷却 {pool['cooling']}")
    if pool.get("disabled"):
        bits.append(f"停用 {pool['disabled']}")
    if pool.get("paused"):
        bits.append(f"暂停 {pool['paused']}")
    if pool.get("model_locks"):
        bits.append(f"模型锁 {pool['model_locks']}")
    if view.get("avg_duration_ms"):
        bits.append(f"平均 {_as_float(view.get('avg_duration_ms')) / 1000:.1f}s")
    lines.append(_join_bits(bits))

    proxies = [p for p in view.get("proxies") or [] if isinstance(p, dict)]
    if proxies:
        lines.append(
            "出口："
            + "、".join(
                f"{_clip(p.get('name'), 10)} {p.get('status') or '-'}"
                + (f" {p.get('latency_ms')}ms" if p.get("latency_ms") else "")
                for p in proxies
            )
        )

    failures = [f for f in view.get("recent_failures") or [] if isinstance(f, dict)]
    if failures:
        lines.append("")
        lines.append(f"近期失败 {len(failures)} 条：")
        for item in failures[:3]:
            lines.append(
                f"- {str(item.get('time'))[11:16]} {item.get('status')} "
                f"{_clip(item.get('outcome'), 18)}（{_clip(item.get('model'), 18)}）"
            )
        if len(failures) > 3:
            lines.append(f"- 其余 {len(failures) - 3} 条见面板")
    else:
        lines.append("近期无失败记录")
    return "\n".join(lines).strip()
