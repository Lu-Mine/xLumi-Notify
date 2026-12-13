"""Core service engine and background worker loop (monitor watchdog + durable delivery retry)."""

from __future__ import annotations

from datetime import timedelta
import json
import logging
import threading
from typing import Any

from .bot_chat import BotChatHandler, DingTalkCloudClient
from .bot_stream import DingTalkStreamRunner
from .card_callback import (
    build_card_callback_response,
    build_expanded_detail_text,
    parse_out_track_id,
    verify_card_callback_signature,
)
from .clock import Clock, SystemClock, format_iso_datetime
from .db import NotifyStore
from .dingtalk import (
    AppOToDingTalkSender,
    DingTalkSender,
    DingTalkTokenManager,
    SlidingWindowRateLimiter,
    create_sender,
    render_dingtalk_payload,
)
from .events import (
    authenticate_source,
    parse_dsm_alert,
    parse_newapi_alert,
    parse_unified_event,
    verify_newapi_signature,
)
from .github import parse_github_webhook, verify_github_signature
from .magpie import poll_magpie_usage
from .models import AppConfig, IngestResult, NormalizedEvent
from .monitor import evaluate_monitors, process_monitor_event
from .ops_probes import OpsProbeService
from .wb2api_ops import Wb2apiOps
from .wb2api_watch import poll_wb2api_alerts
from .run_view import (
    GitHubRunClient,
    find_repo_rule,
    render_run_detail_html,
    render_run_error_html,
    verify_run_token,
)


logger = logging.getLogger("xlumi_notify.worker")


