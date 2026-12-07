from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from xlumi_notify.bot_chat import (
    BotChatHandler,
    DingTalkCloudClient,
    compute_bot_callback_signature,
    verify_bot_callback_signature,
)
from xlumi_notify.clock import FakeClock
from xlumi_notify.models import AppConfig, DingTalkConfig, SendOutcome
from xlumi_notify.worker import NotifyEngine


class _FakeTokenManager:
    def __init__(self, tokens: list[str] | None = None) -> None:
        self._tokens = list(tokens or ["tok-1", "tok-2"])
        self.calls = 0
        self.invalidated = 0

    def invalidate(self) -> None:
        self.invalidated += 1

    def get_access_token(self, *, force_refresh: bool = False) -> tuple[str | None, SendOutcome | None]:
        self.calls += 1
        idx = min(self.invalidated, len(self._tokens) - 1)
        return self._tokens[idx], None


class _FakeLLM:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []
        self.is_configured = True

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(list(messages))
        return self._responses.pop(0)


class TestDingTalkCloudClient(unittest.TestCase):
    def _make_client(
        self,
        responses: list[tuple[int, dict[str, Any]]],
        *,
        operator_union_id: str = "",
    ) -> tuple[DingTalkCloudClient, list[dict[str, Any]], _FakeTokenManager]:
        queue = list(responses)
        recorded: list[dict[str, Any]] = []
        token_mgr = _FakeTokenManager()

        def _fake_http(
            method: str,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any] | None,
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            recorded.append({"method": method, "url": url, "headers": dict(headers), "body": body})
            return queue.pop(0)

        cfg = DingTalkConfig(
            mode="app_oto",
            app_key="app-k",
            app_secret="app-s",
            oto_user_ids=("owner1",),
            projects_base_id="base123",
            projects_sheet_id="sheet456",
            wiki_root_node_id="wikiRoot0",
            operator_union_id=operator_union_id,
        )
        client = DingTalkCloudClient(
            cfg,
            clock=FakeClock(),
            token_manager=token_mgr,
            tz_offset_hours=8,
            http_fn=_fake_http,
        )
        return client, recorded, token_mgr

    def test_union_id_lookup_and_cache(self) -> None:
        client, calls, _ = self._make_client(
            [
                (200, {"errcode": 0, "errmsg": "ok", "result": {"unionid": "union-abc"}}),
            ]
        )
        u1 = client.resolve_union_id("owner1")
        u2 = client.resolve_union_id("owner1")
        self.assertEqual(u1, "union-abc")
        self.assertEqual(u2, "union-abc")
        self.assertEqual(len(calls), 1)
        self.assertIn("/topapi/v2/user/get?access_token=tok-1", calls[0]["url"])
        self.assertEqual(calls[0]["body"], {"userid": "owner1"})

    def test_list_update_and_create_projects_with_401_retry(self) -> None:
        sample_records = {
            "hasMore": False,
            "records": [
                {
                    "id": "rec-1",
                    "fields": {
                        "project_id": "etscaper",
                        "名称": "ETScaper",
                        "分类": {"id": "opt1", "name": "学习"},
                        "追踪方式": {"id": "optA", "name": "自动追踪"},
                        "状态": {"id": "optAct", "name": "进行中"},
                        "待办前缀": "[ETScaper]",
                        "本地路径": "E:\\AgentProjects\\ETScaper",
                        "最新进度": "心跳正常",
                        "更新时间": 1796653100000,
                    },
                },
                {
                    "id": "rec-2",
                    "fields": {
                        "project_id": "orrery",
                        "名称": "Orrery",
                        "分类": "生活",
                        "追踪方式": "手动维护",
                        "状态": "已暂停",
                        "待办前缀": "[Orrery]",
                        "本地路径": "E:\\AgentProjects\\Orrery",
                        "最新进度": "已暂停",
                        "更新时间": 1796652600000,
                    },
                },
            ],
        }
        client, calls, token_mgr = self._make_client(
            [
                # 401 on first list call -> token refresh -> 200
                (401, {"code": "InvalidAuthentication", "message": "expired"}),
                (200, sample_records),
                # update_project_progress -> list then PUT
                (200, sample_records),
                (200, {"value": [{"id": "rec-1"}]}),
                # create_or_update_project (new) -> list then POST
                (200, sample_records),
                (200, {"value": [{"id": "rec-new"}]}),
            ],
            operator_union_id="union-fixed",
        )

        items = client.list_projects("owner1", category="学习")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["project_id"], "etscaper")
        self.assertEqual(items[0]["status"], "进行中")
        self.assertEqual(token_mgr.invalidated, 1)
        self.assertEqual(calls[1]["headers"]["x-acs-dingtalk-access-token"], "tok-2")

        updated = client.update_project_progress("owner1", project_id="etscaper", note="新进展", status="已完成")
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated["status"], "已完成")
        self.assertEqual(updated["note"], "新进展")
        put_call = calls[3]
        self.assertEqual(put_call["method"], "PUT")
        self.assertIn("/v1.0/notable/bases/base123/sheets/sheet456/records?operatorId=union-fixed", put_call["url"])
        self.assertEqual(put_call["body"]["records"][0]["id"], "rec-1")
        self.assertEqual(put_call["body"]["records"][0]["fields"]["状态"], "已完成")
        self.assertEqual(put_call["body"]["records"][0]["fields"]["最新进度"], "新进展")

        created, action = client.create_or_update_project(
            "owner1",
            project_id="lumetry",
            name="Lumetry",
            category="工作",
            tracking_mode="手动维护",
            note="动效库",
        )
        self.assertEqual(action, "created")
        self.assertEqual(created["record_id"], "rec-new")
        self.assertEqual(created["todo_prefix"], "[Lumetry]")
        post_call = calls[5]
        self.assertEqual(post_call["method"], "POST")
        self.assertEqual(post_call["body"]["records"][0]["fields"]["project_id"], "lumetry")

    def test_todo_list_create_and_complete_with_fallback(self) -> None:
        client, calls, _ = self._make_client(
            [
                (
                    200,
                    {
                        "todoCards": [
                            {"taskId": "t1", "subject": "[ETScaper] 补测安卓端", "isDone": False, "priority": 30},
                            {"taskId": "t2", "subject": "[xLumi] 检查 SSL", "isDone": False, "priority": 20},
                        ]
                    },
                ),
                (200, {"id": "t3", "subject": "[xLumi-Notify] 验收", "done": False, "priority": 20}),
                # executorStatus returns 400 -> falls back to PUT /tasks/{taskId}
                (400, {"code": "todo.taskExecutorStatusUpdate.paramError", "message": "fallback"}),
                (200, {"result": True}),
            ],
            operator_union_id="union-fixed",
        )

        todos = client.list_todos("owner1", is_done=False, keyword="ETScaper")
        self.assertEqual(len(todos), 1)
        self.assertEqual(todos[0]["task_id"], "t1")
        self.assertIn("/v1.0/todo/users/union-fixed/org/tasks/query", calls[0]["url"])

        created = client.create_todo("owner1", subject="[xLumi-Notify] 验收", due_time="2026-12-10 18:00")
        self.assertEqual(created["task_id"], "t3")
        self.assertIn("/v1.0/todo/users/union-fixed/tasks?operatorId=union-fixed", calls[1]["url"])
        self.assertIsInstance(calls[1]["body"]["dueTime"], int)

        done_res = client.complete_todo("owner1", task_id="t3", is_done=True)
        self.assertTrue(done_res["result"])
        self.assertIn("/tasks/t3/executorStatus", calls[2]["url"])
        self.assertIn("/tasks/t3?operatorId=union-fixed", calls[3]["url"])
        self.assertEqual(calls[3]["body"], {"done": True})

    def test_wiki_list_and_read_doc(self) -> None:
        client, calls, _ = self._make_client(
            [
                # root folders
                (
                    200,
                    {
                        "nodes": [
                            {"nodeId": "f-orrery", "name": "Orrery", "type": "FOLDER", "hasChildren": True},
                            {"nodeId": "f-ets", "name": "ETScaper", "type": "FOLDER", "hasChildren": True},
                        ]
                    },
                ),
                # docs inside Orrery
                (
                    200,
                    {
                        "nodes": [
                            {"nodeId": "doc-oidc", "name": "排障复盘-OIDC", "type": "FILE", "hasChildren": False},
                        ]
                    },
                ),
                # doc blocks
                (
                    200,
                    {
                        "success": True,
                        "result": {
                            "data": [
                                {"blockType": "heading", "heading": {"level": "heading-1", "text": "OIDC 排障"}},
                                {"blockType": "unorderedList", "unorderedList": {"text": "clientSecret 用 SHA-256 哈希"}},
                                {"blockType": "orderedList", "orderedList": {"text": "更新后重启 hbd.service"}},
                            ]
                        },
                    },
                ),
            ],
            operator_union_id="union-fixed",
        )

        listed = client.list_wiki_docs("owner1", project_name="orrery")
        self.assertEqual(listed["folder_id"], "f-orrery")
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["nodes"][0]["node_id"], "doc-oidc")
        self.assertIn("parentNodeId=wikiRoot0", calls[0]["url"])
        self.assertIn("parentNodeId=f-orrery", calls[1]["url"])

        doc = client.read_wiki_doc("owner1", node_id="doc-oidc")
        self.assertEqual(doc["total_blocks"], 3)
        self.assertFalse(doc["truncated"])
        self.assertIn("# OIDC 排障", doc["content"])
        self.assertIn("- clientSecret 用 SHA-256 哈希", doc["content"])
        self.assertIn("1. 更新后重启 hbd.service", doc["content"])


