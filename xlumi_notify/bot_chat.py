"""DingTalk enterprise robot HTTP callback & conversational tool-calling agent."""

from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .models import AppConfig
from .projects import parse_project_register, parse_project_touch

logger = logging.getLogger(__name__)

BOT_SYSTEM_PROMPT = (
    "你是 Lumi，运行在主人个人 ECS 上的运维与项目进度助手，通过钉钉单聊服务。"
    "回答要直接、简洁、用简体中文，不写客套话和免责声明。"
    "涉及服务健康、备份、ETScaper 心跳、近期部署或项目清单/进度时，必须先调用工具获取真实数据，禁止编造状态。"
    "需要写回项目进度或修改项目状态时，直接调用对应工具并简述结果。"
)

BOT_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_notify_status",
            "description": "查询 xLumi Notify 实时运维状态，包括监控健康状态（Windows 备份、ETScaper 心跳等）、最近部署/告警事件与投递情况。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "返回最近事件和投递条数（1-30，默认 10）",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_projects",
            "description": "查询已注册的项目清单及各自类别（工作/学习/生活）、A/B 事实源模式、状态（active/paused/done/archived）和最新进度备注。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["工作", "学习", "生活"],
                        "description": "可选，按分类筛选",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["active", "paused", "done", "archived"],
                        "description": "可选，按状态筛选",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_project_progress",
            "description": "更新已有项目的进度备注或状态（active/paused/done/archived）。",
            "parameters": {
                "type": "object",
                "required": ["project_id"],
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "项目唯一标识，例如 etscaper、polumix、xlumi-notify",
                    },
                    "note": {
                        "type": "string",
                        "description": "最新进度备注",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["active", "paused", "done", "archived"],
                        "description": "可选，更新项目状态",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_or_update_project",
            "description": "按 project_id 幂等注册新项目或更新已有项目元信息。",
            "parameters": {
                "type": "object",
                "required": ["project_id", "name", "category", "truth_mode"],
                "properties": {
                    "project_id": {"type": "string"},
                    "name": {"type": "string"},
                    "category": {"type": "string", "enum": ["工作", "学习", "生活"]},
                    "truth_mode": {"type": "string", "enum": ["A", "B"]},
                    "status": {"type": "string", "enum": ["active", "paused", "done", "archived"]},
                    "path": {"type": "string"},
                    "todo_prefix": {"type": "string"},
                    "note": {"type": "string"},
                },
            },
        },
    },
]


