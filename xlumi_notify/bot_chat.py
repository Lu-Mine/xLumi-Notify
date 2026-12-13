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
from typing import Any, Callable, Iterable
import urllib.error
from urllib.parse import quote, urlencode
import urllib.request
import uuid

from .clock import Clock, SystemClock, format_display_time
from .dingtalk import DEFAULT_ICON_BASE_URL, ICON_ASSET_VERSION, DingTalkTokenManager
from .models import AppConfig, DingTalkConfig
from .ops_probes import OpsProbeService
from .wb2api import Wb2apiError, Wb2apiPanelClient
from .wb2api_ops import Wb2apiOps, Wb2apiOpsError

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 20
CHAT_TURN_RECOVERY_TTL_SECONDS = 1800
WIKI_INDEX_TTL_SECONDS = 180.0
WIKI_INDEX_MAX_NODES = 200
WIKI_INDEX_MAX_DEPTH = 3

# 精确匹配的取消指令：发这些词即可打断当前正在生成的回复。
CANCEL_COMMANDS = frozenset(
    {"停", "停止", "取消", "停一下", "别答了", "别发了", "打断", "cancel", "stop"}
)


class _TurnCancelled(Exception):
    """当前回复轮次被主人打断。"""

PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VALID_PROJECT_CATEGORIES = ("工作", "学习", "生活")
VALID_TRACKING_MODES = ("自动追踪", "手动维护")
VALID_PROJECT_STATUSES = ("进行中", "已暂停", "已完成", "已归档")
VALID_TODO_PRIORITIES = (10, 20, 30, 40)

AI_CARD_STATUS_PROCESSING = "1"
AI_CARD_STATUS_INPUTING = "2"
AI_CARD_STATUS_FINISHED = "3"
AI_CARD_STATUS_EXECUTING = "4"
AI_CARD_STATUS_FAILED = "5"

TOOL_STATUS_HINTS: dict[str, str] = {
    "get_notify_status": "正在查询监控状态…",
    "list_projects": "正在查阅项目清单…",
    "update_project_progress": "正在更新项目清单…",
    "create_or_update_project": "正在更新项目清单…",
    "list_todos": "正在查看待办列表…",
    "create_todo": "正在创建待办事项…",
    "complete_todo": "正在更新待办状态…",
    "list_wiki_docs": "正在检索知识库目录…",
    "search_wiki_docs": "正在全库检索知识库…",
    "read_wiki_doc": "正在读取知识库文档…",
    "create_wiki_doc": "正在新建知识库文档…",
    "append_wiki_doc": "正在追加知识库文档…",
    "inspect_runtime_status": "正在巡检 ECS 运行态…",
    "probe_service_health": "正在探测服务健康…",
    "read_service_logs": "正在拉取服务日志…",
    "get_repo_activity": "正在查询 GitHub 动态…",
    "get_wb2api_status": "正在查询 wb2api 积分与用量…",
    "operate_wb2api": "正在操作 wb2api 面板…",
    "restart_runtime_service": "正在执行受控重启…",
    "rerun_failed_workflow": "正在处理 CI 重跑…",
}

_TABLE_DIVIDER_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|?\s*:?-+:?\s*)+\|?\s*$")
_TABLE_ROW_RE = re.compile(r"^\s*\|?.*\|.*\|?\s*$")
_HEADING_RE = re.compile(r"^\s*#{1,3}\s+(.+?)\s*#*\s*$")
_TRAILING_INCOMPLETE_TAG_RE = re.compile(r"<[a-zA-Z/][^>\n]*$")
_TRAILING_INCOMPLETE_LINK_RE = re.compile(r"\[([^\]\n]+)\]\([^)\n]*$")
_OPEN_FONT_RE = re.compile(r"<font\b[^>]*>", re.IGNORECASE)
_CLOSE_FONT_RE = re.compile(r"</font\s*>", re.IGNORECASE)