class TestBotChat(unittest.TestCase):
    def test_signature_verification(self) -> None:
        now_ms = int(time.time() * 1000)
        ts = str(now_ms)
        sig = compute_bot_callback_signature("app-secret-1", ts)
        self.assertTrue(verify_bot_callback_signature("app-secret-1", ts, sig, now_ms=now_ms))
        self.assertFalse(verify_bot_callback_signature("app-secret-1", ts, "bad-sig", now_ms=now_ms))
        self.assertFalse(verify_bot_callback_signature("app-secret-1", str(now_ms - 4000_000), sig, now_ms=now_ms))

    def test_tool_calling_and_auth_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                db_path=str(Path(td) / "notify.sqlite3"),
                dingtalk=DingTalkConfig(
                    mode="mock",
                    app_secret="sec-xyz",
                    oto_user_ids=("owner1",),
                    projects_base_id="base123",
                    projects_sheet_id="sheet456",
                    operator_union_id="union-1",
                    mock_log_path=str(Path(td) / "mock.jsonl"),
                ),
            )
            clock = FakeClock()
            engine = NotifyEngine(cfg, clock=clock)
            try:
                fake_responses = [
                    (
                        200,
                        {
                            "hasMore": False,
                            "records": [
                                {
                                    "id": "rec-1",
                                    "fields": {
                                        "project_id": "etscaper",
                                        "名称": "ETScaper",
                                        "分类": "学习",
                                        "追踪方式": "自动追踪",
                                        "状态": "进行中",
                                        "待办前缀": "[ETScaper]",
                                        "本地路径": "E:\\AgentProjects\\ETScaper",
                                        "最新进度": "已接心跳",
                                    },
                                }
                            ],
                        },
                    ),
                    (200, {"todoCards": [{"taskId": "t-9", "subject": "[ETScaper] 复习", "isDone": False}]}),
                ]
                cloud = DingTalkCloudClient(
                    cfg.dingtalk,
                    clock=clock,
                    token_manager=_FakeTokenManager(),
                    http_fn=lambda m, u, h, b, t: fake_responses.pop(0),
                )
                sent_replies: list[tuple[str, str]] = []
                fake_llm = _FakeLLM(
                    [
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "list_projects",
                                                    "arguments": json.dumps({"category": "学习"}),
                                                },
                                            },
                                            {
                                                "id": "call_2",
                                                "type": "function",
                                                "function": {
                                                    "name": "list_todos",
                                                    "arguments": json.dumps({"keyword": "ETScaper"}),
                                                },
                                            },
                                        ],
                                    }
                                }
                            ]
                        },
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": "学习类项目有 ETScaper（active），待办：[ETScaper] 复习。",
                                    }
                                }
                            ]
                        },
                    ]
                )
                handler = BotChatHandler(
                    config=cfg,
                    get_status_fn=lambda limit: engine.get_status_payload(limit=limit),
                    cloud_client=cloud,
                    llm_client=fake_llm,
                    reply_fn=lambda url, text: (sent_replies.append((url, text)) or (200, "{}")),
                )
                engine.bot_chat = handler

                now_ts = str(int(time.time() * 1000))
                sig = compute_bot_callback_signature("sec-xyz", now_ts)
                headers = {"timestamp": now_ts, "sign": sig}

                # Unauthorized sender rejected with 403
                bad_body = json.dumps(
                    {
                        "msgId": "m-unauth",
                        "msgtype": "text",
                        "text": {"content": "hello"},
                        "senderStaffId": "stranger",
                        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
                    }
                ).encode("utf-8")
                code, _ = engine.handle_bot_callback(headers=headers, raw_body=bad_body, background=False)
                self.assertEqual(code, 403)

                # Valid owner message triggers AI Table + Todo tools and posts reply
                ok_body = json.dumps(
                    {
                        "msgId": "m-1",
                        "msgtype": "text",
                        "text": {"content": "学习类项目和待办有哪些？"},
                        "senderStaffId": "owner1",
                        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
                    }
                ).encode("utf-8")
                code, resp = engine.handle_bot_callback(headers=headers, raw_body=ok_body, background=False)
                self.assertEqual(code, 200)
                self.assertTrue(resp["ok"])
                self.assertEqual(len(sent_replies), 1)
                self.assertIn("ETScaper", sent_replies[0][1])

                # Duplicate msgId ignored
                code2, resp2 = engine.handle_bot_callback(headers=headers, raw_body=ok_body, background=False)
                self.assertEqual(code2, 200)
                self.assertTrue(resp2.get("duplicate"))
                self.assertEqual(len(sent_replies), 1)

                # /reset clears history without calling LLM
                reset_body = json.dumps(
                    {
                        "msgId": "m-2",
                        "msgtype": "text",
                        "text": {"content": "/reset"},
                        "senderStaffId": "owner1",
                        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
                    }
                ).encode("utf-8")
                code3, _ = engine.handle_bot_callback(headers=headers, raw_body=reset_body, background=False)
                self.assertEqual(code3, 200)
                self.assertIn("已清空", sent_replies[-1][1])
            finally:
                engine.close()


if __name__ == "__main__":
    unittest.main()