class NotifyEngine:
    """Coordinates ingestion, SQLite persistence, monitor checks, and DingTalk deliveries."""

    def __init__(
        self,
        config: AppConfig,
        *,
        clock: Clock | None = None,
        sender: DingTalkSender | None = None,
        store: NotifyStore | None = None,
        run_client: GitHubRunClient | None = None,
    ) -> None:
        self.config = config
        self.clock: Clock = clock or SystemClock()
        self.store = store or NotifyStore(config.db_path)
        self.sender: DingTalkSender = sender or create_sender(config.dingtalk, self.clock)
        self.rate_limiter = SlidingWindowRateLimiter(config.dingtalk.max_per_minute, self.clock)
        self.run_client: GitHubRunClient = run_client or GitHubRunClient(
            app_id=config.github_app_id,
            private_key_path=config.github_app_private_key_path,
            installation_id=config.github_app_installation_id,
        )
        token_manager = (
            self.sender.token_manager
            if isinstance(self.sender, AppOToDingTalkSender)
            else DingTalkTokenManager(config.dingtalk, self.clock)
        )
        self.dingtalk_cloud = DingTalkCloudClient(
            config=config.dingtalk,
            clock=self.clock,
            token_manager=token_manager,
            tz_offset_hours=config.display_tz_offset_hours,
        )
        self.ops_probes = OpsProbeService(
            config=config,
            run_client=self.run_client,
        )
        self.wb2api_ops = Wb2apiOps(
            config=config,
            store=self.store,
            clock=self.clock,
        )
        self.bot_chat = BotChatHandler(
            config=config,
            get_status_fn=lambda limit: self.get_status_payload(limit=limit),
            cloud_client=self.dingtalk_cloud,
            ops_probes=self.ops_probes,
            wb2api_ops=self.wb2api_ops,
            store=self.store,
        )

        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._stream_runner: DingTalkStreamRunner | None = None
        if (
            config.dingtalk.mode == "app_oto"
            and config.dingtalk.app_key
            and config.dingtalk.app_secret
            and config.llm_base_url
            and config.llm_api_key
        ):
            self._stream_runner = DingTalkStreamRunner(
                api_base=config.dingtalk.api_base,
                client_id=config.dingtalk.app_key,
                client_secret=config.dingtalk.app_secret,
                on_bot_message=lambda payload: self.bot_chat.handle_stream_message(payload, background=True),
            )

        # Startup recovery & monitor registration (preserves live monitor state across restarts).
        recovered = self.store.recover_inflight_deliveries(self.clock.now())
        if recovered:
            logger.warning("Recovered %d in-flight deliveries after restart", recovered)
        self.store.sync_monitors(self.config.monitors, self.clock.now())
        for snapshot in self.store.list_running_chat_turns():
            thread = threading.Thread(
                target=self.bot_chat.resume_turn,
                args=(snapshot,),
                name=f"xlumi-chat-recovery-{str(snapshot['turn_id'])[:8]}",
                daemon=True,
            )
            thread.start()

    def close(self) -> None:
        self.stop_worker()
        self.store.close()

    def wake_worker(self) -> None:
        self._wake_event.set()

    def start_worker(self) -> None:
        if self._stream_runner is not None:
            self._stream_runner.start()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._run_loop,
            name="xlumi-notify-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def stop_worker(self, timeout: float = 5.0) -> None:
        if self._stream_runner is not None:
            self._stream_runner.stop()
        self._stop_event.set()
        self._wake_event.set()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)
        self._worker_thread = None

    def _run_loop(self) -> None:
        next_monitor_check = 0.0
        next_magpie_check = self.clock.monotonic() + self.config.magpie.poll_seconds
        next_wb2api_ops = self.clock.monotonic() + self.config.wb2api.ops_tick_seconds
        next_wb2api_watch = self.clock.monotonic() + self.config.wb2api.watch_seconds
        while not self._stop_event.is_set():
            try:
                mono = self.clock.monotonic()
                if mono >= next_monitor_check:
                    self.run_monitor_check()
                    next_monitor_check = mono + self.config.monitor_check_seconds
                if self.config.magpie.enabled and mono >= next_magpie_check:
                    self.run_magpie_check()
                    next_magpie_check = mono + self.config.magpie.poll_seconds
                if self.config.wb2api.enabled and mono >= next_wb2api_ops:
                    self.run_wb2api_ops_tick()
                    next_wb2api_ops = mono + self.config.wb2api.ops_tick_seconds
                if self.config.wb2api.enabled and mono >= next_wb2api_watch:
                    self.run_wb2api_watch()
                    next_wb2api_watch = mono + self.config.wb2api.watch_seconds
                self.drain_due_deliveries(max_batch=20)
            except Exception:
                logger.exception("Unhandled error in background worker tick")

            self._wake_event.wait(timeout=self.config.worker_poll_seconds)
            self._wake_event.clear()

    def handle_github_webhook(
        self,
        *,
        event_name: str,
        delivery_id: str | None,
        signature_header: str | None,
        raw_body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        if not verify_github_signature(self.config.github_webhook_secret, raw_body, signature_header):
            return (401, {"error": "invalid_signature"})

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return (400, {"error": "invalid_json"})
        if not isinstance(payload, dict):
            return (400, {"error": "invalid_json_object"})

        tag, event = parse_github_webhook(
            event_name=event_name,
            delivery_id=delivery_id,
            payload=payload,
            config=self.config,
            clock=self.clock,
        )
        if tag == "pong":
            return (200, {"status": "pong"})
        if event is None:
            reason = tag.split(":", 1)[1] if ":" in tag else tag
            return (200, {"status": "ignored", "reason": reason})

        rendered = render_dingtalk_payload(
            event,
            self.config.dingtalk,
            tz_offset_hours=self.config.display_tz_offset_hours,
            public_base_url=self.config.public_base_url,
            run_view_secret=self.config.github_webhook_secret,
        )
        result = self.store.record_event_and_enqueue(
            event,
            now=self.clock.now(),
            payload=rendered,
            max_attempts=self.config.max_delivery_attempts,
        )
        if result.status == "enqueued":
            self.wake_worker()
        return (
            200 if result.status == "duplicate" else 202,
            {
                "status": result.status,
                "event_id": result.event_id,
                "delivery_id": result.delivery_id,
                "reason": result.reason,
                "event_key": event.event_key,
            },
        )

    def handle_unified_event(
        self,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        source = authenticate_source(headers, self.config)
        event = parse_unified_event(payload, source, self.clock)
        result = self.ingest_normalized_event(event)
        http_status = 200 if result.status in ("duplicate", "suppressed") else 202
        return (
            http_status,
            {
                "status": result.status,
                "event_id": result.event_id,
                "delivery_id": result.delivery_id,
                "reason": result.reason,
                "monitor_state": result.monitor_state,
                "event_key": event.event_key,
            },
        )

    def handle_dsm_alert(
        self,
        *,
        headers: dict[str, str],
        payload: Any,
    ) -> tuple[int, dict[str, Any]]:
        """DSM 自定义 Webhook 的落点：不要求调用方按事件契约拼 body。"""
        source = authenticate_source(headers, self.config)
        event = parse_dsm_alert(payload, source, self.clock)
        result = self.ingest_normalized_event(event)
        http_status = 200 if result.status in ("duplicate", "suppressed") else 202
        return (
            http_status,
            {
                "status": result.status,
                "event_id": result.event_id,
                "delivery_id": result.delivery_id,
                "reason": result.reason,
                "event_key": event.event_key,
            },
        )

    def handle_newapi_alert(
        self,
        *,
        headers: dict[str, str],
        raw_body: bytes,
        source_id: str,
        payload: Any,
    ) -> tuple[int, dict[str, Any]]:
        """new-api 站点的额度提醒：按 path 里的 source 验签，不要求调用方拼事件契约。"""
        source = self.config.sources.get(source_id)
        if source is None:
            return 404, {"error": "unknown_source"}
        if source.webhook_secret:
            verify_newapi_signature(headers, raw_body, source)
        else:
            authed = authenticate_source(headers, self.config)
            if authed.source_id != source.source_id:
                raise AuthError("Token does not belong to this source")
        event = parse_newapi_alert(payload, source, self.clock)
        result = self.ingest_normalized_event(event)
        http_status = 200 if result.status in ("duplicate", "suppressed") else 202
        return (
            http_status,
            {
                "status": result.status,
                "event_id": result.event_id,
                "delivery_id": result.delivery_id,
                "reason": result.reason,
                "event_key": event.event_key,
            },
        )

    def handle_bot_callback(
        self,
        *,
        headers: dict[str, str],
        raw_body: bytes,
        background: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        """Handle DingTalk enterprise robot HTTP message callback."""
        return self.bot_chat.handle_callback(
            headers=headers,
            raw_body=raw_body,
            background=background,
        )

    def handle_card_callback(
        self,
        *,
        headers: dict[str, str],
        raw_body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        """Handle DingTalk interactive card HTTP callback (in-place detail toggle)."""
        secret = self.config.dingtalk.card_callback_secret
        if not secret:
            return (503, {"error": "card_callback_not_configured"})

        ts = headers.get("x-ddpaas-signature-timestamp")
        sig = headers.get("x-ddpaas-signature")
        if not verify_card_callback_signature(secret, ts, sig):
            return (401, {"error": "invalid_signature"})

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return (400, {"error": "invalid_json"})
        if not isinstance(payload, dict):
            return (400, {"error": "invalid_json_object"})

        out_track_id = str(payload.get("outTrackId") or "").strip()
        if not out_track_id:
            return (400, {"error": "missing_out_track_id"})

        parsed_track = parse_out_track_id(out_track_id)
        delivery_id = parsed_track[0] if parsed_track is not None else None
        event_id = parsed_track[1] if parsed_track is not None else None
        expanded = self.store.toggle_card_expanded(
            out_track_id,
            event_id=event_id,
            now=self.clock.now(),
        )
        expanded_detail = ""
        if expanded:
            event_row = self.store.get_event_by_id(event_id) if event_id is not None else None
            expanded_detail = build_expanded_detail_text(
                event_row,
                tz_offset_hours=self.config.display_tz_offset_hours,
            )

        base_card_params: dict[str, Any] | None = None
        if delivery_id is not None:
            delivery_payload = self.store.get_delivery_payload_by_id(delivery_id)
            if isinstance(delivery_payload, dict):
                card_block = delivery_payload.get("card")
                if isinstance(card_block, dict) and isinstance(card_block.get("cardParamMap"), dict):
                    base_card_params = card_block["cardParamMap"]
                elif isinstance(delivery_payload.get("cardParamMap"), dict):
                    base_card_params = delivery_payload["cardParamMap"]

        return (
            200,
            build_card_callback_response(
                card_template_id=self.config.dingtalk.card_template_id or "",
                out_track_id=out_track_id,
                expanded=expanded,
                expanded_detail=expanded_detail,
                base_card_params=base_card_params,
            ),
        )

    def ingest_normalized_event(self, event: NormalizedEvent) -> IngestResult:
        if event.monitor_id:
            result = process_monitor_event(self.store, event, self.config, self.clock)
        else:
            rendered = render_dingtalk_payload(
                event,
                self.config.dingtalk,
                tz_offset_hours=self.config.display_tz_offset_hours,
            )
            result = self.store.record_event_and_enqueue(
                event,
                now=self.clock.now(),
                payload=rendered,
                max_attempts=self.config.max_delivery_attempts,
            )
        if result.status == "enqueued":
            self.wake_worker()
        return result

    def run_monitor_check(self) -> list[IngestResult]:
        results = evaluate_monitors(self.store, self.config, self.clock)
        if any(r.status == "enqueued" for r in results):
            self.wake_worker()
        return results

    def run_magpie_check(self) -> IngestResult | None:
        """Poll gateway usage; only a verdict change produces an event."""
        event = poll_magpie_usage(self.store, self.config.magpie, self.clock)
        if event is None:
            return None
        return self.ingest_normalized_event(event)

    def run_wb2api_ops_tick(self) -> list[str]:
        """到期暂停自动恢复、到期阈值调度自动还原；失败只记日志，不打断主循环。"""
        try:
            return self.wb2api_ops.run_due()
        except Exception:  # noqa: BLE001
            logger.exception("wb2api ops tick failed")
            return []

    def run_wb2api_watch(self) -> list[IngestResult]:
        """主动告警：低余额 / 快过期 / 自动化部分失败 / 还原失败，同一结论只报一次。"""
        try:
            events = poll_wb2api_alerts(
                self.store,
                self.config.wb2api,
                self.wb2api_ops._client,  # noqa: SLF001 - 复用 ops 的面板客户端（同一个读缓存）
                self.clock,
                ops=self.wb2api_ops,
            )
        except Exception:  # noqa: BLE001
            logger.exception("wb2api watch failed")
            return []
        results: list[IngestResult] = []
        for event in events:
            results.append(self.ingest_normalized_event(event))
        if any(result.status == "enqueued" for result in results):
            self.wake_worker()
        return results

    def process_one_delivery(self) -> str | None:
        """Attempt to send the next due delivery. Returns resulting status or None if queue empty."""
        now = self.clock.now()
        record = self.store.claim_next_due_delivery(now)
        if record is None:
            return None

        wait_seconds = self.rate_limiter.try_acquire()
        if wait_seconds > 0:
            self.store.defer_delivery(
                record.id,
                next_attempt_at=now + timedelta(seconds=wait_seconds),
                now=now,
                reason=f"local rate limit pacing ({wait_seconds:.1f}s)",
            )
            return "deferred"

        payload = json.loads(record.payload_json)
        outcome = self.sender.send(payload, delivery_id=record.id, event_id=record.event_id)
        new_status = self.store.complete_delivery_attempt(
            record.id,
            outcome=outcome,
            now=self.clock.now(),
            retry_base_seconds=self.config.retry_base_seconds,
            retry_max_seconds=self.config.retry_max_seconds,
        )
        if not outcome.ok:
            logger.warning(
                "Delivery %s attempt failed (status=%s http=%s errcode=%s retryable=%s): %s",
                record.id,
                new_status,
                outcome.http_status,
                outcome.errcode,
                outcome.retryable,
                outcome.errmsg,
            )
        return new_status

    def drain_due_deliveries(self, *, max_batch: int = 50) -> list[str]:
        statuses: list[str] = []
        for _ in range(max_batch):
            res = self.process_one_delivery()
            if res is None:
                break
            statuses.append(res)
            if res == "deferred":
                break
        return statuses

    def get_health_payload(self) -> dict[str, Any]:
        summary = self.store.get_health_summary()
        return {
            "ok": True,
            "now": format_iso_datetime(self.clock.now()),
            "dingtalk_mode": self.config.dingtalk.mode,
            **summary,
        }

    def get_status_payload(self, *, limit: int = 20) -> dict[str, Any]:
        return {
            "now": format_iso_datetime(self.clock.now()),
            "dingtalk_mode": self.config.dingtalk.mode,
            "summary": self.store.get_health_summary(),
            "monitors": self.store.list_monitors(),
            "recent_events": self.store.list_events(limit=limit),
            "recent_deliveries": self.store.list_deliveries(limit=limit),
        }

    def render_mobile_run_page(self, token: str) -> tuple[int, str]:
        """Verify signed token and render mobile-friendly GitHub Actions run detail HTML."""
        verified = verify_run_token(self.config.github_webhook_secret, token)
        if verified is None:
            return (404, render_run_error_html("链接无效", "运行记录链接签名无效或已损坏。"))
        repo, run_id, attempt = verified
        rule = find_repo_rule(repo, self.config)
        if rule is None:
            return (404, render_run_error_html("仓库未配置", "该仓库不在允许查看的白名单中。"))

        fallback_url = f"https://github.com/{repo}/actions/runs/{run_id}"
        if not self.run_client.is_configured:
            return (
                503,
                render_run_error_html(
                    "运行详情未启用",
                    "服务端尚未配置 GitHub App 私钥，暂无法拉取步骤明细。",
                    fallback_url=fallback_url,
                ),
            )
        try:
            detail = self.run_client.fetch_run_detail(repo, run_id, attempt)
        except Exception as exc:
            logger.warning("Failed to fetch GitHub Actions run %s#%s: %s", repo, run_id, exc)
            return (
                502,
                render_run_error_html(
                    "拉取运行记录失败",
                    "暂时无法从 GitHub 获取该次部署的步骤明细，请稍后重试或直接打开原页。",
                    fallback_url=fallback_url,
                ),
            )
        return (
            200,
            render_run_detail_html(
                detail,
                rule=rule,
                tz_offset_hours=self.config.display_tz_offset_hours,
            ),
        )
