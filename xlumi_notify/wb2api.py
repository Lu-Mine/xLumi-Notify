"""WorkBuddy2API（wb2api）面板只读查询：账号积分、到期批次、用量与网关健康。

只调面板的只读 GET，鉴权就是网关自己的 ``api_key``（``Authorization: Bearer``）：
``overview`` / ``credit_history`` / ``usage`` / ``request_metrics``。所有会改变上游
状态的接口（签到、任务领取、余额刷新、重启）一律不碰。

面板返回的是原始结构（每个账号一条、每个请求一条），这里折成三份视图：

- ``credits``：池总量 + 每号余额与到期批次 + 今日流水（消耗/入账/净变化）；
- ``usage``：一个窗口内的请求、token、缓存命中、耗时与按模型/账号的积分分摊；
- ``health``：请求成功率、近期失败、账号池与代理出口状态。

每份视图都带一句 ``summary``，数字由代码算好，模型只负责转述与解释，避免它把
12000 积分说成 1200。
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

LEDGER_MAX_ENTRIES = 1000
MAX_ACCOUNT_ROWS = 20
MAX_BREAKDOWN_ROWS = 5
CACHE_TTL_SECONDS = 15.0


class Wb2apiError(RuntimeError):
    """面板不可达、鉴权失败或返回体不是预期结构。"""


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


def _default_http_get(url: str, timeout: float, headers: dict[str, str]) -> Any:
    request = urllib.request.Request(url, method="GET", headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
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
        monotonic_fn: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._config = config
        self._tz = timezone(timedelta(hours=tz_offset_hours))
        self._http_get = http_get or _default_http_get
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
            if exc.code == 401:
                raise Wb2apiError("面板鉴权失败：WB2API_API_KEY 与面板 api_key 不一致（401）") from exc
            raise Wb2apiError(f"面板接口 {path} 返回 HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise Wb2apiError(f"面板不可达（{path}）：{type(exc).__name__}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise Wb2apiError(f"面板接口 {path} 返回的不是 JSON") from exc

        self._cache[url] = _CachedBody(at=now, body=body)
        return body

    def _now(self) -> datetime:
        if self._now_fn is not None:
            return self._now_fn()
        return datetime.now(self._tz)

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

        return {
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

        return {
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

        return {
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
