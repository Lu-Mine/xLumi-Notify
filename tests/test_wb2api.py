"""Tests for the wb2api panel client (credits / usage / health views)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest
import urllib.error
from typing import Any

from xlumi_notify.models import Wb2apiConfig
from xlumi_notify.wb2api import Wb2apiError, Wb2apiPanelClient

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=TZ)

OVERVIEW = {
    "version": "2026.12.7.455",
    "uptime_sec": 7200,
    "total": 3,
    "healthy": 2,
    "cooling": 1,
    "disabled": 0,
    "paused": 0,
    "in_flight_full": False,
    "model_locks": [],
    "balance_refreshed_at": "2026-12-08T04:37:57+08:00",
    "proxy_pool": {
        "proxies": [
            {
                "name": "Lightcone ECS",
                "status": "healthy",
                "enabled": True,
                "latency_ms": 174,
                "bound_count": 2,
            },
            {
                "name": "mihomo-gateway",
                "status": "unhealthy",
                "enabled": True,
                "latency_ms": 0,
                "bound_count": 1,
                "last_error": "dial tcp timeout",
            },
        ]
    },
    "accounts": [
        {
            "uid": "u-1",
            "nickname": "lu-mine",
            "realm": "global",
            "credits": 40,
            "credits_expiry_buckets": [
                {"date": "2026-12-10", "remain": 40},
                {"date": "2027-01-03", "remain": 0},
            ],
            "credits_earliest_expiry": "2026-12-10T09:00:00+08:00",
            "auth_state": "ok",
            "cooling": False,
            "disabled": False,
            "last_success": "2026-12-08T11:58:00+08:00",
        },
        {
            "uid": "u-2",
            "nickname": "second",
            "realm": "cn",
            "credits": 800,
            "credits_expiry_buckets": [{"date": "2027-02-01", "remain": 800}],
            "auth_state": "ok",
            "cooling": False,
            "disabled": False,
        },
        {
            "uid": "u-3",
            "nickname": "third",
            "realm": "cn",
            "credits": 210,
            "credits_expiry_buckets": [],
            "auth_state": "ok",
            "cooling": True,
            "disabled": False,
        },
    ],
}

CREDIT_HISTORY = {
    "limit": 1000,
    "entries": [
        {"time": "2026-12-08T04:37:55+08:00", "uid": "u-1", "delta": -2, "before": 694, "after": 692},
        {"time": "2026-12-08T01:00:00+08:00", "uid": "u-3", "delta": -12.5, "before": 222, "after": 210},
        {"time": "2026-12-08T09:12:00+08:00", "uid": "u-2", "delta": 30, "before": 770, "after": 800},
        # 昨天的流水不能计入今日
        {"time": "2026-12-07T23:30:00+08:00", "uid": "u-1", "delta": -5, "before": 699, "after": 694},
    ],
}

USAGE = {
    "totals": {
        "requests": 100,
        "errors": 4,
        "prompt_tokens": 1_900_000,
        "completion_tokens": 100_000,
        "total_tokens": 2_000_000,
        "cache_hit_tokens": 1_900_000,
        "cache_miss_tokens": 100_000,
        "avg_latency_ms": 5590.8,
        "avg_tokens_per_second": 228.16,
        "credits": 55.5,
        "credits_per_1m_tokens": 2.6068,
        "cache_hit_rate": 95.6,
    },
    "by_realm": [{"key": "cn", "requests": 90, "credits": 50.5, "cache_hit_rate": 95.0}],
    "credit_by_model": [
        {"key": "cn:model-alpha", "requests": 94, "credits": 48.0, "cache_hit_rate": 96.0},
        {"key": "global:kimi-k3.1-pro", "requests": 6, "credits": 7.5, "cache_hit_rate": 80.0},
    ],
    "credit_by_account": [
        {"key": "u-2", "nickname": "second", "requests": 70, "credits": 40.0},
        {"key": "u-1", "nickname": "lu-mine", "requests": 30, "credits": 15.5},
    ],
    "series": [
        {"t": "2026-12-08T08", "requests": 10, "credits": 4.0, "errors": 0},
        {"t": "2026-12-08T09", "requests": 20, "credits": 9.0, "errors": 1},
        {"t": "2026-12-08T10", "requests": 30, "credits": 21.5, "errors": 2},
        {"t": "2026-12-08T11", "requests": 40, "credits": 21.0, "errors": 1},
    ],
}

REQUEST_METRICS = {
    "started_at": "2026-12-07T05:04:45+08:00",
    "completed": 3243,
    "in_flight": 1,
    "succeeded": 3241,
    "failed": 2,
    "success_rate": 99.9,
    "avg_duration_ms": 4786.5,
    "recent": [
        {
            "time": "2026-12-08T11:59:00+08:00",
            "path": "/v1/chat/completions",
            "status": 500,
            "model_eff": "cn:model-alpha",
            "account": "second(u-2)",
            "outcome": "upstream_error",
            "duration_ms": 1200,
            "ok": False,
        },
        {
            "time": "2026-12-08T11:58:00+08:00",
            "path": "/v1/chat/completions",
            "status": 200,
            "model_eff": "cn:model-alpha",
            "account": "lu-mine(u-1)",
            "outcome": "success",
            "duration_ms": 4600,
            "ok": True,
        },
    ],
}


class _FakePanel:
    """Path -> payload map plus the URLs it was asked for."""

    def __init__(self, payloads: dict[str, Any]) -> None:
        self.payloads = payloads
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float, headers: dict[str, str]) -> Any:
        self.urls.append(url)
        for path, body in self.payloads.items():
            if url.split("?")[0].endswith(path):
                return json.loads(json.dumps(body))
        raise AssertionError(f"unexpected panel path: {url}")

    def query(self, url: str) -> str:
        return url.split("?")[1] if "?" in url else ""


def _client(payloads: dict[str, Any] | None = None, **cfg_overrides: Any) -> tuple[Wb2apiPanelClient, _FakePanel]:
    fake = _FakePanel(
        payloads
        if payloads is not None
        else {
            "/panel/api/overview": OVERVIEW,
            "/panel/api/credit_history": CREDIT_HISTORY,
            "/panel/api/usage": USAGE,
            "/panel/api/request_metrics": REQUEST_METRICS,
        }
    )
    config = Wb2apiConfig(
        base_url="http://127.0.0.1:8318",
        api_key="test-key",
        timeout_seconds=5.0,
        **cfg_overrides,
    )
    client = Wb2apiPanelClient(config, http_get=fake, now_fn=lambda: NOW, monotonic_fn=lambda: 0.0)
    return client, fake


class TestWb2apiCredits(unittest.TestCase):
    def test_credits_view_aggregates_balance_expiry_and_today_flow(self) -> None:
        client, fake = _client()
        view = client.credits()

        self.assertEqual(view["total_credits"], 1050)
        self.assertEqual(view["credits_by_realm"], {"global": 40, "cn": 1010})
        self.assertEqual(view["today_spend"], 14.5)
        self.assertEqual(view["today_earn"], 30.0)
        self.assertEqual(view["expiring_within_days"], 40)
        self.assertEqual(view["low_accounts"], ["lu-mine"])
        self.assertEqual(view["pool"]["healthy"], 2)
        self.assertEqual(view["pool"]["cooling"], 1)
        self.assertEqual(view["balance_stale_minutes"], 442)
        self.assertEqual([row["nickname"] for row in view["accounts"]], ["lu-mine", "third", "second"])
        self.assertTrue(view["accounts"][0]["low"])
        self.assertEqual(view["today_billed_credits"], 55.5)
        self.assertEqual(view["today_billed_requests"], 100)
        self.assertIn("今日网关计费 55.5 积分（100 次请求）", view["summary"])
        self.assertIn("余额流水 -14.5 / +30", view["summary"])
        self.assertIn("7 天内到期 40", view["summary"])
        # 一次 credits 查询打三次面板：overview + 今日流水 + 今日用量
        history_urls = [u for u in fake.urls if "credit_history" in u]
        self.assertEqual(len(history_urls), 1)
        self.assertIn("limit=1000", fake.query(history_urls[0]))
        self.assertEqual(len([u for u in fake.urls if u.split("?")[0].endswith("/panel/api/usage")]), 1)

    def test_credits_survive_usage_endpoint_failure(self) -> None:
        def http_get(url: str, timeout: float, headers: dict[str, str]) -> Any:
            if url.split("?")[0].endswith("/panel/api/usage"):
                raise urllib.error.URLError("usage endpoint down")
            if url.split("?")[0].endswith("/panel/api/credit_history"):
                return json.loads(json.dumps(CREDIT_HISTORY))
            return json.loads(json.dumps(OVERVIEW))

        client = Wb2apiPanelClient(
            Wb2apiConfig(base_url="http://127.0.0.1:8318", api_key="k"),
            http_get=http_get,
            now_fn=lambda: NOW,
            monotonic_fn=lambda: 0.0,
        )
        view = client.credits()
        self.assertIsNone(view["today_billed_credits"])
        self.assertEqual(view["total_credits"], 1050)
        self.assertIn("余额流水 -14.5 / +30", view["summary"])

    def test_credits_view_can_focus_one_account(self) -> None:
        client, _ = _client()
        view = client.credits(account="SEC")
        self.assertEqual(len(view["accounts"]), 1)
        self.assertEqual(view["accounts"][0]["nickname"], "second")
        self.assertEqual(view["accounts"][0]["today_earn"], 30.0)

        by_uid = client.credits(account="u-3")
        self.assertEqual(by_uid["accounts"][0]["nickname"], "third")
        self.assertTrue(by_uid["accounts"][0]["cooling"])

    def test_low_credit_threshold_is_configurable(self) -> None:
        client, _ = _client(low_credit_threshold=500)
        view = client.credits()
        self.assertEqual(view["low_accounts"], ["lu-mine", "third"])

    def test_expiry_warning_window_is_configurable(self) -> None:
        client, _ = _client(expiry_warn_days=30)
        view = client.credits()
        self.assertEqual(view["expiring_within_days"], 40)
        self.assertEqual(view["expiry_warn_days"], 30)
        # 30 天窗口下 2027-02-01 的 800 分还没到期，保持不计入
        self.assertEqual(view["total_credits"], 1050)


class TestWb2apiUsage(unittest.TestCase):
    def test_default_window_is_today_in_local_time(self) -> None:
        client, fake = _client()
        view = client.usage()

        self.assertEqual(view["window"], "今日")
        query = fake.query(fake.urls[0])
        self.assertIn("from=", query)
        self.assertIn("to=", query)
        from_ts = int(query.split("from=")[1].split("&")[0])
        to_ts = int(query.split("to=")[1])
        self.assertEqual(from_ts, int(datetime(2026, 12, 8, 0, 0, tzinfo=TZ).timestamp()))
        self.assertEqual(to_ts, int(NOW.timestamp()))

    def test_usage_view_reports_totals_and_breakdowns(self) -> None:
        client, _ = _client()
        view = client.usage()

        self.assertEqual(view["requests"], 100)
        self.assertEqual(view["errors"], 4)
        self.assertEqual(view["error_rate_percent"], 4.0)
        self.assertEqual(view["credits"], 55.5)
        self.assertEqual(view["cache_hit_rate_percent"], 95.6)
        self.assertEqual(view["avg_latency_ms"], 5591)
        self.assertEqual(view["top_models"][0]["model"], "cn:model-alpha")
        self.assertEqual(view["top_accounts"][0]["name"], "second")
        self.assertEqual(view["peak_hour"]["t"], "2026-12-08T10")
        self.assertEqual(len(view["recent_hours"]), 4)
        self.assertIn("今日 100 次请求", view["summary"])
        self.assertIn("失败 4 次（4.0%）", view["summary"])

    def test_usage_hours_switches_to_rolling_window(self) -> None:
        client, fake = _client()
        view = client.usage(hours=72)
        self.assertEqual(view["window"], "近 72 小时")
        self.assertEqual(fake.query(fake.urls[0]), "hours=72")


class TestWb2apiHealth(unittest.TestCase):
    def test_health_view_surfaces_failures_and_proxy_state(self) -> None:
        client, _ = _client()
        view = client.health()

        self.assertEqual(view["success_rate_percent"], 99.9)
        self.assertEqual(view["failed"], 2)
        self.assertEqual(view["pool"]["cooling"], 1)
        self.assertEqual(len(view["recent_failures"]), 1)
        self.assertEqual(view["recent_failures"][0]["status"], 500)
        self.assertEqual(view["recent_failures"][0]["outcome"], "upstream_error")
        unhealthy = [p for p in view["proxies"] if p["status"] != "healthy"]
        self.assertEqual([p["name"] for p in unhealthy], ["mihomo-gateway"])
        self.assertIn("mihomo-gateway（unhealthy）", view["summary"])


class TestWb2apiQueryRouter(unittest.TestCase):
    def test_unconfigured_client_returns_reason_instead_of_raising(self) -> None:
        client = Wb2apiPanelClient(Wb2apiConfig())
        result = client.query(scope="credits")
        self.assertEqual(result["error"], "wb2api_not_configured")
        self.assertIn("WB2API_API_KEY", result["message"])

    def test_unknown_scope_is_rejected(self) -> None:
        client, _ = _client()
        result = client.query(scope="everything")
        self.assertEqual(result["error"], "invalid_scope")

    def test_auth_failure_degrades_to_error_payload(self) -> None:
        def boom(url: str, timeout: float, headers: dict[str, str]) -> Any:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)  # type: ignore[arg-type]

        client = Wb2apiPanelClient(
            Wb2apiConfig(base_url="http://127.0.0.1:8318", api_key="wrong"),
            http_get=boom,
            now_fn=lambda: NOW,
        )
        result = client.query(scope="credits")
        self.assertEqual(result["error"], "wb2api_unavailable")
        self.assertIn("鉴权失败", result["message"])

    def test_unreachable_panel_degrades_to_error_payload(self) -> None:
        def boom(url: str, timeout: float, headers: dict[str, str]) -> Any:
            raise urllib.error.URLError("connection refused")

        client = Wb2apiPanelClient(
            Wb2apiConfig(base_url="http://127.0.0.1:8318", api_key="k"),
            http_get=boom,
            now_fn=lambda: NOW,
        )
        result = client.query(scope="health")
        self.assertEqual(result["error"], "wb2api_unavailable")
        self.assertIn("面板不可达", result["message"])

    def test_panel_bodies_are_cached_briefly(self) -> None:
        client, fake = _client()
        client.query(scope="credits")
        client.query(scope="credits")
        overview_calls = [u for u in fake.urls if u.endswith("/panel/api/overview")]
        self.assertEqual(len(overview_calls), 1)


class TestWb2apiMarkdown(unittest.TestCase):
    def test_credits_markdown_is_compact_and_mobile_safe(self) -> None:
        client, _ = _client()
        view = client.credits()
        markdown = view["markdown"]
        self.assertIn("**3 个号 1050 分**", markdown)
        self.assertIn("| 账号 | 到期 | 分 |", markdown)
        self.assertIn("lu-mine", markdown)
        self.assertIn("低余额（<100）", markdown)
        for line in markdown.splitlines():
            self.assertEqual(line, line.rstrip(), "行尾不该有空格")
            if line.startswith("|"):
                self.assertLessEqual(line.count("|"), 4, "表格最多 3 列")
        self.assertFalse(markdown.startswith("\n"))
        self.assertFalse(markdown.endswith("\n"))

    def test_usage_markdown_reports_totals_and_models(self) -> None:
        client, _ = _client()
        markdown = client.usage()["markdown"]
        self.assertIn("**今日 100 次 · 55.5 分**", markdown)
        self.assertIn("失败 4 次（4.00%）", markdown)
        self.assertIn("| 模型 | 次数 | 分 |", markdown)
        self.assertIn("model-alpha", markdown)
        self.assertIn("主力账号：second", markdown)

    def test_health_markdown_reports_proxy_state(self) -> None:
        client, _ = _client()
        markdown = client.health()["markdown"]
        self.assertIn("**成功率 99.9%**", markdown)
        self.assertIn("出口：", markdown)
        self.assertIn("近期失败 1 条", markdown)


class TestWb2apiWritePrimitives(unittest.TestCase):
    def _client(self, *, post_result: Any = None) -> tuple[Wb2apiPanelClient, list[tuple[str, Any]]]:
        posted: list[tuple[str, Any]] = []
        config = {"pool": {"prefer_expiring": False, "reserve_credits": 10}, "api_key": "panel-secret"}

        def http_get(url: str, timeout: float, headers: dict[str, str]) -> Any:
            return {"ok": True, "config": json.loads(json.dumps(config))}

        def http_post(url: str, timeout: float, headers: dict[str, str], body: Any) -> Any:
            posted.append((url, body))
            return post_result if post_result is not None else {"ok": True, "restart_required": []}

        client = Wb2apiPanelClient(
            Wb2apiConfig(base_url="http://127.0.0.1:8318", api_key="k"),
            http_get=http_get,
            http_post=http_post,
            now_fn=lambda: NOW,
        )
        return client, posted

    def test_patch_writes_only_allowlisted_keys_and_never_returns_secret(self) -> None:
        client, posted = self._client()
        result = client.patch_pool_config(
            {"prefer_expiring": True, "account_priority.u-1": 1},
            allowed={"prefer_expiring", "account_priority.*"},
        )
        self.assertTrue(result["ok"])
        self.assertNotIn("api_key", result)
        body = posted[0][1]
        self.assertTrue(body["pool"]["prefer_expiring"])
        self.assertEqual(body["pool"]["account_priority"], {"u-1": 1})
        # 面板 secret 原样回写，但不出现在返回给机器人的结果里
        self.assertEqual(body["api_key"], "panel-secret")

    def test_patch_rejects_keys_outside_allowlist(self) -> None:
        client, posted = self._client()
        with self.assertRaises(Wb2apiError):
            client.patch_pool_config({"reserve_credits": 0}, allowed={"prefer_expiring"})
        self.assertEqual(posted, [])

    def test_patch_supports_removing_a_key(self) -> None:
        client, posted = self._client()
        client.patch_pool_config({"account_priority.u-1": None}, allowed={"account_priority.*"})
        self.assertNotIn("u-1", posted[0][1]["pool"].get("account_priority") or {})

    def test_batch_busy_maps_to_retryable_error(self) -> None:
        import io
        import urllib.error

        def http_post(url: str, timeout: float, headers: dict[str, str], body: Any) -> Any:
            raise urllib.error.HTTPError(
                url,
                409,
                "Conflict",
                None,
                io.BytesIO(b'{"error":"already running"}'),
            )

        client = Wb2apiPanelClient(
            Wb2apiConfig(base_url="http://127.0.0.1:8318", api_key="k"),
            http_get=lambda url, timeout, headers: {},
            http_post=http_post,
        )
        with self.assertRaises(Wb2apiError) as ctx:
            client.checkin_all()
        self.assertTrue(ctx.exception.busy)
        self.assertEqual(ctx.exception.status, 409)


class TestWb2apiCreditsLight(unittest.TestCase):
    def test_account_filter_with_unknown_name_returns_no_rows(self) -> None:
        client, _ = _client()
        view = client.credits(account="nobody")
        self.assertEqual(view["accounts"], [])
        self.assertEqual(view["total_credits"], 0)


if __name__ == "__main__":
    unittest.main()