def compute_bot_callback_signature(app_secret: str, timestamp: str) -> str:
    """Compute DingTalk robot HTTP callback signature: Base64(HMAC-SHA256(secret, timestamp + '\\n' + secret))."""
    string_to_sign = f"{timestamp}\n{app_secret}".encode("utf-8")
    digest = hmac.new(app_secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def verify_bot_callback_signature(
    app_secret: str | None,
    timestamp: str | None,
    sign: str | None,
    *,
    now_ms: int | None = None,
    max_skew_ms: int = 3600_000,
) -> bool:
    """Verify DingTalk robot callback timestamp and HMAC-SHA256 sign header."""
    if not app_secret or not timestamp or not sign:
        return False
    ts_str = timestamp.strip()
    try:
        ts_val = int(ts_str)
    except ValueError:
        return False
    current_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if abs(current_ms - ts_val) > max_skew_ms:
        return False
    expected = compute_bot_callback_signature(app_secret, ts_str)
    return hmac.compare_digest(expected, sign.strip())


def extract_user_text(payload: dict[str, Any]) -> str:
    """Extract plain text from DingTalk robot callback payload."""
    msgtype = str(payload.get("msgtype") or "").strip().lower()
    if msgtype == "text":
        text_obj = payload.get("text")
        if isinstance(text_obj, dict):
            return str(text_obj.get("content") or "").strip()
    elif msgtype == "richText":
        content = payload.get("content")
        if isinstance(content, dict) and isinstance(content.get("richText"), list):
            parts = [str(item.get("text") or "") for item in content["richText"] if isinstance(item, dict)]
            return "".join(parts).strip()
    return ""


def send_session_webhook_reply(
    session_webhook: str,
    reply_text: str,
    *,
    title: str = "Lumi 回复",
    timeout_seconds: float = 10.0,
) -> tuple[int, str]:
    """POST markdown reply to DingTalk sessionWebhook."""
    if not session_webhook.startswith("https://oapi.dingtalk.com/"):
        raise ValueError("Refusing to post reply to non-DingTalk sessionWebhook URL")
    body = {
        "msgtype": "markdown",
        "markdown": {
            "title": title[:60],
            "text": reply_text[:4000],
        },
    }
    req = urllib.request.Request(
        session_webhook,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        return (int(resp.status), resp.read().decode("utf-8", errors="replace"))


class OpenAIChatClient:
    """Minimal stdlib OpenAI-compatible Chat Completions client with tool calling."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_seconds: float = 45.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.3,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))


class BotChatHandler:
    """Handles DingTalk robot private chat callbacks with tool-calling against NotifyEngine."""

    def __init__(
        self,
        *,
        config: AppConfig,
        get_status_fn: Callable[[int], dict[str, Any]],
        list_projects_fn: Callable[[str | None, str | None], list[dict[str, Any]]],
        upsert_project_fn: Callable[[dict[str, Any]], dict[str, Any]],
        touch_project_fn: Callable[[str, str | None, str | None], dict[str, Any] | None],
        llm_client: OpenAIChatClient | None = None,
        reply_fn: Callable[[str, str], tuple[int, str]] | None = None,
        max_history_messages: int = 20,
        session_ttl_seconds: float = 1800.0,
    ) -> None:
        self.config = config
        self._get_status = get_status_fn
        self._list_projects = list_projects_fn
        self._upsert_project = upsert_project_fn
        self._touch_project = touch_project_fn
        self._llm = llm_client or OpenAIChatClient(
            base_url=config.llm_base_url,
            api_key=config.llm_api_key,
            model=config.llm_model,
            timeout_seconds=config.bot_chat_timeout_seconds,
        )
        self._reply_fn = reply_fn or (lambda url, text: send_session_webhook_reply(url, text))
        self._max_history_messages = max_history_messages
        self._session_ttl_seconds = session_ttl_seconds
        self._lock = threading.Lock()
        self._seen_msg_ids: collections.deque[str] = collections.deque(maxlen=256)
        self._sessions: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def _is_duplicate_msg(self, msg_id: str) -> bool:
        if not msg_id:
            return False
        with self._lock:
            if msg_id in self._seen_msg_ids:
                return True
            self._seen_msg_ids.append(msg_id)
            return False

    def _get_history(self, user_id: str) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            entry = self._sessions.get(user_id)
            if entry is None:
                return []
            ts, msgs = entry
            if now - ts > self._session_ttl_seconds:
                self._sessions.pop(user_id, None)
                return []
            return list(msgs)

    def _save_history(self, user_id: str, messages: list[dict[str, Any]]) -> None:
        trimmed = messages[-self._max_history_messages :]
        with self._lock:
            self._sessions[user_id] = (time.monotonic(), trimmed)

    def _clear_history(self, user_id: str) -> None:
        with self._lock:
            self._sessions.pop(user_id, None)

    def _execute_tool(self, name: str, raw_args: str) -> dict[str, Any]:
        try:
            args = json.loads(raw_args) if raw_args and raw_args.strip() else {}
            if not isinstance(args, dict):
                args = {}
        except json.JSONDecodeError:
            return {"error": "invalid_tool_arguments"}

        try:
            if name == "get_notify_status":
                limit = max(1, min(30, int(args.get("limit", 10))))
                return self._get_status(limit)
            if name == "list_projects":
                cat = str(args.get("category") or "").strip() or None
                st = str(args.get("status") or "").strip() or None
                items = self._list_projects(cat, st)
                return {"count": len(items), "projects": items}
            if name == "update_project_progress":
                pid = str(args.get("project_id") or "").strip()
                parsed = parse_project_touch(args)
                updated = self._touch_project(pid, parsed["note"], parsed["status"])
                if updated is None:
                    return {"error": f"project_not_found: {pid}"}
                return {"ok": True, "project": updated}
            if name == "create_or_update_project":
                parsed = parse_project_register(args)
                project = self._upsert_project(parsed)
                return {"ok": True, "project": project}
            return {"error": f"unknown_tool: {name}"}
        except Exception as exc:
            return {"error": str(exc)}

    def generate_reply(self, user_id: str, user_text: str) -> str:
        """Run multi-step tool-calling chat completion and return assistant reply."""
        cleaned = user_text.strip()
        if cleaned in ("/reset", "/clear", "清空对话", "重置对话"):
            self._clear_history(user_id)
            return "已清空当前对话上下文。"

        if not self._llm.is_configured:
            return "对话模型尚未配置（请在服务端 .env 配置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）。"

        history = self._get_history(user_id)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": BOT_SYSTEM_PROMPT},
            *history,
            {"role": "user", "content": cleaned},
        ]

        reply_text = ""
        for _ in range(4):
            try:
                resp = self._llm.complete(messages, tools=BOT_TOOL_DEFINITIONS)
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
                logger.warning("Bot LLM HTTP %s: %s", exc.code, err_body)
                return f"调用模型失败（HTTP {exc.code}），请稍后重试。"
            except Exception as exc:
                logger.warning("Bot LLM call failed: %s", exc)
                return f"调用模型异常：{str(exc)[:160]}"

            choices = resp.get("choices") or []
            if not choices:
                return "模型未返回有效内容。"
            msg = choices[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []

            if not tool_calls:
                reply_text = str(msg.get("content") or "").strip() or "（无文本回复）"
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "")
                fn_args = str(fn.get("arguments") or "{}")
                result = self._execute_tool(fn_name, fn_args)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or fn_name),
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
        else:
            reply_text = "工具调用轮次过多，请把问题拆分后再试。"

        new_history = [*history, {"role": "user", "content": cleaned}, {"role": "assistant", "content": reply_text}]
        self._save_history(user_id, new_history)
        return reply_text

    def handle_stream_message(
        self,
        payload: dict[str, Any],
        *,
        background: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        """Handle a parsed DingTalk Stream bot message payload."""
        sender_staff_id = str(payload.get("senderStaffId") or "").strip()
        allowed = set(self.config.dingtalk.oto_user_ids)
        if allowed and sender_staff_id not in allowed:
            return (403, {"error": "sender_not_allowed"})

        msg_id = str(payload.get("msgId") or "").strip()
        if self._is_duplicate_msg(msg_id):
            return (200, {"ok": True, "duplicate": True})

        session_webhook = str(payload.get("sessionWebhook") or "").strip()
        user_text = extract_user_text(payload)
        if not session_webhook or not user_text:
            return (200, {"ok": True, "ignored": True})

        def _run() -> None:
            try:
                reply = self.generate_reply(sender_staff_id or "default", user_text)
                self._reply_fn(session_webhook, reply)
            except Exception:
                logger.exception("Failed to process DingTalk bot chat reply")

        if background:
            thread = threading.Thread(target=_run, name="xlumi-bot-chat", daemon=True)
            thread.start()
        else:
            _run()
        return (200, {"ok": True})

    def handle_callback(
        self,
        *,
        headers: dict[str, str],
        raw_body: bytes,
        background: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        """Validate DingTalk robot callback and dispatch async LLM reply."""
        app_secret = self.config.dingtalk.app_secret
        if not app_secret:
            return (503, {"error": "bot_callback_not_configured"})

        ts = headers.get("timestamp")
        sign = headers.get("sign")
        if not verify_bot_callback_signature(app_secret, ts, sign):
            return (401, {"error": "invalid_signature"})

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return (400, {"error": "invalid_json"})
        if not isinstance(payload, dict):
            return (400, {"error": "invalid_json_object"})

        return self.handle_stream_message(payload, background=background)
