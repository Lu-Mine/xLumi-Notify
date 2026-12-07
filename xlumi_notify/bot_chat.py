"""DingTalk enterprise robot callback & conversational tool-calling agent (SQLite + AI Table + Todo)."""

from __future__ import annotations

import base64
import collections
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from typing import Any, Callable
import urllib.error
from urllib.parse import quote, urlencode
import urllib.request
import uuid

from .clock import Clock, SystemClock, format_display_time
from .dingtalk import DingTalkTokenManager
from .models import AppConfig, DingTalkConfig

logger = logging.getLogger(__name__)

PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VALID_PROJECT_CATEGORIES = ("工作", "学习", "生活")
VALID_TRACKING_MODES = ("自动追踪", "手动维护")
VALID_PROJECT_STATUSES = ("进行中", "已暂停", "已完成", "已归档")
VALID_TODO_PRIORITIES = (10, 20, 30, 40)

BOT_SYSTEM_PROMPT = (
    "你是 Lumi，运行在主人个人 ECS 上的运维与个人工作台助手，通过钉钉单聊服务。"
    "回答要直接、简洁、用简体中文，不写客套话和免责声明。"
    "涉及服务健康、备份、ETScaper 心跳或近期部署时，调用 get_notify_status；"
    "涉及项目清单、状态或进度时，调用钉钉 AI 表格工具（list_projects / update_project_progress / create_or_update_project）；"
    "涉及项目设计规范、架构方案、历史排障复盘或运维手册时，调用钉钉知识库只读工具（list_wiki_docs / read_wiki_doc）查阅「项目文档」知识库；"
    "涉及待办任务时，调用钉钉待办工具（list_todos / create_todo / complete_todo），"
    "为具体项目新建待办时标题带上对应的项目前缀（例如 [ETScaper] ...）。"
    "必须先调用工具获取真实数据，禁止编造状态或文档内容；写操作完成后简述结果。"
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
            "description": "从钉钉 AI 表格「项目清单」查询项目及各自类别（工作/学习/生活）、追踪方式（自动追踪/手动维护）、状态（进行中/已暂停/已完成/已归档）、待办前缀和最新进度。",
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
                        "enum": ["进行中", "已暂停", "已完成", "已归档"],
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
            "description": "更新钉钉 AI 表格「项目清单」中已有项目的最新进度或状态（进行中/已暂停/已完成/已归档）。",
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
                        "description": "最新进度说明",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["进行中", "已暂停", "已完成", "已归档"],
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
            "description": "在钉钉 AI 表格「项目清单」中按 project_id 幂等新增或更新项目信息。",
            "parameters": {
                "type": "object",
                "required": ["project_id", "name", "category", "tracking_mode"],
                "properties": {
                    "project_id": {"type": "string"},
                    "name": {"type": "string"},
                    "category": {"type": "string", "enum": ["工作", "学习", "生活"]},
                    "tracking_mode": {"type": "string", "enum": ["自动追踪", "手动维护"]},
                    "status": {"type": "string", "enum": ["进行中", "已暂停", "已完成", "已归档"]},
                    "path": {"type": "string"},
                    "todo_prefix": {"type": "string"},
                    "note": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_todos",
            "description": "查询钉钉待办列表（默认查询未完成待办，可按项目前缀或关键词筛选）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "is_done": {
                        "type": "boolean",
                        "description": "false 查未完成（默认），true 查已完成",
                    },
                    "keyword": {
                        "type": "string",
                        "description": "可选，按标题关键词或项目前缀筛选（如 [ETScaper]）",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数（1-50，默认 20）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_todo",
            "description": "在钉钉中创建一条待办任务（建议按项目在标题前加 [项目名] 前缀）。",
            "parameters": {
                "type": "object",
                "required": ["subject"],
                "properties": {
                    "subject": {
                        "type": "string",
                        "description": "待办标题，例如 [xLumi-Notify] 完成三端复测",
                    },
                    "description": {
                        "type": "string",
                        "description": "可选，待办备注说明",
                    },
                    "due_time": {
                        "type": "string",
                        "description": "可选，截止时间（YYYY-MM-DD 或 YYYY-MM-DD HH:MM，按东八区解析）",
                    },
                    "priority": {
                        "type": "integer",
                        "enum": [10, 20, 30, 40],
                        "description": "可选，优先级：10 较低、20 普通（默认）、30 较高、40 紧急",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_todo",
            "description": "将指定 task_id 的钉钉待办标记为已完成（或重新打开）。",
            "parameters": {
                "type": "object",
                "required": ["task_id"],
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "待办 task_id（来自 list_todos 或 create_todo）",
                    },
                    "is_done": {
                        "type": "boolean",
                        "description": "true 标记完成（默认），false 取消完成",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_wiki_docs",
            "description": "只读列出钉钉知识库「项目文档」中的项目目录或指定项目/文件夹下的文档列表。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_name": {
                        "type": "string",
                        "description": "可选，项目或目录名称（如 Orrery、ETScaper、Polumix、基础设施与网关），自动进入对应目录列出文档",
                    },
                    "folder_id": {
                        "type": "string",
                        "description": "可选，指定子目录 node_id（来自上次 list_wiki_docs 返回）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_wiki_doc",
            "description": "只读获取钉钉知识库中指定 node_id 文档的正文内容（用于查阅设计规范、架构方案、排障复盘、运维手册）。",
            "parameters": {
                "type": "object",
                "required": ["node_id"],
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": "文档节点 node_id（来自 list_wiki_docs）",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "最多返回字符数（默认 4000，上限 12000）",
                    },
                },
            },
        },
    },
]


class DingTalkAPIError(RuntimeError):
    """Structured error raised when a DingTalk OpenAPI request fails."""

    def __init__(self, http_status: int, code: str, message: str) -> None:
        self.http_status = http_status
        self.code = code
        self.message = message
        super().__init__(f"DingTalk API HTTP {http_status} ({code}): {message}")


def _parse_due_time_ms(raw: Any, tz_offset_hours: int = 8) -> int | None:
    """Parse an epoch-ms integer or YYYY-MM-DD[ HH:MM] / ISO string into epoch ms."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = int(raw)
        if val <= 0:
            raise ValueError("due_time must be a positive timestamp")
        return val if val > 10_000_000_000 else val * 1000
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        val = int(text)
        return val if val > 10_000_000_000 else val * 1000
    tz = timezone(timedelta(hours=tz_offset_hours))
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    for candidate in (normalized, normalized.replace(" ", "T")):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                if len(text) == 10:  # YYYY-MM-DD -> end of workday 23:59
                    dt = dt.replace(hour=23, minute=59, tzinfo=tz)
                else:
                    dt = dt.replace(tzinfo=tz)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    raise ValueError(f"Unsupported due_time format: {text!r} (expected YYYY-MM-DD or YYYY-MM-DD HH:MM)")


def _format_ms_time(raw: Any, tz_offset_hours: int = 8) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        sec = float(raw) / 1000.0 if float(raw) > 10_000_000_000 else float(raw)
        dt = datetime.fromtimestamp(sec, tz=timezone.utc)
        return format_display_time(dt, tz_offset_hours)[:16]
    text = str(raw).strip()
    if text.isdigit():
        return _format_ms_time(int(text), tz_offset_hours)
    return text


def _extract_select_value(val: Any) -> str:
    if isinstance(val, dict):
        return str(val.get("name") or val.get("text") or val.get("id") or "").strip()
    if isinstance(val, list) and val:
        return _extract_select_value(val[0])
    return str(val or "").strip()


def _extract_text_value(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, dict):
        return str(val.get("text") or val.get("name") or val.get("link") or "").strip()
    return str(val).strip()


def _default_http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any] | None,
    timeout_seconds: float,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url=url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw) if raw else {}
            return int(resp.status), parsed if isinstance(parsed, dict) else {"data": parsed}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace").strip() if exc.fp is not None else ""
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"message": raw[:240]}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"message": raw[:240]}


class DingTalkCloudClient:
    """Zero-dependency DingTalk OpenAPI client for AI Table (Notable) & Todo."""

    def __init__(
        self,
        config: DingTalkConfig,
        clock: Clock | None = None,
        *,
        token_manager: DingTalkTokenManager | None = None,
        tz_offset_hours: int = 8,
        http_fn: Callable[[str, str, dict[str, str], dict[str, Any] | None, float], tuple[int, dict[str, Any]]]
        | None = None,
        oapi_base: str = "https://oapi.dingtalk.com",
    ) -> None:
        self._config = config
        self._clock = clock or SystemClock()
        self._token_manager = token_manager or DingTalkTokenManager(config, self._clock)
        self._tz_offset_hours = tz_offset_hours
        self._http = http_fn or _default_http_json
        self._oapi_base = oapi_base.rstrip("/")
        self._cache_lock = threading.Lock()
        self._union_id_cache: dict[str, str] = {}

    def _get_token(self, *, force_refresh: bool = False) -> str:
        token, err = self._token_manager.get_access_token(force_refresh=force_refresh)
        if err is not None or not token:
            msg = err.errmsg if err is not None and err.errmsg else "failed to obtain accessToken"
            raise DingTalkAPIError(err.http_status or 500 if err else 500, "token_error", msg)
        return token

    def _openapi_request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        api_base = self._config.api_base.rstrip("/")
        url = f"{api_base}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"

        token = self._get_token(force_refresh=False)
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "x-acs-dingtalk-access-token": token,
            "User-Agent": "xLumi-Notify/0.1",
        }
        status, parsed = self._http(method, url, headers, body, self._config.timeout_seconds)
        if status == 401:
            self._token_manager.invalidate()
            token = self._get_token(force_refresh=True)
            headers["x-acs-dingtalk-access-token"] = token
            status, parsed = self._http(method, url, headers, body, self._config.timeout_seconds)

        if status < 200 or status >= 300:
            code = str(parsed.get("code") or f"HTTP_{status}")
            msg = str(parsed.get("message") or parsed.get("errmsg") or json.dumps(parsed, ensure_ascii=False)[:240])
            raise DingTalkAPIError(status, code, msg)
        return parsed

    def resolve_union_id(self, staff_id: str | None = None) -> str:
        if self._config.operator_union_id:
            return self._config.operator_union_id

        target_staff = (staff_id or "").strip()
        if not target_staff or target_staff == "default":
            target_staff = self._config.oto_user_ids[0] if self._config.oto_user_ids else ""
        if not target_staff:
            raise ValueError("Unable to resolve unionId: no sender staffId or DINGTALK_OPERATOR_UNION_ID configured")

        with self._cache_lock:
            cached = self._union_id_cache.get(target_staff)
            if cached:
                return cached

        token = self._get_token(force_refresh=False)
        url = f"{self._oapi_base}/topapi/v2/user/get?{urlencode({'access_token': token})}"
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "xLumi-Notify/0.1",
        }
        status, parsed = self._http("POST", url, headers, {"userid": target_staff}, self._config.timeout_seconds)
        if status == 401 or parsed.get("errcode") in (40014, 41001, 42001):
            self._token_manager.invalidate()
            token = self._get_token(force_refresh=True)
            url = f"{self._oapi_base}/topapi/v2/user/get?{urlencode({'access_token': token})}"
            status, parsed = self._http("POST", url, headers, {"userid": target_staff}, self._config.timeout_seconds)

        if status != 200 or parsed.get("errcode") not in (0, "0", None):
            code = str(parsed.get("errcode") or f"HTTP_{status}")
            msg = str(parsed.get("errmsg") or parsed.get("message") or "user/get failed")
            raise DingTalkAPIError(status, code, msg)

        result = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
        union_id = str(result.get("unionid") or "").strip()
        if not union_id:
            raise DingTalkAPIError(200, "missing_unionid", f"No unionid returned for userid {target_staff!r}")

        with self._cache_lock:
            self._union_id_cache[target_staff] = union_id
        return union_id

    def _require_projects_table(self) -> tuple[str, str]:
        base_id = self._config.projects_base_id.strip()
        sheet_id = self._config.projects_sheet_id.strip()
        if not base_id or not sheet_id:
            raise ValueError("DINGTALK_PROJECTS_BASE_ID and DINGTALK_PROJECTS_SHEET_ID are not configured")
        return base_id, sheet_id

    def _normalize_project_record(self, rec: dict[str, Any]) -> dict[str, Any]:
        fields = rec.get("fields") if isinstance(rec.get("fields"), dict) else {}
        updated_raw = fields.get("更新时间")
        if updated_raw in (None, ""):
            updated_raw = rec.get("lastModifiedTime")
        return {
            "record_id": str(rec.get("id") or ""),
            "project_id": _extract_text_value(fields.get("project_id")),
            "name": _extract_text_value(fields.get("名称")),
            "category": _extract_select_value(fields.get("分类")),
            "tracking_mode": _extract_select_value(fields.get("追踪方式")),
            "status": _extract_select_value(fields.get("状态")),
            "todo_prefix": _extract_text_value(fields.get("待办前缀")),
            "path": _extract_text_value(fields.get("本地路径")),
            "note": _extract_text_value(fields.get("最新进度")),
            "updated_at": _format_ms_time(updated_raw, self._tz_offset_hours),
        }

    def _fetch_all_project_records(self, staff_id: str | None) -> list[dict[str, Any]]:
        base_id, sheet_id = self._require_projects_table()
        union_id = self.resolve_union_id(staff_id)
        path = f"/v1.0/notable/bases/{quote(base_id, safe='')}/sheets/{quote(sheet_id, safe='')}/records/list"
        results: list[dict[str, Any]] = []
        next_token: str | None = None

        for _ in range(5):
            body: dict[str, Any] = {"maxResults": 100}
            if next_token:
                body["nextToken"] = next_token
            resp = self._openapi_request("POST", path, query={"operatorId": union_id}, body=body)
            records = resp.get("records") if isinstance(resp.get("records"), list) else []
            for rec in records:
                if isinstance(rec, dict):
                    results.append(self._normalize_project_record(rec))
            if not resp.get("hasMore") or not resp.get("nextToken"):
                break
            next_token = str(resp.get("nextToken"))
        return results

    def list_projects(
        self,
        staff_id: str | None,
        *,
        category: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        items = self._fetch_all_project_records(staff_id)
        if category:
            items = [p for p in items if p["category"] == category]
        if status:
            items = [p for p in items if p["status"] == status]
        items.sort(key=lambda p: (p["updated_at"], p["project_id"]), reverse=True)
        return items

    def update_project_progress(
        self,
        staff_id: str | None,
        *,
        project_id: str,
        note: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        cleaned_id = project_id.strip()
        if not cleaned_id or not PROJECT_ID_RE.match(cleaned_id):
            raise ValueError("Invalid project_id")
        if status is not None and status not in VALID_PROJECT_STATUSES:
            raise ValueError(f"status must be one of {VALID_PROJECT_STATUSES}")

        items = self._fetch_all_project_records(staff_id)
        match = next((p for p in items if p["project_id"] == cleaned_id), None)
        if match is None:
            match = next((p for p in items if p["project_id"].lower() == cleaned_id.lower()), None)
        if match is None or not match["record_id"]:
            return None

        now_ms = int(self._clock.now().timestamp() * 1000)
        update_fields: dict[str, Any] = {"更新时间": now_ms}
        if note is not None:
            update_fields["最新进度"] = note.strip()
        if status is not None:
            update_fields["状态"] = status

        base_id, sheet_id = self._require_projects_table()
        union_id = self.resolve_union_id(staff_id)
        path = f"/v1.0/notable/bases/{quote(base_id, safe='')}/sheets/{quote(sheet_id, safe='')}/records"
        self._openapi_request(
            "PUT",
            path,
            query={"operatorId": union_id},
            body={"records": [{"id": match["record_id"], "fields": update_fields}]},
        )

        updated = dict(match)
        if note is not None:
            updated["note"] = note.strip()
        if status is not None:
            updated["status"] = status
        updated["updated_at"] = _format_ms_time(now_ms, self._tz_offset_hours)
        return updated

    def create_or_update_project(
        self,
        staff_id: str | None,
        *,
        project_id: str,
        name: str,
        category: str,
        tracking_mode: str,
        status: str | None = None,
        path: str | None = None,
        todo_prefix: str | None = None,
        note: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        cleaned_id = project_id.strip()
        cleaned_name = name.strip()
        if not cleaned_id or not PROJECT_ID_RE.match(cleaned_id):
            raise ValueError("project_id is required (1-64 chars: letters, digits, . _ -)")
        if not cleaned_name:
            raise ValueError("name is required")
        if category not in VALID_PROJECT_CATEGORIES:
            raise ValueError(f"category must be one of {VALID_PROJECT_CATEGORIES}")
        if tracking_mode not in VALID_TRACKING_MODES:
            raise ValueError(f"tracking_mode must be one of {VALID_TRACKING_MODES}")
        if status is not None and status not in VALID_PROJECT_STATUSES:
            raise ValueError(f"status must be one of {VALID_PROJECT_STATUSES}")

        items = self._fetch_all_project_records(staff_id)
        existing = next((p for p in items if p["project_id"] == cleaned_id), None)
        now_ms = int(self._clock.now().timestamp() * 1000)

        base_id, sheet_id = self._require_projects_table()
        union_id = self.resolve_union_id(staff_id)
        endpoint = f"/v1.0/notable/bases/{quote(base_id, safe='')}/sheets/{quote(sheet_id, safe='')}/records"

        if existing is not None and existing["record_id"]:
            eff_status = status if status is not None else (existing["status"] or "进行中")
            eff_path = path.strip() if path is not None else existing["path"]
            eff_prefix = todo_prefix.strip() if todo_prefix is not None else (existing["todo_prefix"] or f"[{cleaned_name}]")
            eff_note = note.strip() if note is not None else existing["note"]
            fields = {
                "project_id": cleaned_id,
                "名称": cleaned_name,
                "分类": category,
                "追踪方式": tracking_mode,
                "状态": eff_status,
                "待办前缀": eff_prefix,
                "本地路径": eff_path,
                "最新进度": eff_note,
                "更新时间": now_ms,
            }
            self._openapi_request(
                "PUT",
                endpoint,
                query={"operatorId": union_id},
                body={"records": [{"id": existing["record_id"], "fields": fields}]},
            )
            return (
                {
                    "record_id": existing["record_id"],
                    "project_id": cleaned_id,
                    "name": cleaned_name,
                    "category": category,
                    "tracking_mode": tracking_mode,
                    "status": eff_status,
                    "todo_prefix": eff_prefix,
                    "path": eff_path,
                    "note": eff_note,
                    "updated_at": _format_ms_time(now_ms, self._tz_offset_hours),
                },
                "updated",
            )

        eff_status = status if status is not None else "进行中"
        eff_path = (path or "").strip()
        eff_prefix = (todo_prefix or "").strip() or f"[{cleaned_name}]"
        eff_note = (note or "").strip()
        fields = {
            "project_id": cleaned_id,
            "名称": cleaned_name,
            "分类": category,
            "追踪方式": tracking_mode,
            "状态": eff_status,
            "待办前缀": eff_prefix,
            "本地路径": eff_path,
            "最新进度": eff_note,
            "更新时间": now_ms,
        }
        resp = self._openapi_request(
            "POST",
            endpoint,
            query={"operatorId": union_id},
            body={"records": [{"fields": fields}]},
        )
        created_list = resp.get("value") if isinstance(resp.get("value"), list) else []
        new_record_id = str(created_list[0].get("id") or "") if created_list and isinstance(created_list[0], dict) else ""
        return (
            {
                "record_id": new_record_id,
                "project_id": cleaned_id,
                "name": cleaned_name,
                "category": category,
                "tracking_mode": tracking_mode,
                "status": eff_status,
                "todo_prefix": eff_prefix,
                "path": eff_path,
                "note": eff_note,
                "updated_at": _format_ms_time(now_ms, self._tz_offset_hours),
            },
            "created",
        )

    def list_todos(
        self,
        staff_id: str | None,
        *,
        is_done: bool = False,
        keyword: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        union_id = self.resolve_union_id(staff_id)
        path = f"/v1.0/todo/users/{quote(union_id, safe='')}/org/tasks/query"
        max_items = max(1, min(50, limit))
        kw = (keyword or "").strip().lower()
        collected: list[dict[str, Any]] = []
        next_token: str | None = None

        for _ in range(4):
            body: dict[str, Any] = {"isDone": bool(is_done), "todoType": "TODO"}
            if next_token:
                body["nextToken"] = next_token
            resp = self._openapi_request("POST", path, body=body)
            cards = resp.get("todoCards") if isinstance(resp.get("todoCards"), list) else []
            for card in cards:
                if not isinstance(card, dict):
                    continue
                subject = str(card.get("subject") or "").strip()
                if kw and kw not in subject.lower():
                    continue
                collected.append(
                    {
                        "task_id": str(card.get("taskId") or ""),
                        "subject": subject,
                        "is_done": bool(card.get("isDone", is_done)),
                        "priority": card.get("priority"),
                        "due_time": _format_ms_time(card.get("dueTime"), self._tz_offset_hours),
                        "created_time": _format_ms_time(card.get("createdTime"), self._tz_offset_hours),
                        "biz_tag": str(card.get("bizTag") or ""),
                    }
                )
                if len(collected) >= max_items:
                    return collected
            token_val = resp.get("nextToken")
            if not token_val:
                break
            next_token = str(token_val)
        return collected

    def create_todo(
        self,
        staff_id: str | None,
        *,
        subject: str,
        description: str = "",
        due_time: Any = None,
        priority: int = 20,
    ) -> dict[str, Any]:
        cleaned_subject = subject.strip()
        if not cleaned_subject:
            raise ValueError("subject is required")
        if priority not in VALID_TODO_PRIORITIES:
            priority = 20
        due_ms = _parse_due_time_ms(due_time, self._tz_offset_hours)

        union_id = self.resolve_union_id(staff_id)
        path = f"/v1.0/todo/users/{quote(union_id, safe='')}/tasks"
        detail_link = (
            f"https://alidocs.dingtalk.com/i/nodes/{self._config.projects_base_id.strip()}"
            if self._config.projects_base_id.strip()
            else "https://www.dingtalk.com"
        )
        body: dict[str, Any] = {
            "sourceId": f"lumi-{uuid.uuid4().hex[:16]}",
            "subject": cleaned_subject[:1024],
            "creatorId": union_id,
            "executorIds": [union_id],
            "detailUrl": {"appUrl": detail_link, "pcUrl": detail_link},
            "isOnlyShowExecutor": True,
            "priority": priority,
            "todoType": "TODO",
        }
        if description.strip():
            body["description"] = description.strip()[:4096]
        if due_ms is not None:
            body["dueTime"] = due_ms

        resp = self._openapi_request("POST", path, query={"operatorId": union_id}, body=body)
        return {
            "task_id": str(resp.get("id") or ""),
            "subject": str(resp.get("subject") or cleaned_subject),
            "is_done": bool(resp.get("done", False)),
            "priority": resp.get("priority", priority),
            "due_time": _format_ms_time(resp.get("dueTime") or due_ms, self._tz_offset_hours),
        }

    def complete_todo(
        self,
        staff_id: str | None,
        *,
        task_id: str,
        is_done: bool = True,
    ) -> dict[str, Any]:
        cleaned_task_id = task_id.strip()
        if not cleaned_task_id:
            raise ValueError("task_id is required")

        union_id = self.resolve_union_id(staff_id)
        exec_path = f"/v1.0/todo/users/{quote(union_id, safe='')}/tasks/{quote(cleaned_task_id, safe='')}/executorStatus"
        try:
            resp = self._openapi_request(
                "PUT",
                exec_path,
                query={"operatorId": union_id},
                body={"executorStatusList": [{"id": union_id, "isDone": bool(is_done)}]},
            )
        except DingTalkAPIError as exc:
            if exc.http_status != 400:
                raise
            task_path = f"/v1.0/todo/users/{quote(union_id, safe='')}/tasks/{quote(cleaned_task_id, safe='')}"
            resp = self._openapi_request(
                "PUT",
                task_path,
                query={"operatorId": union_id},
                body={"done": bool(is_done)},
            )
        return {
            "task_id": cleaned_task_id,
            "is_done": bool(is_done),
            "result": bool(resp.get("result", True)),
        }

    def _list_wiki_children(self, union_id: str, parent_node_id: str) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        next_token: str | None = None
        for _ in range(4):
            query: dict[str, str] = {
                "parentNodeId": parent_node_id,
                "maxResults": "50",
                "operatorId": union_id,
            }
            if next_token:
                query["nextToken"] = next_token
            resp = self._openapi_request("GET", "/v2.0/wiki/nodes", query=query)
            raw_nodes = resp.get("nodes") if isinstance(resp.get("nodes"), list) else []
            for item in raw_nodes:
                if not isinstance(item, dict):
                    continue
                nodes.append(
                    {
                        "node_id": str(item.get("nodeId") or ""),
                        "name": str(item.get("name") or ""),
                        "type": str(item.get("type") or ""),
                        "has_children": bool(item.get("hasChildren", False)),
                        "url": str(item.get("url") or ""),
                        "modified_time": str(item.get("modifiedTime") or ""),
                    }
                )
            token_val = resp.get("nextToken")
            if not token_val:
                break
            next_token = str(token_val)
        return nodes

    def list_wiki_docs(
        self,
        staff_id: str | None,
        *,
        project_name: str | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any]:
        root_id = self._config.wiki_root_node_id.strip()
        if not root_id and not (folder_id and folder_id.strip()):
            raise ValueError("DINGTALK_WIKI_ROOT_NODE_ID is not configured")
        union_id = self.resolve_union_id(staff_id)

        if folder_id and folder_id.strip():
            children = self._list_wiki_children(union_id, folder_id.strip())
            return {"folder_id": folder_id.strip(), "count": len(children), "nodes": children}

        root_nodes = self._list_wiki_children(union_id, root_id)
        if not project_name or not project_name.strip():
            return {"folder_id": root_id, "count": len(root_nodes), "nodes": root_nodes}

        needle = project_name.strip().lower()
        match = next((n for n in root_nodes if n["name"].lower() == needle), None)
        if match is None:
            match = next((n for n in root_nodes if needle in n["name"].lower()), None)
        if match is None:
            return {
                "error": f"wiki_folder_not_found: {project_name}",
                "available_folders": [n["name"] for n in root_nodes],
            }
        children = self._list_wiki_children(union_id, match["node_id"])
        return {
            "folder_name": match["name"],
            "folder_id": match["node_id"],
            "count": len(children),
            "nodes": children,
        }

    @staticmethod
    def _extract_block_text(block: dict[str, Any]) -> str:
        btype = str(block.get("blockType") or "").strip()
        inner = block.get(btype) if btype and isinstance(block.get(btype), dict) else None

        if btype == "heading" and isinstance(inner, dict):
            level_raw = str(inner.get("level") or "heading-1")
            digits = "".join(ch for ch in level_raw if ch.isdigit())
            level = max(1, min(6, int(digits))) if digits else 1
            text = str(inner.get("text") or "").strip()
            return f"{'#' * level} {text}" if text else ""

        if isinstance(inner, dict) and isinstance(inner.get("text"), str) and inner["text"].strip():
            text = inner["text"].strip()
            if btype == "unorderedList":
                return f"- {text}"
            if btype == "orderedList":
                return f"1. {text}"
            return text

        # Fallback: recursively collect text fields from elements/children
        parts: list[str] = []

        def _walk(obj: Any) -> None:
            if isinstance(obj, dict):
                if isinstance(obj.get("text"), str) and obj["text"]:
                    parts.append(obj["text"])
                    return
                for v in obj.values():
                    _walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    _walk(item)

        _walk(inner if inner is not None else block)
        return "".join(parts).strip()

    def read_wiki_doc(
        self,
        staff_id: str | None,
        *,
        node_id: str,
        max_chars: int = 4000,
    ) -> dict[str, Any]:
        cleaned_id = node_id.strip()
        if not cleaned_id:
            raise ValueError("node_id is required")
        limit = max(200, min(12000, int(max_chars)))
        union_id = self.resolve_union_id(staff_id)
        path = f"/v1.0/doc/suites/documents/{quote(cleaned_id, safe='')}/blocks"
        resp = self._openapi_request("GET", path, query={"operatorId": union_id})
        result = resp.get("result") if isinstance(resp.get("result"), dict) else {}
        blocks = result.get("data") if isinstance(result.get("data"), list) else []

        lines: list[str] = []
        for blk in blocks:
            if isinstance(blk, dict):
                line = self._extract_block_text(blk)
                if line:
                    lines.append(line)
        full_text = "\n".join(lines)
        truncated = len(full_text) > limit
        return {
            "node_id": cleaned_id,
            "total_blocks": len(blocks),
            "truncated": truncated,
            "content": full_text[:limit],
        }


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
    """Handles DingTalk robot private chat callbacks with local SQLite + DingTalk AI Table/Todo tools."""

    def __init__(
        self,
        *,
        config: AppConfig,
        get_status_fn: Callable[[int], dict[str, Any]],
        cloud_client: DingTalkCloudClient | None = None,
        llm_client: OpenAIChatClient | None = None,
        reply_fn: Callable[[str, str], tuple[int, str]] | None = None,
        max_history_messages: int = 20,
        session_ttl_seconds: float = 1800.0,
    ) -> None:
        self.config = config
        self._get_status = get_status_fn
        self._cloud = cloud_client or DingTalkCloudClient(
            config=config.dingtalk,
            tz_offset_hours=config.display_tz_offset_hours,
        )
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

    def _execute_tool(self, user_id: str, name: str, raw_args: str) -> dict[str, Any]:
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
                items = self._cloud.list_projects(user_id, category=cat, status=st)
                return {"count": len(items), "projects": items}
            if name == "update_project_progress":
                pid = str(args.get("project_id") or "").strip()
                note = str(args["note"]) if "note" in args and args["note"] is not None else None
                status = str(args["status"]).strip() if "status" in args and args["status"] is not None else None
                updated = self._cloud.update_project_progress(user_id, project_id=pid, note=note, status=status)
                if updated is None:
                    return {"error": f"project_not_found: {pid}"}
                return {"ok": True, "project": updated}
            if name == "create_or_update_project":
                project, action = self._cloud.create_or_update_project(
                    user_id,
                    project_id=str(args.get("project_id") or ""),
                    name=str(args.get("name") or ""),
                    category=str(args.get("category") or ""),
                    tracking_mode=str(args.get("tracking_mode") or ""),
                    status=str(args["status"]).strip() if args.get("status") is not None else None,
                    path=str(args["path"]) if args.get("path") is not None else None,
                    todo_prefix=str(args["todo_prefix"]) if args.get("todo_prefix") is not None else None,
                    note=str(args["note"]) if args.get("note") is not None else None,
                )
                return {"ok": True, "action": action, "project": project}
            if name == "list_todos":
                is_done = bool(args.get("is_done", False))
                keyword = str(args.get("keyword") or "").strip() or None
                limit = max(1, min(50, int(args.get("limit", 20))))
                todos = self._cloud.list_todos(user_id, is_done=is_done, keyword=keyword, limit=limit)
                return {"count": len(todos), "todos": todos}
            if name == "create_todo":
                todo = self._cloud.create_todo(
                    user_id,
                    subject=str(args.get("subject") or ""),
                    description=str(args.get("description") or ""),
                    due_time=args.get("due_time"),
                    priority=int(args.get("priority", 20)),
                )
                return {"ok": True, "todo": todo}
            if name == "complete_todo":
                res = self._cloud.complete_todo(
                    user_id,
                    task_id=str(args.get("task_id") or ""),
                    is_done=bool(args.get("is_done", True)),
                )
                return {"ok": True, **res}
            if name == "list_wiki_docs":
                project_name = str(args.get("project_name") or "").strip() or None
                folder_id = str(args.get("folder_id") or "").strip() or None
                return self._cloud.list_wiki_docs(user_id, project_name=project_name, folder_id=folder_id)
            if name == "read_wiki_doc":
                node_id = str(args.get("node_id") or "").strip()
                max_chars = int(args.get("max_chars", 4000))
                return self._cloud.read_wiki_doc(user_id, node_id=node_id, max_chars=max_chars)
            return {"error": f"unknown_tool: {name}"}
        except DingTalkAPIError as exc:
            logger.warning("DingTalk cloud tool %s failed: %s", name, exc)
            return {
                "error": "dingtalk_api_error",
                "http_status": exc.http_status,
                "code": exc.code,
                "message": exc.message,
            }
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
        for _ in range(5):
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
                result = self._execute_tool(user_id, fn_name, fn_args)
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