BOT_SYSTEM_PROMPT = (
    "你是 Lumi，运行在主人个人 ECS 上的个人工作台与运维副手，通过钉钉单聊服务。"
    "回答直接、简洁、用简体中文，不写客套话、免责声明或多余表情符号；"
    "日常打招呼或简单闲聊直接一两句简短回应，不要主动罗列功能清单或反问推销。\n"
    "职责与硬边界：\n"
    "- 你负责项目现状核查、知识库检索与受控维护、线上服务巡检与排障、白名单受控运维动作、待办与项目清单治理；\n"
    "- 严禁执行任意 shell 或修改任何业务源码/配置；收到“写代码、改业务逻辑、修 bug 改源码、加功能、提交代码”类开发需求时，明确回复这类开发任务交由编码 Agent 处理，并可顺手帮主人新建带 [项目前缀] 的钉钉待办，或整理排查上下文（日志摘要、相关 commit、报错现象）。\n"
    "涉及线上状态、进度、用量等事实问题，先调工具取真实数据再回答，不要凭印象编造。"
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
            "description": "只读获取钉钉知识库中指定 node_id 文档的正文内容（用于查阅设计规范、架构方案、排障复盘、运维手册与工作台状态约定）。",
            "parameters": {
                "type": "object",
                "required": ["node_id"],
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": "文档节点 node_id（来自 search_wiki_docs 或 list_wiki_docs）",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "最多返回字符数（默认 4000，上限 12000）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_wiki_docs",
            "description": "按关键词全库检索钉钉知识库「项目文档」中的文档节点（优先使用本工具定位文档，无需逐个目录盲翻）。",
            "parameters": {
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词，支持空格分隔多个词（如 'OIDC'、'工作台 状态约定'、'部署'）",
                    },
                    "folder": {
                        "type": "string",
                        "description": "可选，限定在某个项目目录内搜索（如 Orrery、Polumix、基础设施与网关）",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数（1-25，默认 10）",
                    },
                    "refresh": {
                        "type": "boolean",
                        "description": "可选，true 强制刷新知识库目录索引缓存",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_wiki_doc",
            "description": "在钉钉知识库「项目文档」中新建一篇文档（用于沉淀运维记录、排障复盘、巡检小结）。禁止覆盖已有同名文档。",
            "parameters": {
                "type": "object",
                "required": ["title", "content"],
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "新文档标题（例如 排障复盘-2026-12-08-ETScaper超时）",
                    },
                    "content": {
                        "type": "string",
                        "description": "Markdown 正文内容",
                    },
                    "project_name": {
                        "type": "string",
                        "description": "可选，放入指定项目根目录（如 xLumi-Notify、ETScaper、基础设施与网关）；留空则新建在知识库根目录",
                    },
                    "folder_id": {
                        "type": "string",
                        "description": "可选，指定目标父目录 node_id（必须属于当前知识库）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "append_wiki_doc",
            "description": "向钉钉知识库「项目文档」内已有文档末尾追加内容（只追加不覆盖、不删除原文）。",
            "parameters": {
                "type": "object",
                "required": ["node_id", "content"],
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": "目标文档 node_id（来自 search_wiki_docs 或 list_wiki_docs）",
                    },
                    "content": {
                        "type": "string",
                        "description": "要追加到文档末尾的 Markdown 内容",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_runtime_status",
            "description": "只读巡检 ECS 上白名单 systemd 服务（active/substate、PID、内存、运行时长）、白名单 Docker 容器（status/health）及宿主机基础水位（负载、内存、磁盘）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "可选，指定项目 project_id（如 xlumi、etscaper、polumix、infra）；留空则全局巡检",
                    },
                    "include_host": {
                        "type": "boolean",
                        "description": "是否包含宿主机负载/内存/磁盘指标（默认 true）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "probe_service_health",
            "description": "对白名单项目的 health_urls 或 site_url 发起实时 HTTP 健康探测（短超时），返回状态码、耗时和异常信息。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "可选，指定项目 project_id；留空则探测全部白名单健康地址",
                    },
                    "url": {
                        "type": "string",
                        "description": "可选，精确指定单个白名单 URL（非白名单 URL 会被拒绝）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_service_logs",
            "description": "只读拉取白名单 systemd 单元的近期 journalctl 日志、白名单 Docker 容器日志或白名单日志路径尾部（自动截断与敏感信息脱敏）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "白名单 systemd 单元名（如 etscaper.service）、Docker 容器名（如 magpie）或日志绝对路径（如 /www/wwwlogs/etscaper-app-error.log）",
                    },
                    "project_id": {
                        "type": "string",
                        "description": "可选，省略 source 时自动取该项目的默认主服务日志源",
                    },
                    "lines": {
                        "type": "integer",
                        "description": "返回尾部行数（1-200，默认 50）",
                    },
                    "keyword": {
                        "type": "string",
                        "description": "可选，按关键词不区分大小写过滤日志行",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "最大返回字符数（200-8000，默认 4000）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_repo_activity",
            "description": "通过 GitHub App 只读查询白名单仓库的近期 commits、最新 Actions workflow 运行状态、open PRs 与 open issues 概要。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "项目 project_id（如 xlumi-notify、etscaper、polumix）",
                    },
                    "repo": {
                        "type": "string",
                        "description": "可选，直接指定白名单 GitHub 仓库（如 Lu-Mine/ETScaper）",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "每类最多返回条数（1-15，默认 5）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_wb2api_status",
            "description": "只读查询 WorkBuddy2API（wb2api，api.xlumi.cn）面板：账号积分余额与到期批次、今日积分消耗与入账、请求用量（token、缓存命中、按模型与账号的积分分摊）、网关健康（请求成功率、近期失败、账号池与代理出口）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "enum": ["credits", "usage", "health"],
                        "description": "credits=积分余额与到期（默认）；usage=用量窗口；health=运行健康与代理",
                    },
                    "hours": {
                        "type": "integer",
                        "description": "scope=usage 时的滚动窗口小时数（如 24、72、168）；省略则按本地时区「今日」统计",
                    },
                    "account": {
                        "type": "string",
                        "description": "可选，scope=credits 时按昵称片段或 uid 前缀只看一个账号",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "operate_wb2api",
            "description": "对 WorkBuddy2API（wb2api）面板做受控操作：跑一遍日常自动化（签到→旅行→活跃→保活→成长任务→余额刷新）、按号暂停或恢复参与选号、为快过期积分调度路由与阈值并在到期后自动还原、查看或还原本服务挂着的调度。写动作必须先 confirm=false 预检并说明将改什么，主人明确下令后才 confirm=true。业务语义：pause_account 只关「参与选号」，签到 / 保活 / 余额刷新照常、不计故障，不是停用账号；burn_expiring 的还原点是先烧阈值到期后自动还原的时间；revert 还原本服务改过的配置与暂停。",
            "parameters": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "automation",
                            "automation_status",
                            "pause_account",
                            "resume_account",
                            "scheduled",
                            "burn_expiring",
                            "revert",
                        ],
                        "description": "automation=跑一遍日常自动化；automation_status=看进度；pause_account/resume_account=按号暂停或恢复；scheduled=当前挂着哪些调度；burn_expiring=快过期积分调度；revert=还原本服务改过的配置与暂停",
                    },
                    "account": {
                        "type": "string",
                        "description": "pause_account / resume_account 的目标：昵称片段或 uid 前缀，必须唯一命中",
                    },
                    "days": {
                        "type": "integer",
                        "description": "pause_account 暂停天数（0=不限期，默认 3）；burn_expiring 的到期窗口天数（默认 7）",
                    },
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["checkin", "travel", "activity", "keepalive", "growth", "balance"],
                        },
                        "description": "automation 只跑指定步骤；省略=按默认顺序全跑",
                    },
                    "reason": {
                        "type": "string",
                        "description": "可选，暂停原因记录",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "只有主人明确下达执行指令后才传 true；否则传 false 只做预检",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "restart_runtime_service",
            "description": "受控重启白名单中明确允许（allow_restart=true）的 systemd 服务或 Docker 容器，执行后自动回查服务状态。未获主人明确执行指令或二次确认前必须将 confirm 设为 false 做预检。",
            "parameters": {
                "type": "object",
                "required": ["target"],
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "白名单服务名或容器名（例如 etscaper.service、plm.service、magpie）",
                    },
                    "target_type": {
                        "type": "string",
                        "enum": ["auto", "systemd", "docker"],
                        "description": "可选，默认 auto",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "仅当主人已明确下达重启执行指令或二次确认后才传 true；首次预检或未确认时传 false",
                    },
                    "reason": {
                        "type": "string",
                        "description": "可选，重启原因记录",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rerun_failed_workflow",
            "description": "对白名单仓库最近失败的 GitHub Actions workflow run 触发重跑（需 GitHub App 具备 actions:write 权限；未获主人确认前传 confirm=false 仅预检）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "项目 project_id",
                    },
                    "repo": {
                        "type": "string",
                        "description": "可选，白名单仓库名（如 Lu-Mine/xLumi）",
                    },
                    "run_id": {
                        "type": "integer",
                        "description": "可选，指定 workflow run_id；省略则自动查找最近一条失败运行",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "仅当主人明确确认后才传 true；否则传 false 做预检",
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
        self._wiki_workspace_id_cache: str = ""
        self._wiki_index_cache: tuple[float, list[dict[str, Any]]] | None = None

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
        # 不传 detailUrl：走待办通知场景，钉钉建官方标准待办卡。
        # 传 detailUrl 会变成第三方待办，点开跳 detailUrl 指向的页面（此前误指向项目清单 AI 表格）。
        body: dict[str, Any] = {
            "sourceId": f"lumi-{uuid.uuid4().hex[:16]}",
            "subject": cleaned_subject[:1024],
            "creatorId": union_id,
            "executorIds": [union_id],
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
                nid = str(item.get("nodeId") or "")
                raw_url = str(item.get("url") or "").strip()
                nodes.append(
                    {
                        "node_id": nid,
                        "name": str(item.get("name") or ""),
                        "type": str(item.get("type") or ""),
                        "has_children": bool(item.get("hasChildren", False)),
                        "url": raw_url or (f"https://alidocs.dingtalk.com/i/nodes/{nid}" if nid else ""),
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
            "url": f"https://alidocs.dingtalk.com/i/nodes/{cleaned_id}",
            "total_blocks": len(blocks),
            "truncated": truncated,
            "content": full_text[:limit],
        }

    def _invalidate_wiki_cache(self) -> None:
        with self._cache_lock:
            self._wiki_index_cache = None

    def _resolve_wiki_workspace_id(self, union_id: str) -> str:
        root_id = self._config.wiki_root_node_id.strip()
        if not root_id:
            raise ValueError("DINGTALK_WIKI_ROOT_NODE_ID is not configured")
        with self._cache_lock:
            if self._wiki_workspace_id_cache:
                return self._wiki_workspace_id_cache
        resp = self._openapi_request(
            "GET",
            f"/v2.0/wiki/nodes/{quote(root_id, safe='')}",
            query={"operatorId": union_id},
        )
        node = resp.get("node") if isinstance(resp.get("node"), dict) else {}
        ws_id = str(node.get("workspaceId") or "").strip()
        if not ws_id:
            raise DingTalkAPIError(500, "missing_workspace_id", "Unable to resolve wiki workspaceId from root node")
        with self._cache_lock:
            self._wiki_workspace_id_cache = ws_id
        return ws_id

    def _get_wiki_node_info(self, union_id: str, node_id: str) -> dict[str, Any]:
        resp = self._openapi_request(
            "GET",
            f"/v2.0/wiki/nodes/{quote(node_id, safe='')}",
            query={"operatorId": union_id},
        )
        node = resp.get("node") if isinstance(resp.get("node"), dict) else {}
        return node

    def _get_wiki_tree_index(self, union_id: str, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        root_id = self._config.wiki_root_node_id.strip()
        if not root_id:
            raise ValueError("DINGTALK_WIKI_ROOT_NODE_ID is not configured")
        now_mono = self._clock.monotonic()
        with self._cache_lock:
            if (
                not force_refresh
                and self._wiki_index_cache is not None
                and (now_mono - self._wiki_index_cache[0]) < WIKI_INDEX_TTL_SECONDS
            ):
                return list(self._wiki_index_cache[1])

        indexed: list[dict[str, Any]] = []
        queue: collections.deque[tuple[str, str, int]] = collections.deque([(root_id, "", 0)])
        seen_ids: set[str] = {root_id}

        while queue and len(indexed) < WIKI_INDEX_MAX_NODES:
            parent_id, parent_path, depth = queue.popleft()
            children = self._list_wiki_children(union_id, parent_id)
            for item in children:
                nid = item["node_id"]
                if not nid or nid in seen_ids:
                    continue
                seen_ids.add(nid)
                name = item["name"]
                rel_path = f"{parent_path}/{name}" if parent_path else name
                top_folder = parent_path.split("/", 1)[0] if parent_path else ("根目录" if item["type"].upper() != "FOLDER" else name)
                entry = {
                    "node_id": nid,
                    "name": name,
                    "folder": top_folder,
                    "path": rel_path,
                    "type": item["type"],
                    "has_children": item["has_children"],
                    "url": item["url"],
                    "modified_time": item["modified_time"],
                }
                indexed.append(entry)
                if len(indexed) >= WIKI_INDEX_MAX_NODES:
                    break
                if (item["type"].upper() == "FOLDER" or item["has_children"]) and depth + 1 < WIKI_INDEX_MAX_DEPTH:
                    queue.append((nid, rel_path, depth + 1))

        with self._cache_lock:
            self._wiki_index_cache = (self._clock.monotonic(), list(indexed))
        return indexed

    def search_wiki_docs(
        self,
        staff_id: str | None,
        *,
        query: str,
        folder: str | None = None,
        limit: int = 10,
        refresh: bool = False,
    ) -> dict[str, Any]:
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            raise ValueError("query is required")
        max_items = max(1, min(25, int(limit)))
        folder_filter = (folder or "").strip().lower()
        union_id = self.resolve_union_id(staff_id)

        all_nodes = self._get_wiki_tree_index(union_id, force_refresh=bool(refresh))
        candidates = all_nodes
        if folder_filter:
            candidates = [
                n for n in candidates
                if folder_filter in n["folder"].lower() or folder_filter in n["path"].lower()
            ]

        tokens = [t.lower() for t in re.split(r"[\s/,，、]+", cleaned_query) if t.strip()]
        query_lower = cleaned_query.lower()

        scored: list[tuple[int, dict[str, Any]]] = []
        for node in candidates:
            name_l = node["name"].lower()
            name_stem = name_l[:-5] if name_l.endswith(".adoc") else name_l
            path_l = node["path"].lower()
            folder_l = node["folder"].lower()
            is_file = node["type"].upper() != "FOLDER"

            score = 0
            if name_stem == query_lower or name_l == query_lower:
                score += 100
            elif query_lower in name_l:
                score += 70
            elif query_lower in path_l:
                score += 45

            if tokens:
                matched_tokens = sum(1 for tok in tokens if tok in path_l or tok in name_l or tok in folder_l)
                if matched_tokens == len(tokens):
                    score += 40
                elif matched_tokens > 0:
                    score += matched_tokens * 12

            if score > 0:
                if is_file:
                    score += 5
                scored.append((score, {**node, "match_source": "title_or_path"}))

        scored.sort(key=lambda pair: (-pair[0], pair[1]["path"]))
        results = [item for _, item in scored[:max_items]]

        # Fallback: scan root-level docs content (e.g.《工作台与项目状态约定》) if title/path search missed
        if not results:
            root_files = [
                n for n in candidates
                if n["folder"] == "根目录" and n["type"].upper() != "FOLDER"
            ][:4]
            for rf in root_files:
                try:
                    doc_data = self.read_wiki_doc(staff_id, node_id=rf["node_id"], max_chars=4000)
                except Exception:
                    continue
                body = str(doc_data.get("content") or "")
                body_l = body.lower()
                if query_lower in body_l or (tokens and all(tok in body_l for tok in tokens)):
                    pos = body_l.find(query_lower)
                    if pos < 0 and tokens:
                        pos = body_l.find(tokens[0])
                    start = max(0, pos - 60)
                    snippet = body[start : start + 200].replace("\n", " ").strip()
                    results.append({**rf, "match_source": "root_doc_content", "snippet": snippet})
                    if len(results) >= max_items:
                        break

        return {
            "query": cleaned_query,
            "folder": folder or "",
            "total_indexed": len(all_nodes),
            "count": len(results),
            "results": results,
        }

    @staticmethod
    def _markdown_to_doc_blocks(markdown: str) -> list[dict[str, Any]]:
        """Convert simple Markdown text into DingTalk suites/documents block elements."""
        blocks: list[dict[str, Any]] = []
        in_code = False
        code_lines: list[str] = []

        def _flush_code() -> None:
            if not code_lines:
                return
            text = "\n".join(code_lines).strip()
            code_lines.clear()
            if text:
                blocks.append({"blockType": "paragraph", "paragraph": {"text": text}})

        for raw_line in (markdown or "").splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                if in_code:
                    _flush_code()
                    in_code = False
                else:
                    in_code = True
                continue
            if in_code:
                code_lines.append(raw_line)
                continue
            if not stripped:
                continue
            m_head = re.match(r"^(#{1,6})\s+(.+)$", stripped)
            if m_head:
                level = str(min(6, len(m_head.group(1))))
                blocks.append({"blockType": "heading", "heading": {"level": level, "text": m_head.group(2).strip()}})
                continue
            m_ul = re.match(r"^[-*•]\s+(.+)$", stripped)
            if m_ul:
                blocks.append({"blockType": "unorderedList", "unorderedList": {"text": m_ul.group(1).strip()}})
                continue
            m_ol = re.match(r"^\d+\.\s+(.+)$", stripped)
            if m_ol:
                blocks.append({"blockType": "orderedList", "orderedList": {"text": m_ol.group(1).strip()}})
                continue
            blocks.append({"blockType": "paragraph", "paragraph": {"text": stripped}})

        _flush_code()
        return blocks

    def _append_blocks_to_doc(self, union_id: str, node_id: str, content: str) -> int:
        blocks = self._markdown_to_doc_blocks(content)
        if not blocks:
            return 0
        # Cap blocks per call to avoid long sequential API chains
        if len(blocks) > 40:
            merged_tail = "\n".join(
                str((b.get(b["blockType"]) or {}).get("text") or "")
                for b in blocks[39:]
            ).strip()
            blocks = [*blocks[:39], {"blockType": "paragraph", "paragraph": {"text": merged_tail}}]
        path = f"/v1.0/doc/suites/documents/{quote(node_id, safe='')}/blocks"
        appended = 0
        for blk in blocks:
            self._openapi_request(
                "POST",
                path,
                query={"operatorId": union_id},
                body={"element": blk},
            )
            appended += 1
        return appended

    def create_wiki_doc(
        self,
        staff_id: str | None,
        *,
        title: str,
        content: str = "",
        project_name: str | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a new Wiki document inside the configured workspace (never overwrites existing docs)."""
        cleaned_title = (title or "").strip()
        if not cleaned_title:
            raise ValueError("title is required")
        root_id = self._config.wiki_root_node_id.strip()
        if not root_id:
            raise ValueError("DINGTALK_WIKI_ROOT_NODE_ID is not configured")

        union_id = self.resolve_union_id(staff_id)
        workspace_id = self._resolve_wiki_workspace_id(union_id)

        target_parent_id = root_id
        target_folder_name = "根目录"
        if folder_id and folder_id.strip():
            fid = folder_id.strip()
            info = self._get_wiki_node_info(union_id, fid)
            if str(info.get("workspaceId") or "").strip() != workspace_id:
                return {
                    "error": "folder_outside_workspace",
                    "message": "目标目录不属于当前配置的「项目文档」知识库，拒绝写入。",
                }
            target_parent_id = fid
            target_folder_name = str(info.get("name") or fid)
        elif project_name and project_name.strip():
            root_nodes = self._list_wiki_children(union_id, root_id)
            needle = project_name.strip().lower()
            match = next((n for n in root_nodes if n["name"].lower() == needle), None)
            if match is None:
                match = next((n for n in root_nodes if needle in n["name"].lower()), None)
            if match is None:
                return {
                    "error": f"wiki_folder_not_found: {project_name}",
                    "available_folders": [n["name"] for n in root_nodes],
                }
            target_parent_id = match["node_id"]
            target_folder_name = match["name"]

        # No-overwrite safeguard: refuse if a doc with the same name already exists in target folder
        siblings = self._list_wiki_children(union_id, target_parent_id)
        norm_title = cleaned_title.lower()
        if norm_title.endswith(".adoc"):
            norm_title = norm_title[:-5]
        for sib in siblings:
            sib_norm = sib["name"].lower()
            if sib_norm.endswith(".adoc"):
                sib_norm = sib_norm[:-5]
            if sib_norm == norm_title:
                return {
                    "error": "doc_already_exists",
                    "existing_node_id": sib["node_id"],
                    "url": sib["url"],
                    "message": (
                        f"目录「{target_folder_name}」下已存在同名文档「{sib['name']}」，禁止直接覆盖。"
                        "如需补充内容请改用 append_wiki_doc；如需覆盖正文请先在对话中向主人确认。"
                    ),
                }

        body: dict[str, Any] = {
            "name": cleaned_title[:120],
            "docType": "DOC",
            "operatorId": union_id,
        }
        if target_parent_id != root_id:
            body["parentNodeId"] = target_parent_id

        resp = self._openapi_request(
            "POST",
            f"/v1.0/doc/workspaces/{quote(workspace_id, safe='')}/docs",
            body=body,
        )
        new_node_id = str(resp.get("nodeId") or resp.get("dentryUuid") or resp.get("docKey") or "").strip()
        doc_url = str(resp.get("url") or "").strip() or (
            f"https://alidocs.dingtalk.com/i/nodes/{new_node_id}" if new_node_id else ""
        )
        self._invalidate_wiki_cache()

        appended_blocks = 0
        append_error = ""
        if content.strip() and new_node_id:
            try:
                appended_blocks = self._append_blocks_to_doc(union_id, new_node_id, content)
            except DingTalkAPIError as exc:
                append_error = f"{exc.code}: {exc.message}"
            except Exception as exc:
                append_error = str(exc)[:200]

        result: dict[str, Any] = {
            "ok": True,
            "node_id": new_node_id,
            "title": cleaned_title,
            "folder": target_folder_name,
            "url": doc_url,
            "appended_blocks": appended_blocks,
        }
        if append_error:
            result["partial_success"] = True
            result["content_appended"] = False
            result["append_error"] = append_error
        else:
            result["content_appended"] = bool(content.strip())
        return result

    def append_wiki_doc(
        self,
        staff_id: str | None,
        *,
        node_id: str,
        content: str,
    ) -> dict[str, Any]:
        """Append Markdown blocks to the end of an existing Wiki doc (append-only, never overwrites/deletes)."""
        cleaned_id = (node_id or "").strip()
        if not cleaned_id:
            raise ValueError("node_id is required")
        cleaned_content = (content or "").strip()
        if not cleaned_content:
            raise ValueError("content is required")

        union_id = self.resolve_union_id(staff_id)
        workspace_id = self._resolve_wiki_workspace_id(union_id)
        node_info = self._get_wiki_node_info(union_id, cleaned_id)
        if not node_info:
            return {"error": f"wiki_node_not_found: {cleaned_id}"}
        if str(node_info.get("workspaceId") or "").strip() != workspace_id:
            return {
                "error": "node_outside_workspace",
                "message": "目标文档不属于当前配置的「项目文档」知识库，拒绝追加。",
            }
        if str(node_info.get("type") or "").upper() == "FOLDER":
            return {"error": "target_is_folder", "message": "目标是目录而非文档，无法追加正文。"}

        appended = self._append_blocks_to_doc(union_id, cleaned_id, cleaned_content)
        raw_url = str(node_info.get("url") or "").strip()
        return {
            "ok": True,
            "node_id": cleaned_id,
            "name": str(node_info.get("name") or ""),
            "url": raw_url or f"https://alidocs.dingtalk.com/i/nodes/{cleaned_id}",
            "appended_blocks": appended,
        }

    def create_and_deliver_chat_card(
        self,
        *,
        user_id: str,
        out_track_id: str,
        template_id: str,
        status_text: str = "正在思考…",
        summary: str = "Lumi 回复",
        auto_layout: bool = False,
    ) -> dict[str, Any]:
        """Deliver an initial AI streaming chat card (flowStatus=PROCESSING) in 1-on-1 robot chat."""
        summary_text = (summary or "Lumi 回复")[:80]
        auto_layout_cfg = json.dumps({"autoLayout": bool(auto_layout)}, separators=(",", ":"))
        body = {
            "cardTemplateId": template_id,
            "outTrackId": out_track_id,
            "cardData": {
                "cardParamMap": {
                    "config": auto_layout_cfg,
                    "autoLayout": "true" if auto_layout else "false",
                    "flowStatus": AI_CARD_STATUS_PROCESSING,
                    "status_text": status_text[:80],
                    "content": "",
                    "summary": summary_text,
                    "action_text": "",
                    "action_url": "",
                    "action_icon_l": "",
                    "action_icon_d": "",
                    "error_text": "",
                },
            },
            "openSpaceId": f"dtv1.card//IM_ROBOT.{user_id}",
            "imRobotOpenSpaceModel": {
                "supportForward": True,
                "notification": {
                    "notificationOff": True,
                },
            },
            "imRobotOpenDeliverModel": {
                "spaceType": "IM_ROBOT",
                "robotCode": self._config.robot_code or self._config.app_key or "",
            },
        }
        return self._openapi_request("POST", "/v1.0/card/instances/createAndDeliver", body=body)

    def update_chat_card(
        self,
        *,
        out_track_id: str,
        card_params: dict[str, str],
    ) -> dict[str, Any]:
        """Update AI chat card parameters/flowStatus via PUT /v1.0/card/instances."""
        body = {
            "outTrackId": out_track_id,
            "cardData": {
                "cardParamMap": {str(k): str(v) for k, v in card_params.items()},
            },
            "cardUpdateOptions": {
                "updateCardDataByKey": True,
                "updatePrivateDataByKey": True,
            },
        }
        return self._openapi_request("PUT", "/v1.0/card/instances", body=body)

    def stream_chat_card(
        self,
        *,
        out_track_id: str,
        content: str,
        is_finalize: bool = False,
        is_error: bool = False,
        key: str = "content",
        guid: str | None = None,
    ) -> dict[str, Any]:
        """Push full-replace streaming markdown content via PUT /v1.0/card/streaming."""
        body = {
            "outTrackId": out_track_id,
            "guid": guid or uuid.uuid4().hex,
            "key": key,
            "content": content,
            "isFull": True,
            "isFinalize": bool(is_finalize),
            "isError": bool(is_error),
        }
        return self._openapi_request("PUT", "/v1.0/card/streaming", body=body)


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
    msgtype: str = "markdown",
    timeout_seconds: float = 10.0,
) -> tuple[int, str]:
    """POST markdown or plain text reply to DingTalk sessionWebhook."""
    if not session_webhook.startswith("https://oapi.dingtalk.com/"):
        raise ValueError("Refusing to post reply to non-DingTalk sessionWebhook URL")
    if msgtype == "text":
        body: dict[str, Any] = {
            "msgtype": "text",
            "text": {
                "content": reply_text[:2000],
            },
        }
    else:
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


def ensure_markdown_table_blank_lines(text: str) -> str:
    """Ensure Markdown tables have a blank line before header rows so DingTalk renders them cleanly."""
    if not text or "|" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    in_fence = False
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence and i + 1 < len(lines):
            next_line = lines[i + 1]
            if (
                _TABLE_ROW_RE.match(line)
                and "|" in next_line
                and _TABLE_DIVIDER_RE.match(next_line)
                and i > 0
                and lines[i - 1].strip() != ""
                and not _TABLE_ROW_RE.match(lines[i - 1])
            ):
                out.append("")
        out.append(line)
    return "\n".join(out)


def _compact_markdown(text: str) -> str:
    """Trim trailing spaces, collapse runs of blank lines, drop leading/trailing blanks.

    Keeps one blank line between blocks (DingTalk needs it before tables and lists), so a
    model that pads 3-4 empty lines between sections no longer wastes half the card.
    """
    if not text:
        return text
    out: list[str] = []
    blank_run = 0
    in_fence = False
    for raw_line in text.split("\n"):
        line = raw_line.rstrip()
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
        if not in_fence and not line.strip():
            blank_run += 1
            if blank_run > 1:
                continue
            out.append("")
            continue
        blank_run = 0
        out.append(line)
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def normalize_chat_markdown(text: str) -> str:
    """Normalize Markdown for DingTalk mobile & desktop readability (compact headings + valid tables)."""
    if not text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in lines:
        stripped = line.lstrip()
        if not in_fence and (stripped.startswith("```") or stripped.startswith("~~~")):
            in_fence = True
            fence_marker = stripped[:3]
            out.append(line)
            continue
        if in_fence and stripped.startswith(fence_marker):
            in_fence = False
            fence_marker = ""
            out.append(line)
            continue
        if not in_fence:
            m = _HEADING_RE.match(line)
            if m:
                heading_body = m.group(1).strip()
                if heading_body.startswith("**") and heading_body.endswith("**") and len(heading_body) > 4:
                    out.append(heading_body)
                else:
                    out.append(f"**{heading_body}**")
                continue
        out.append(line)
    return _compact_markdown(ensure_markdown_table_blank_lines("\n".join(out)))


def sanitize_streaming_markdown(text: str) -> str:
    """Close/trim incomplete Markdown & HTML fragments on intermediate streaming frames."""
    normalized = normalize_chat_markdown(text)
    if not normalized:
        return normalized

    lines = normalized.split("\n")
    in_fence = False
    fence_marker = ""
    non_fence_chunks: list[str] = []
    for line in lines:
        stripped = line.lstrip()
        if not in_fence and (stripped.startswith("```") or stripped.startswith("~~~")):
            in_fence = True
            fence_marker = stripped[:3]
            continue
        if in_fence and stripped.startswith(fence_marker):
            in_fence = False
            fence_marker = ""
            continue
        if not in_fence:
            non_fence_chunks.append(line)

    if in_fence:
        # Close the open fenced code block cleanly so raw backticks never leak mid-stream.
        # Drop an incomplete opening fence line with zero code body only if nothing else exists? No, keep it closed.
        return f"{normalized}\n{fence_marker}"

    # Outside code fences: hold back an incomplete trailing table header/divider line if prior text exists
    if len(lines) >= 2:
        last = lines[-1]
        prev = lines[-2]
        last_s = last.strip()
        prev_is_table = bool(prev.strip()) and ("|" in prev) and bool(_TABLE_ROW_RE.match(prev))
        if last_s.startswith("|"):
            # Either partial header (prev not table) or partial divider row
            if (not prev_is_table) or _TABLE_DIVIDER_RE.match(last) or set(last_s) <= set("|-: "):
                lines = lines[:-1]
                normalized = "\n".join(lines)

    # Clean incomplete trailing HTML tag or Markdown link on the last line
    last_nl = normalized.rfind("\n")
    prefix = normalized[: last_nl + 1] if last_nl >= 0 else ""
    tail = normalized[last_nl + 1 :] if last_nl >= 0 else normalized

    tail = _TRAILING_INCOMPLETE_TAG_RE.sub("", tail)
    tail = _TRAILING_INCOMPLETE_LINK_RE.sub(r"\1", tail)

    # Balance inline code backticks on tail line
    if tail.count("`") % 2 == 1:
        if tail.endswith("`"):
            tail = tail[:-1]
        else:
            tail += "`"

    # Balance ** and ~~ outside inline code segments on tail line
    code_free = re.sub(r"`[^`]*`", "", tail)
    if code_free.count("**") % 2 == 1:
        if tail.endswith("**"):
            tail = tail[:-2]
        elif tail.endswith("*"):
            tail = tail[:-1] + "**"
        else:
            tail += "**"
    elif tail.endswith("*") and not tail.endswith("**"):
        # Avoid flashing a lone first '*' of an upcoming '**'
        if code_free.count("*") % 2 == 1:
            tail = tail[:-1]

    code_free = re.sub(r"`[^`]*`", "", tail)
    if code_free.count("~~") % 2 == 1:
        if tail.endswith("~~"):
            tail = tail[:-2]
        else:
            tail += "~~"
    elif tail.endswith("~") and not tail.endswith("~~"):
        tail = tail[:-1]

    result = prefix + tail

    # Close any unclosed <font> tags outside code fences
    non_fence_text = "\n".join(non_fence_chunks)
    unclosed_fonts = len(_OPEN_FONT_RE.findall(non_fence_text)) - len(_CLOSE_FONT_RE.findall(non_fence_text))
    if unclosed_fonts > 0:
        result += "</font>" * unclosed_fonts

    return result


def _line_visual_width(line: str) -> int:
    """Estimate horizontal visual width (CJK/wide char = 2, ASCII = 1)."""
    return sum(2 if ord(ch) > 127 else 1 for ch in line)


def is_short_plain_reply(text: str) -> bool:
    """Return True when text is a short plain message (1-3 short lines, no Markdown) best sent as a native text bubble."""
    if not text:
        return False
    stripped = text.strip()
    if not stripped or len(stripped) > 80:
        return False
    lines = stripped.splitlines()
    if len(lines) > 3:
        return False
    if any(tok in stripped for tok in ("```", "~~~", "`", "**", "~~", "|", "](", "<font", "<br")):
        return False
    for line in lines:
        s = line.strip()
        if s.startswith(("#", ">", "- ", "* ", "1. ")):
            return False
        if _line_visual_width(s) > 52:
            return False
    return True


def needs_wide_card_layout(text: str) -> bool:
    """Return True only when reply genuinely needs horizontal width (tables, code, long lines, or long prose)."""
    if not text:
        return False
    stripped = text.strip()
    if len(stripped) >= 260:
        return True
    if "```" in stripped or "~~~" in stripped:
        return True
    for line in stripped.splitlines():
        s = line.strip()
        if "|" in line and (_TABLE_DIVIDER_RE.match(line) or (s.startswith("|") and s.count("|") >= 2)):
            return True
        if _line_visual_width(s) >= 64:
            return True
    return False


def _summarize_reply(text: str, *, default: str = "Lumi 回复", max_len: int = 60) -> str:
    """Extract a clean single-line summary for card conversation previews."""
    for raw_line in text.splitlines():
        cleaned = re.sub(r"^[#>*\-\s`]+", "", raw_line).strip()
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
        cleaned = cleaned.replace("**", "").replace("`", "").strip()
        if cleaned and not set(cleaned) <= set("|-: "):
            return cleaned[:max_len]
    return default


def parse_sse_chat_stream(
    lines: Iterable[bytes | str],
    *,
    on_text_delta: Callable[[str, str], None] | None = None,
    cancel_event: Any | None = None,
) -> dict[str, Any]:
    """Parse an OpenAI-compatible SSE chat completion stream (content deltas + incremental tool_calls).

    ``cancel_event`` (a threading.Event) aborts reading early when set, so a
    long generation can be interrupted without waiting for the model to finish.
    """
    content_parts: list[str] = []
    tool_calls_by_index: dict[int, dict[str, Any]] = {}
    emitted_text = False

    for raw_line in lines:
        if cancel_event is not None and cancel_event.is_set():
            raise _TurnCancelled()
        line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
        line = line.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if not data_str or data_str == "[DONE]":
            if data_str == "[DONE]":
                break
            continue
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(chunk, dict):
            continue
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        choice0 = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice0.get("delta") if isinstance(choice0.get("delta"), dict) else {}

        delta_tcs = delta.get("tool_calls")
        if isinstance(delta_tcs, list):
            for idx_fallback, tc in enumerate(delta_tcs):
                if not isinstance(tc, dict):
                    continue
                idx = tc.get("index")
                if not isinstance(idx, int):
                    idx = idx_fallback
                slot = tool_calls_by_index.get(idx)
                if slot is None:
                    slot = {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    }
                    tool_calls_by_index[idx] = slot
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                if tc.get("type"):
                    slot["type"] = str(tc["type"])
                fn = tc.get("function")
                if isinstance(fn, dict):
                    if fn.get("name"):
                        slot["function"]["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += str(fn["arguments"])

        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            content_parts.append(piece)
            if on_text_delta is not None:
                full_so_far = "".join(content_parts)
                if emitted_text or full_so_far.strip():
                    emitted_text = True
                    on_text_delta(piece, full_so_far)

    assembled_tool_calls = [tool_calls_by_index[k] for k in sorted(tool_calls_by_index)]
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts),
    }
    if assembled_tool_calls:
        msg["tool_calls"] = assembled_tool_calls
    return {"choices": [{"message": msg}]}


class OpenAIChatClient:
    """Minimal stdlib OpenAI-compatible Chat Completions client with tool calling and SSE streaming."""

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

    def _build_request(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
    ) -> urllib.request.Request:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.3,
            "max_tokens": 512000,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if stream:
            payload["stream"] = True

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        if stream:
            headers["Accept"] = "text/event-stream"

        return urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        req = self._build_request(messages, tools=tools, stream=False)
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def stream_complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        on_text_delta: Callable[[str, str], None] | None = None,
        cancel_event: Any | None = None,
    ) -> dict[str, Any]:
        """Stream a chat completion via SSE, assembling tool_calls and forwarding text deltas."""
        req = self._build_request(messages, tools=tools, stream=True)
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype and "text/event-stream" not in ctype:
                parsed = json.loads(resp.read().decode("utf-8"))
                choices = parsed.get("choices") if isinstance(parsed, dict) else None
                if on_text_delta is not None and isinstance(choices, list) and choices:
                    msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
                    if isinstance(msg, dict) and not msg.get("tool_calls"):
                        text = str(msg.get("content") or "")
                        if text.strip():
                            on_text_delta(text, text)
                return parsed if isinstance(parsed, dict) else {"choices": []}
            return parse_sse_chat_stream(resp, on_text_delta=on_text_delta, cancel_event=cancel_event)


WIDE_PREFER_TOOLS = frozenset(
    {
        "list_projects",
        "read_wiki_doc",
        "search_wiki_docs",
        "get_notify_status",
        "inspect_runtime_status",
        "probe_service_health",
        "read_service_logs",
        "get_repo_activity",
    }
)


class ChatCardSession:
    """Manages a single DingTalk AI streaming chat card lifecycle with non-blocking coalesced updates."""

    def __init__(
        self,
        *,
        cloud: DingTalkCloudClient,
        config: DingTalkConfig,
        user_id: str,
        template_id: str,
        throttle_seconds: float = 0.5,
        min_chars: int = 0,
        promote_delay_seconds: float = 0.45,
        has_webhook_fallback: bool = False,
        async_stream: bool = True,
        monotonic_fn: Callable[[], float] | None = None,
        icon_base_url: str = DEFAULT_ICON_BASE_URL,
        out_track_id: str | None = None,
    ) -> None:
        self._cloud = cloud
        self._config = config
        self._user_id = user_id
        self._template_id = template_id
        self._throttle_seconds = max(0.0, throttle_seconds)
        self._min_chars = max(0, min_chars)
        self._promote_delay_seconds = max(0.0, promote_delay_seconds)
        self._has_webhook_fallback = has_webhook_fallback
        self._async_stream = async_stream
        self._monotonic = monotonic_fn or time.monotonic
        self._icon_base_url = icon_base_url.rstrip("/")

        self.out_track_id = out_track_id or f"lumi-chat-{uuid.uuid4().hex[:20]}"
        self.started = False
        self.start_failed = False
        self.flow_status = AI_CARD_STATUS_PROCESSING
        self.has_streamed = False
        self.tool_used = False
        self._wide_layout = False
        self._prefer_wide = False
        self._first_delta_ts: float | None = None
        self._last_status_text = "正在思考…"
        self._last_flush_ts = 0.0
        self._last_sent_text = ""
        # (priority, label, url, icon_key)
        self._action: tuple[int, str, str, str] | None = None

        # Non-blocking coalescing background flusher state
        self._state_lock = threading.Lock()
        self._pending_raw: str | None = None
        self._closing = False
        self._wake = threading.Event()
        self._flusher_thread: threading.Thread | None = None

    @property
    def has_action(self) -> bool:
        return self._action is not None

    @staticmethod
    def _layout_params(wide: bool) -> dict[str, str]:
        return {
            "config": json.dumps({"autoLayout": bool(wide)}, separators=(",", ":")),
            "autoLayout": "true" if wide else "false",
        }

    def resume_existing(self) -> None:
        """Attach to an existing card without recreating its OpenAPI instance."""
        self.started = True
        self.flow_status = AI_CARD_STATUS_PROCESSING

    def start(self, status_text: str = "正在思考…", *, auto_layout: bool = False) -> None:
        self._last_status_text = status_text
        self._wide_layout = bool(auto_layout)
        self._cloud.create_and_deliver_chat_card(
            user_id=self._user_id,
            out_track_id=self.out_track_id,
            template_id=self._template_id,
            status_text=status_text,
            summary="Lumi 回复",
            auto_layout=self._wide_layout,
        )
        self.started = True
        self.flow_status = AI_CARD_STATUS_PROCESSING

    def ensure_started(self, status_text: str = "正在思考…", *, auto_layout: bool = False) -> bool:
        """Lazily create & deliver the AI Card on first promotion trigger."""
        if self.started:
            return True
        if self.start_failed:
            return False
        try:
            self.start(status_text=status_text, auto_layout=auto_layout)
            return True
        except Exception as exc:
            self.start_failed = True
            logger.warning(
                "Failed to deliver AI chat card (will fall back to sessionWebhook if available): %s",
                exc,
            )
            return False

    def mark_tool_used(self, tool_name: str = "", status_text: str = "正在查询数据…") -> None:
        """Mark that this turn invoked tools and lazily deliver the AI Card."""
        self.tool_used = True
        prefer_wide = tool_name in WIDE_PREFER_TOOLS
        if prefer_wide:
            self._prefer_wide = True
        if not self.started:
            self.ensure_started(status_text=status_text, auto_layout=prefer_wide)

    def set_status(self, status_text: str) -> None:
        if not self.started or self.flow_status != AI_CARD_STATUS_PROCESSING:
            return
        cleaned = status_text.strip()
        if not cleaned or cleaned == self._last_status_text:
            return
        self._last_status_text = cleaned
        params: dict[str, str] = {
            "flowStatus": AI_CARD_STATUS_PROCESSING,
            "status_text": cleaned[:80],
        }
        if self._prefer_wide and not self._wide_layout:
            self._wide_layout = True
            params.update(self._layout_params(True))
        try:
            self._cloud.update_chat_card(
                out_track_id=self.out_track_id,
                card_params=params,
            )
        except Exception as exc:
            logger.warning("Failed to update chat card status (%s): %s", self.out_track_id, exc)

    def push_progress(self, text: str) -> None:
        """Show a visible progress line on the card during long tool/LLM phases.

        Unlike set_status (a small grey status line that is easy to miss), this
        writes into the streaming content channel so the user sees movement.
        It is a placeholder: once the model starts emitting real text it is
        overwritten by normal streaming frames.
        """
        if self.start_failed or not self.started or self.has_streamed:
            return
        cleaned = (text or "").strip()[:80]
        if not cleaned or cleaned == self._last_status_text:
            return
        self._last_status_text = cleaned
        try:
            self._cloud.stream_chat_card(
                out_track_id=self.out_track_id,
                content=f"⏳ {cleaned}",
                is_finalize=False,
                is_error=False,
            )
        except Exception as exc:
            logger.warning("Failed to push chat card progress (%s): %s", self.out_track_id, exc)

    def finish_cancelled(self) -> None:
        """Mark the card as a user-cancelled reply instead of a failure."""
        self._stop_flusher()
        if not self.started:
            return
        text = "已停止。"
        try:
            self._cloud.stream_chat_card(
                out_track_id=self.out_track_id,
                content=text,
                is_finalize=True,
                is_error=False,
            )
        except Exception as exc:
            logger.warning("Failed to finalize cancelled chat card (%s): %s", self.out_track_id, exc)
        last_msg_i18n = json.dumps({"ZH_CN": text, "zh_CN": text}, ensure_ascii=False)
        params = {
            **self._layout_params(self._wide_layout),
            "flowStatus": AI_CARD_STATUS_FINISHED,
            "content": text,
            "summary": text,
            "sys_lastMessageI18n": last_msg_i18n,
            **self._action_params(),
        }
        self._cloud.update_chat_card(out_track_id=self.out_track_id, card_params=params)
        self.flow_status = AI_CARD_STATUS_FINISHED

    def record_tool_action(self, tool_name: str, result: dict[str, Any]) -> None:
        """Record at most one restrained link button when AI Table or Wiki was actually accessed."""
        if not isinstance(result, dict) or result.get("error"):
            return

        candidate: tuple[int, str, str, str] | None = None
        if tool_name in ("read_wiki_doc", "create_wiki_doc", "append_wiki_doc"):
            url = str(result.get("url") or "").strip()
            node_id = str(result.get("node_id") or "").strip()
            if not url and node_id:
                url = f"https://alidocs.dingtalk.com/i/nodes/{node_id}"
            if url:
                label = "查看文档" if tool_name != "read_wiki_doc" else "查看原文"
                candidate = (3, label, url, "btn-detail")
        elif tool_name in ("list_projects", "update_project_progress", "create_or_update_project"):
            base_id = self._config.projects_base_id.strip()
            sheet_id = self._config.projects_sheet_id.strip()
            if base_id:
                if sheet_id:
                    url = f"https://alidocs.dingtalk.com/i/nodes/{base_id}?iframeQuery=entrance%3Ddata%26sheetId%3D{sheet_id}"
                else:
                    url = f"https://alidocs.dingtalk.com/i/nodes/{base_id}"
                candidate = (2, "打开项目清单", url, "btn-link")
        elif tool_name == "search_wiki_docs":
            results = result.get("results")
            if isinstance(results, list) and results and isinstance(results[0], dict):
                top_url = str(results[0].get("url") or "").strip()
                if top_url:
                    candidate = (2, "查看命中文档", top_url, "btn-detail")
        elif tool_name == "list_wiki_docs":
            folder_id = str(result.get("folder_id") or "").strip()
            if folder_id:
                candidate = (1, "打开知识库", f"https://alidocs.dingtalk.com/i/nodes/{folder_id}", "btn-detail")
        elif tool_name == "get_repo_activity":
            repo_name = str(result.get("repo") or "").strip()
            if repo_name and "/" in repo_name:
                candidate = (1, "打开 GitHub", f"https://github.com/{repo_name}", "btn-link")

        if candidate is None:
            return
        if self._action is None or candidate[0] >= self._action[0]:
            self._action = candidate

    def _action_params(self) -> dict[str, str]:
        if self._action is None:
            return {
                "action_text": "",
                "action_url": "",
                "action_icon_l": "",
                "action_icon_d": "",
            }
        _, label, url, icon_key = self._action
        return {
            "action_text": label,
            "action_url": url,
            "action_icon_l": f"{self._icon_base_url}/{icon_key}-light.png?v={ICON_ASSET_VERSION}",
            "action_icon_d": f"{self._icon_base_url}/{icon_key}-dark.png?v={ICON_ASSET_VERSION}",
        }

    def _ensure_flusher_started(self) -> None:
        if not self._async_stream:
            return
        with self._state_lock:
            if self._flusher_thread is not None or self._closing:
                return
            t = threading.Thread(
                target=self._flusher_loop,
                name="xlumi-card-stream",
                daemon=True,
            )
            self._flusher_thread = t
            t.start()

    def _stop_flusher(self) -> None:
        with self._state_lock:
            self._closing = True
            self._pending_raw = None
            t = self._flusher_thread
        self._wake.set()
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=5.0)

    def _flusher_loop(self) -> None:
        while True:
            self._wake.wait(timeout=0.1)
            self._wake.clear()
            with self._state_lock:
                if self._closing:
                    return
                raw = self._pending_raw
            if not raw:
                continue
            now = self._monotonic()
            # Wait briefly before very first flush so fast LLM bursts finish in 1 shot without queued typing lag
            if not self.has_streamed:
                first_ts = self._first_delta_ts or now
                wait_left = self._promote_delay_seconds - (now - first_ts)
                if wait_left > 0.01:
                    self._wake.wait(timeout=min(wait_left, 0.15))
                    continue
            else:
                wait_left = self._throttle_seconds - (now - self._last_flush_ts)
                if wait_left > 0.01:
                    self._wake.wait(timeout=min(wait_left, 0.15))
                    continue
            with self._state_lock:
                if self._closing:
                    return
                latest = self._pending_raw
                self._pending_raw = None
            if latest:
                self._flush_text_sync(latest, force_time_check=False)

    def _flush_text_sync(self, full_text: str, *, force_time_check: bool = True) -> None:
        if self.start_failed or not full_text or not full_text.strip():
            return
        fixed = sanitize_streaming_markdown(full_text)
        if not fixed.strip():
            return
        now = self._monotonic()

        if not self.started:
            if self._first_delta_ts is None:
                self._first_delta_ts = now
            if self._has_webhook_fallback and not self._prefer_wide:
                if is_short_plain_reply(full_text) and (now - self._first_delta_ts) < self._promote_delay_seconds:
                    return
            want_wide = self._prefer_wide or needs_wide_card_layout(fixed)
            if not self.ensure_started(status_text="正在整理回复…", auto_layout=want_wide):
                return

        if not self.has_streamed:
            if self._first_delta_ts is None:
                self._first_delta_ts = now
            want_wide = self._wide_layout or self._prefer_wide or needs_wide_card_layout(fixed)
            if force_time_check and not want_wide and (now - self._first_delta_ts) < 0.35:
                return

            self.flow_status = AI_CARD_STATUS_INPUTING
            if want_wide:
                self._wide_layout = True
            update_params: dict[str, str] = {
                "flowStatus": AI_CARD_STATUS_INPUTING,
                **self._layout_params(self._wide_layout),
            }
            try:
                self._cloud.update_chat_card(
                    out_track_id=self.out_track_id,
                    card_params=update_params,
                )
            except Exception as exc:
                logger.warning("Failed to switch chat card to INPUTING (%s): %s", self.out_track_id, exc)
            try:
                self._cloud.stream_chat_card(
                    out_track_id=self.out_track_id,
                    content=fixed,
                    is_finalize=False,
                    is_error=False,
                )
                self.has_streamed = True
                self._last_flush_ts = now
                self._last_sent_text = fixed
            except Exception as exc:
                logger.warning("Failed initial chat card streaming push (%s): %s", self.out_track_id, exc)
            return

        if fixed == self._last_sent_text:
            return
        if force_time_check:
            elapsed = now - self._last_flush_ts
            delta_chars = len(fixed) - len(self._last_sent_text)
            if elapsed < self._throttle_seconds and (self._min_chars <= 0 or delta_chars < self._min_chars):
                return

        try:
            self._cloud.stream_chat_card(
                out_track_id=self.out_track_id,
                content=fixed,
                is_finalize=False,
                is_error=False,
            )
            self._last_flush_ts = now
            self._last_sent_text = fixed
        except Exception as exc:
            logger.warning("Failed chat card streaming update (%s): %s", self.out_track_id, exc)

    def push_text(self, full_text: str) -> None:
        if self.start_failed or not full_text or not full_text.strip():
            return
        if not self._async_stream:
            self._flush_text_sync(full_text, force_time_check=True)
            return
        with self._state_lock:
            if self._closing:
                return
            if self._first_delta_ts is None:
                self._first_delta_ts = self._monotonic()
            self._pending_raw = full_text
        self._ensure_flusher_started()
        self._wake.set()

    def finish(self, final_text: str) -> None:
        self._stop_flusher()
        if not self.started:
            return
        fixed = normalize_chat_markdown(final_text.strip() or "（无文本回复）")
        if not self._wide_layout and needs_wide_card_layout(fixed):
            self._wide_layout = True
        if not self.has_streamed:
            try:
                self._cloud.update_chat_card(
                    out_track_id=self.out_track_id,
                    card_params={
                        "flowStatus": AI_CARD_STATUS_INPUTING,
                        **self._layout_params(self._wide_layout),
                    },
                )
            except Exception as exc:
                logger.warning("Failed to switch chat card to INPUTING before finalize (%s): %s", self.out_track_id, exc)
        try:
            self._cloud.stream_chat_card(
                out_track_id=self.out_track_id,
                content=fixed,
                is_finalize=True,
                is_error=False,
            )
            self.has_streamed = True
        except Exception as exc:
            logger.warning("Failed to finalize streaming channel (%s): %s", self.out_track_id, exc)

        summary_text = _summarize_reply(fixed)
        last_msg_i18n = json.dumps({"ZH_CN": summary_text, "zh_CN": summary_text}, ensure_ascii=False)
        params = {
            **self._layout_params(self._wide_layout),
            "flowStatus": AI_CARD_STATUS_FINISHED,
            "content": fixed,
            "summary": summary_text,
            "sys_lastMessageI18n": last_msg_i18n,
            **self._action_params(),
        }
        self._cloud.update_chat_card(out_track_id=self.out_track_id, card_params=params)
        self.flow_status = AI_CARD_STATUS_FINISHED

    def fail(self, error_text: str) -> None:
        self._stop_flusher()
        if not self.started:
            return
        cleaned = (error_text or "处理回复时发生异常，请稍后重试。").strip()[:300]
        if self.has_streamed:
            try:
                self._cloud.stream_chat_card(
                    out_track_id=self.out_track_id,
                    content=self._last_sent_text or cleaned,
                    is_finalize=True,
                    is_error=True,
                )
            except Exception:
                pass
        last_msg_i18n = json.dumps({"ZH_CN": "Lumi 回复失败", "zh_CN": "Lumi 回复失败"}, ensure_ascii=False)
        self._cloud.update_chat_card(
            out_track_id=self.out_track_id,
            card_params={
                **self._layout_params(self._wide_layout),
                "flowStatus": AI_CARD_STATUS_FAILED,
                "error_text": cleaned,
                "summary": "Lumi 回复失败",
                "sys_lastMessageI18n": last_msg_i18n,
                "action_text": "",
                "action_url": "",
                "action_icon_l": "",
                "action_icon_d": "",
            },
        )
        self.flow_status = AI_CARD_STATUS_FAILED


class BotChatHandler:
    """Handles DingTalk robot private chat callbacks with local SQLite + DingTalk AI Table/Todo/Wiki tools."""

    def __init__(
        self,
        *,
        config: AppConfig,
        get_status_fn: Callable[[int], dict[str, Any]],
        cloud_client: DingTalkCloudClient | None = None,
        ops_probes: OpsProbeService | None = None,
        wb2api_client: Wb2apiPanelClient | None = None,
        wb2api_ops: Wb2apiOps | None = None,
        llm_client: OpenAIChatClient | None = None,
        reply_fn: Callable[[str, str], tuple[int, str]] | None = None,
        max_history_messages: int = 20,
        session_ttl_seconds: float = 1800.0,
        stream_throttle_seconds: float = 0.5,
        stream_min_chars: int = 0,
        async_card_stream: bool | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        store: Any | None = None,
    ) -> None:
        self.config = config
        self._get_status = get_status_fn
        self._store = store
        self._cloud = cloud_client or DingTalkCloudClient(
            config=config.dingtalk,
            tz_offset_hours=config.display_tz_offset_hours,
        )
        self._ops = ops_probes or OpsProbeService(config)
        self._wb2api = wb2api_client or Wb2apiPanelClient(
            config.wb2api,
            tz_offset_hours=config.display_tz_offset_hours,
        )
        self._wb2api_ops = wb2api_ops
        self._llm = llm_client or OpenAIChatClient(
            base_url=config.llm_base_url,
            api_key=config.llm_api_key,
            model=config.llm_model,
            timeout_seconds=config.bot_chat_timeout_seconds,
        )
        self._custom_reply_fn = reply_fn is not None
        self._reply_fn = reply_fn or (lambda url, text: send_session_webhook_reply(url, text))
        self._max_history_messages = max_history_messages
        self._session_ttl_seconds = session_ttl_seconds
        self._stream_throttle_seconds = stream_throttle_seconds
        self._stream_min_chars = stream_min_chars
        self._async_card_stream = (monotonic_fn is None) if async_card_stream is None else bool(async_card_stream)
        self._monotonic = monotonic_fn or time.monotonic
        self._lock = threading.Lock()
        self._seen_msg_ids: collections.deque[str] = collections.deque(maxlen=256)
        self._sessions: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # 每个用户当前正在生成的 turn；cancel_current_turn 置位后由生成循环检查中止。
        self._active_turns: dict[str, threading.Event] = {}

    def _is_cancel_command(self, text: str) -> bool:
        return text.strip().lower() in CANCEL_COMMANDS

    def cancel_current_turn(self, user_id: str) -> bool:
        """Request cancellation of this user's in-flight turn. Returns True if one was running."""
        with self._lock:
            event = self._active_turns.get(user_id)
        if event is None:
            return False
        event.set()
        return True

    @staticmethod
    def _raise_if_cancelled(event: threading.Event) -> None:
        if event.is_set():
            raise _TurnCancelled()

    def _is_duplicate_msg(self, msg_id: str) -> bool:
        if not msg_id:
            return False
        with self._lock:
            if msg_id in self._seen_msg_ids:
                return True
            self._seen_msg_ids.append(msg_id)
            return False

    def _get_history(self, user_id: str) -> list[dict[str, Any]]:
        now = self._monotonic()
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
            self._sessions[user_id] = (self._monotonic(), trimmed)

    def _clear_history(self, user_id: str) -> None:
        with self._lock:
            self._sessions.pop(user_id, None)

    def _run_wb2api_op(self, args: dict[str, Any]) -> dict[str, Any]:
        """wb2api 写操作入口：未确认只做预检，账号歧义回候选而不是猜。"""
        if self._wb2api_ops is None:
            return {
                "error": "wb2api_ops_unavailable",
                "message": "当前进程没有挂 wb2api 操作层（只有 serve 下的 worker 才带调度表）。",
            }
        action = str(args.get("action") or "").strip().lower()
        confirm = args.get("confirm") is True
        raw_days = args.get("days")
        days = int(raw_days) if raw_days is not None and str(raw_days).strip() != "" else None
        account = str(args.get("account") or "").strip()
        reason = str(args.get("reason") or "").strip()
        raw_steps = args.get("steps")
        steps = [str(item).strip() for item in raw_steps if str(item).strip()] if isinstance(raw_steps, list) else None
        try:
            if action == "automation":
                return self._wb2api_ops.automation(confirm=confirm, steps=steps)
            if action == "automation_status":
                return self._wb2api_ops.automation_status()
            if action == "pause_account":
                return self._wb2api_ops.pause_account(
                    account=account,
                    days=3 if days is None else days,
                    confirm=confirm,
                    reason=reason,
                )
            if action == "resume_account":
                return self._wb2api_ops.resume_account(account=account, confirm=confirm)
            if action == "scheduled":
                return self._wb2api_ops.list_scheduled()
            if action == "burn_expiring":
                return self._wb2api_ops.burn_expiring(
                    days=0 if days is None else days,
                    confirm=confirm,
                )
            if action == "revert":
                return self._wb2api_ops.revert(confirm=confirm)
            return {"error": f"unknown_action: {action}"}
        except Wb2apiOpsError as exc:
            payload: dict[str, Any] = {"error": "wb2api_ops_rejected", "message": str(exc)}
            if exc.candidates:
                payload["candidates"] = exc.candidates
            return payload
        except Wb2apiError as exc:
            return {"error": "wb2api_unavailable", "message": str(exc), "panel_status": exc.status}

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
            if name == "search_wiki_docs":
                query = str(args.get("query") or "").strip()
                folder = str(args.get("folder") or "").strip() or None
                limit = max(1, min(25, int(args.get("limit", 10))))
                refresh = bool(args.get("refresh", False))
                return self._cloud.search_wiki_docs(
                    user_id,
                    query=query,
                    folder=folder,
                    limit=limit,
                    refresh=refresh,
                )
            if name == "create_wiki_doc":
                title = str(args.get("title") or "").strip()
                content = str(args.get("content") or "")
                project_name = str(args.get("project_name") or "").strip() or None
                folder_id = str(args.get("folder_id") or "").strip() or None
                return self._cloud.create_wiki_doc(
                    user_id,
                    title=title,
                    content=content,
                    project_name=project_name,
                    folder_id=folder_id,
                )
            if name == "append_wiki_doc":
                node_id = str(args.get("node_id") or "").strip()
                content = str(args.get("content") or "")
                return self._cloud.append_wiki_doc(user_id, node_id=node_id, content=content)
            if name == "get_wb2api_status":
                scope = str(args.get("scope") or "credits").strip() or "credits"
                raw_hours = args.get("hours")
                hours: int | None = None
                if raw_hours is not None and str(raw_hours).strip() != "":
                    hours = max(1, min(1440, int(raw_hours)))
                account = str(args.get("account") or "").strip() or None
                return self._wb2api.query(scope=scope, hours=hours, account=account)
            if name == "operate_wb2api":
                return self._run_wb2api_op(args)
            if name == "inspect_runtime_status":
                pid = str(args.get("project_id") or "").strip() or None
                include_host = bool(args.get("include_host", True))
                return self._ops.inspect_runtime_status(project_id=pid, include_host=include_host)
            if name == "probe_service_health":
                pid = str(args.get("project_id") or "").strip() or None
                url = str(args.get("url") or "").strip() or None
                return self._ops.probe_service_health(project_id=pid, url=url)
            if name == "read_service_logs":
                source = str(args.get("source") or "").strip() or None
                pid = str(args.get("project_id") or "").strip() or None
                lines = int(args.get("lines", 50))
                keyword = str(args.get("keyword") or "").strip() or None
                max_chars = int(args.get("max_chars", 4000))
                return self._ops.read_service_logs(
                    source=source,
                    project_id=pid,
                    lines=lines,
                    keyword=keyword,
                    max_chars=max_chars,
                )
            if name == "get_repo_activity":
                pid = str(args.get("project_id") or "").strip() or None
                repo = str(args.get("repo") or "").strip() or None
                limit = int(args.get("limit", 5))
                return self._ops.get_repo_activity(project_id=pid, repo=repo, limit=limit)
            if name == "restart_runtime_service":
                target = str(args.get("target") or "").strip()
                target_type = str(args.get("target_type") or "auto").strip()
                confirm = args.get("confirm") is True
                reason = str(args.get("reason") or "").strip()
                return self._ops.restart_runtime_service(
                    target=target,
                    target_type=target_type,
                    confirm=confirm,
                    reason=reason,
                )
            if name == "rerun_failed_workflow":
                pid = str(args.get("project_id") or "").strip() or None
                repo = str(args.get("repo") or "").strip() or None
                raw_run_id = args.get("run_id")
                run_id = int(raw_run_id) if raw_run_id is not None and str(raw_run_id).strip() != "" else None
                confirm = args.get("confirm") is True
                return self._ops.rerun_failed_workflow(
                    project_id=pid,
                    repo=repo,
                    run_id=run_id,
                    confirm=confirm,
                )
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

    def _call_llm(
        self,
        messages: list[dict[str, Any]],
        *,
        stream: bool,
        on_text_delta: Callable[[str, str], None] | None,
        cancel_event: Any | None = None,
    ) -> dict[str, Any]:
        if stream and hasattr(self._llm, "stream_complete"):
            return self._llm.stream_complete(
                messages,
                tools=BOT_TOOL_DEFINITIONS,
                on_text_delta=on_text_delta,
                cancel_event=cancel_event,
            )
        return self._llm.complete(messages, tools=BOT_TOOL_DEFINITIONS)

    @staticmethod
    def _is_reset_command(text: str) -> bool:
        return text.strip().lower() in ("/reset", "/clear", "清空对话", "重置对话")

    def _run_chat_turn(
        self,
        user_id: str,
        user_text: str,
        *,
        card: ChatCardSession | None = None,
        resume_snapshot: dict[str, Any] | None = None,
    ) -> tuple[str, bool]:
        """Run multi-step tool-calling chat completion. Returns (reply_text, is_error)."""
        cleaned = user_text.strip()
        if resume_snapshot is not None:
            current_user = next((m for m in reversed(resume_snapshot["messages"]) if m.get("role") == "user"), None)
            cleaned = str((current_user or {}).get("content") or cleaned)
        if self._is_reset_command(cleaned):
            self._clear_history(user_id)
            return ("已清空当前对话上下文。", False)

        if not self._llm.is_configured:
            return ("对话模型尚未配置（请在服务端 .env 配置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）。", True)

        history = self._get_history(user_id)
        messages: list[dict[str, Any]] = (
            list(resume_snapshot["messages"])
            if resume_snapshot is not None
            else [{"role": "system", "content": BOT_SYSTEM_PROMPT}, *history, {"role": "user", "content": cleaned}]
        )
        turn_id = str(resume_snapshot["turn_id"]) if resume_snapshot else uuid.uuid4().hex
        started_at = str(resume_snapshot["started_at"]) if resume_snapshot else datetime.now(timezone.utc).isoformat()
        tool_records: list[dict[str, Any]] = list(resume_snapshot.get("tool_calls", [])) if resume_snapshot else []
        round_idx_start = int(resume_snapshot.get("round_index", 0)) if resume_snapshot else 0
        if self._store is not None and card is not None and resume_snapshot is None:
            card._turn_id = turn_id
            self._store.create_chat_turn({
                "turn_id": turn_id, "user_id": user_id,
                "out_track_id": card.out_track_id if card else "",
                "template_id": card._template_id if card else "",
                "messages": messages, "round_index": 0,
                "tool_calls": tool_records, "started_at": started_at,
            })

        cancel_event = threading.Event()
        with self._lock:
            self._active_turns[user_id] = cancel_event

        on_delta = (lambda _piece, full: card.push_text(full)) if card is not None else None
        reply_text = ""
        cancelled = False
        completed = False
        turn_status = "done"
        current_round = round_idx_start
        try:
            if resume_snapshot is not None:
                last_tool_message = next(
                    (m for m in reversed(messages) if m.get("role") == "assistant" and m.get("tool_calls")),
                    None,
                )
                if last_tool_message is not None:
                    completed_ids = {str(m.get("tool_call_id")) for m in messages if m.get("role") == "tool"}
                    for tc in last_tool_message["tool_calls"]:
                        call_id = str(tc.get("id") or (tc.get("function") or {}).get("name") or "")
                        if call_id in completed_ids:
                            continue
                        fn = tc.get("function") or {}
                        record = next((item for item in tool_records if item.get("id") == call_id), None)
                        if record is not None and record.get("status") == "done":
                            result = record.get("result", {})
                        elif record is not None and record.get("status") == "executing":
                            result = {"error": "执行结果未知；为避免重复写入，本次续跑不会重试该操作。"}
                        else:
                            record = record or {"id": call_id, "name": str(fn.get("name") or ""), "arguments": str(fn.get("arguments") or "{}")}
                            record["status"] = "executing"
                            if record not in tool_records:
                                tool_records.append(record)
                            self._store.update_chat_turn(turn_id, messages=messages, round_index=round_idx_start, tool_calls=tool_records)
                            result = self._execute_tool(user_id, record["name"], record["arguments"])
                            record.update(status="done", result=result)
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(result, ensure_ascii=False)})
                        completed_ids.add(call_id)
                        self._store.update_chat_turn(turn_id, messages=messages, round_index=round_idx_start, tool_calls=tool_records)
                    tool_round_count = sum(1 for m in messages if m.get("role") == "assistant" and m.get("tool_calls"))
                    if round_idx_start < tool_round_count:
                        round_idx_start = tool_round_count
                        self._store.update_chat_turn(turn_id, messages=messages, round_index=round_idx_start, tool_calls=tool_records)
            if card is not None:
                card.push_progress("正在思考…")
            for round_idx in range(round_idx_start, MAX_TOOL_ROUNDS):
                current_round = round_idx
                self._raise_if_cancelled(cancel_event)
                try:
                    resp = self._call_llm(
                        messages,
                        stream=(card is not None),
                        on_text_delta=on_delta,
                        cancel_event=cancel_event,
                    )
                except _TurnCancelled:
                    raise
                except urllib.error.HTTPError as exc:
                    turn_status = "failed"
                    err_body = exc.read().decode("utf-8", errors="replace")[:200]
                    logger.warning("Bot LLM HTTP %s: %s", exc.code, err_body)
                    return (f"调用模型失败（HTTP {exc.code}），请稍后重试。", True)
                except Exception as exc:
                    turn_status = "failed"
                    logger.warning("Bot LLM call failed: %s", exc)
                    return (f"调用模型异常：{str(exc)[:160]}", True)

                self._raise_if_cancelled(cancel_event)
                choices = resp.get("choices") or []
                if not choices:
                    turn_status = "failed"
                    return ("模型未返回有效内容。", True)
                msg = choices[0].get("message") or {}
                tool_calls = msg.get("tool_calls") or []

                if not tool_calls:
                    reply_text = str(msg.get("content") or "").strip() or "（无文本回复）"
                    completed = True
                    break

                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.get("content") or "",
                        "tool_calls": tool_calls,
                    }
                )
                for tc in tool_calls:
                    call_id = str(tc.get("id") or (tc.get("function") or {}).get("name") or "")
                    if not any(item.get("id") == call_id for item in tool_records):
                        fn = tc.get("function") or {}
                        tool_records.append({"id": call_id, "name": str(fn.get("name") or ""),
                                             "arguments": str(fn.get("arguments") or "{}"), "status": "pending"})
                if self._store is not None and card is not None:
                    self._store.update_chat_turn(turn_id, messages=messages, round_index=round_idx, tool_calls=tool_records)
                for tc_idx, tc in enumerate(tool_calls):
                    self._raise_if_cancelled(cancel_event)
                    fn = tc.get("function") or {}
                    fn_name = str(fn.get("name") or "")
                    fn_args = str(fn.get("arguments") or "{}")
                    if card is not None:
                        hint = TOOL_STATUS_HINTS.get(fn_name, "正在查询数据…")
                        card.mark_tool_used(tool_name=fn_name, status_text=hint)
                        card.set_status(hint)
                        total = len(tool_calls)
                        suffix = f"（{tc_idx + 1}/{total}）" if total > 1 else ""
                        card.push_progress(f"{hint}{suffix}")
                    call_id = str(tc.get("id") or fn_name)
                    previous = next((item for item in tool_records if item.get("id") == call_id), None)
                    if previous is not None and previous.get("status") == "done":
                        result = previous.get("result", {})
                    elif previous is not None and previous.get("status") == "executing":
                        result = {"error": "执行结果未知；为避免重复写入，本次续跑不会重试该操作。"}
                    else:
                        record = previous or {"id": call_id, "name": fn_name, "arguments": fn_args}
                        record["status"] = "executing"
                        if previous is None:
                            tool_records.append(record)
                        if self._store is not None and card is not None:
                            self._store.update_chat_turn(turn_id, messages=messages, round_index=round_idx, tool_calls=tool_records)
                        result = self._execute_tool(user_id, fn_name, fn_args)
                        record.update(status="done", result=result)
                    if card is not None:
                        card.record_tool_action(fn_name, result)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                    if self._store is not None and card is not None:
                        self._store.update_chat_turn(turn_id, messages=messages, round_index=round_idx, tool_calls=tool_records)
                if self._store is not None and card is not None:
                    self._store.update_chat_turn(turn_id, messages=messages, round_index=round_idx + 1, tool_calls=tool_records)
                if card is not None:
                    card.set_status("正在整理回复…")
                    card.push_progress("正在整理回复…")
            else:
                reply_text = "工具调用轮次过多，请把问题拆分后再试。"
        except _TurnCancelled:
            cancelled = True
            raise
        except Exception:
            turn_status = "failed"
            raise
        finally:
            if self._store is not None and card is not None:
                status = "cancelled" if cancelled else ("done" if completed else ("running" if turn_status == "done" else turn_status))
                self._store.update_chat_turn(
                    turn_id, messages=messages, round_index=current_round,
                    tool_calls=tool_records, status=status,
                )
            with self._lock:
                if self._active_turns.get(user_id) is cancel_event:
                    self._active_turns.pop(user_id, None)

        if resume_snapshot is not None:
            user_index = max((i for i, item in enumerate(messages) if item.get("role") == "user"), default=0)
            history = messages[1:user_index]
        new_history = [*history, {"role": "user", "content": cleaned}, {"role": "assistant", "content": reply_text}]
        self._save_history(user_id, new_history)
        return (reply_text, False)

    def resume_turn(self, snapshot: dict[str, Any]) -> None:
        """Resume a persisted card turn; intended to run in a daemon thread."""
        if self._store is None:
            return
        started = datetime.fromisoformat(str(snapshot["started_at"]))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - started.astimezone(timezone.utc)).total_seconds() > CHAT_TURN_RECOVERY_TTL_SECONDS:
            self._store.set_chat_turn_status(str(snapshot["turn_id"]), "expired")
            try:
                self._cloud.stream_chat_card(out_track_id=str(snapshot["out_track_id"]),
                    content="这条太久了，请重发", is_finalize=True, is_error=False)
                self._cloud.update_chat_card(out_track_id=str(snapshot["out_track_id"]), card_params={
                    "flowStatus": AI_CARD_STATUS_FINISHED, "content": "这条太久了，请重发",
                    "summary": "这条太久了，请重发", "error_text": "这条太久了，请重发"})
            except Exception as exc:
                logger.warning("Failed to notify expired chat turn %s: %s", snapshot["turn_id"], exc)
            return
        card = ChatCardSession(cloud=self._cloud, config=self.config.dingtalk,
            user_id=str(snapshot["user_id"]), template_id=str(snapshot["template_id"]),
            throttle_seconds=self._stream_throttle_seconds, min_chars=self._stream_min_chars,
            async_stream=self._async_card_stream, monotonic_fn=self._monotonic,
            out_track_id=str(snapshot["out_track_id"]))
        card.resume_existing()
        card._turn_id = str(snapshot["turn_id"])
        try:
            reply, is_error = self._run_chat_turn(str(snapshot["user_id"]), "", card=card, resume_snapshot=snapshot)
            if is_error:
                card.fail(reply)
                self._store.set_chat_turn_status(str(snapshot["turn_id"]), "failed")
            else:
                card.finish(reply)
                self._store.set_chat_turn_status(str(snapshot["turn_id"]), "done")
        except _TurnCancelled:
            card.finish_cancelled()
            self._store.set_chat_turn_status(str(snapshot["turn_id"]), "cancelled")
        except Exception as exc:
            logger.exception("Failed to resume chat turn %s", snapshot["turn_id"])
            self._store.set_chat_turn_status(str(snapshot["turn_id"]), "failed")
            try:
                card.fail(str(exc)[:160])
            except Exception:
                logger.exception("Failed to fail recovered chat card")

    def generate_reply(self, user_id: str, user_text: str) -> str:
        """Run multi-step tool-calling chat completion and return assistant reply."""
        try:
            reply_text, _ = self._run_chat_turn(user_id, user_text, card=None)
            return reply_text
        except _TurnCancelled:
            return "已停止当前回复。"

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
        template_id = (self.config.dingtalk.chat_card_template_id or "").strip()
        logger.info(
            "Bot chat inbound msgId=%s msgtype=%s len=%d has_webhook=%s",
            msg_id or "-",
            str(payload.get("msgtype") or ""),
            len(user_text),
            bool(session_webhook),
        )
        if not user_text or (not template_id and not session_webhook):
            return (200, {"ok": True, "ignored": True})

        target_user_id = sender_staff_id or (self.config.dingtalk.oto_user_ids[0] if self.config.dingtalk.oto_user_ids else "")
        is_reset_cmd = self._is_reset_command(user_text)
        is_cancel_cmd = self._is_cancel_command(user_text)

        def _send_plain_text(text: str) -> None:
            if self._custom_reply_fn:
                self._reply_fn(session_webhook, text)
            else:
                send_session_webhook_reply(session_webhook, text, msgtype="text")

        # 取消要即时生效：直接置位运行中 turn 的 event，不走后台排队。
        if is_cancel_cmd:
            cancelled = self.cancel_current_turn(sender_staff_id or "default")
            if session_webhook:
                try:
                    _send_plain_text("已停止当前回复。" if cancelled else "当前没有正在进行的回复。")
                except Exception as exc:
                    logger.warning("Failed to send cancel ack: %s", exc)
            return (200, {"ok": True, "cancelled": cancelled})

        def _run() -> None:
            if is_reset_cmd:
                self._clear_history(sender_staff_id or "default")
                if session_webhook:
                    try:
                        _send_plain_text("已清空当前对话上下文。")
                        return
                    except Exception as exc:
                        logger.warning("Failed to send /reset reply via sessionWebhook: %s", exc)

            card: ChatCardSession | None = None
            if template_id and target_user_id:
                card = ChatCardSession(
                    cloud=self._cloud,
                    config=self.config.dingtalk,
                    user_id=target_user_id,
                    template_id=template_id,
                    throttle_seconds=self._stream_throttle_seconds,
                    min_chars=self._stream_min_chars,
                    has_webhook_fallback=bool(session_webhook),
                    async_stream=self._async_card_stream,
                    monotonic_fn=self._monotonic,
                )

            try:
                reply, is_error = self._run_chat_turn(
                    sender_staff_id or "default",
                    user_text,
                    card=card,
                )
                if card is not None:
                    card._stop_flusher()
                if card is not None and card.started:
                    if is_error:
                        card.fail(reply)
                    else:
                        card.finish(reply)
                elif (                    session_webhook
                    and (is_error or (card is not None and card.start_failed) or (is_short_plain_reply(reply) and (card is None or not card.has_action)))
                ):
                    if is_error or is_short_plain_reply(reply):
                        _send_plain_text(reply.strip())
                    else:
                        self._reply_fn(session_webhook, normalize_chat_markdown(reply))
                elif card is not None and not card.start_failed:
                    want_wide = card.tool_used or needs_wide_card_layout(reply)
                    if card.ensure_started(status_text="正在整理回复…", auto_layout=want_wide):
                        if is_error:
                            card.fail(reply)
                        else:
                            card.finish(reply)
                    elif session_webhook:
                        self._reply_fn(session_webhook, normalize_chat_markdown(reply))
                elif session_webhook:
                    self._reply_fn(session_webhook, normalize_chat_markdown(reply))
                if self._store is not None and card is not None:
                    self._store.set_chat_turn_status(
                        str(getattr(card, "_turn_id", "")), "failed" if is_error else "done"
                    )
            except _TurnCancelled:
                if self._store is not None and card is not None:
                    self._store.set_chat_turn_status(str(getattr(card, "_turn_id", "")), "cancelled")
                if card is not None and card.started:
                    try:
                        card.finish_cancelled()
                    except Exception:
                        logger.exception("Failed to mark DingTalk chat card as cancelled")
                elif session_webhook:
                    try:
                        _send_plain_text("已停止当前回复。")
                    except Exception:
                        logger.warning("Failed to send cancel ack via sessionWebhook")
            except Exception as exc:
                if self._store is not None and card is not None:
                    self._store.set_chat_turn_status(str(getattr(card, "_turn_id", "")), "failed")
                logger.exception("Failed to process DingTalk bot chat reply")
                if card is not None and card.started:
                    try:
                        card.fail(f"处理回复时发生异常：{str(exc)[:160]}")
                    except Exception:
                        logger.exception("Failed to mark DingTalk chat card as FAILED")
                elif session_webhook:
                    try:
                        _send_plain_text(f"处理回复时发生异常：{str(exc)[:160]}")
                    except Exception:
                        logger.exception("Failed to send error fallback via sessionWebhook")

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
