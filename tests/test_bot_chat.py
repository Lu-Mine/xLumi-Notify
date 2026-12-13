from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from xlumi_notify.bot_chat import (
    AI_CARD_STATUS_FAILED,
    AI_CARD_STATUS_FINISHED,
    AI_CARD_STATUS_INPUTING,
    AI_CARD_STATUS_PROCESSING,
    BOT_SYSTEM_PROMPT,
    BOT_TOOL_DEFINITIONS,
    CANCEL_COMMANDS,
    BotChatHandler,
    ChatCardSession,
    DingTalkCloudClient,
    OpenAIChatClient,
    TOOL_STATUS_HINTS,
    _TurnCancelled,
    compute_bot_callback_signature,
    ensure_markdown_table_blank_lines,
    is_short_plain_reply,
    needs_wide_card_layout,
    normalize_chat_markdown,
    parse_sse_chat_stream,
    sanitize_streaming_markdown,
    verify_bot_callback_signature,
)
from xlumi_notify.clock import FakeClock
from xlumi_notify.db import NotifyStore
from xlumi_notify.models import AppConfig, DingTalkConfig, ProjectRuntimeConfig, SendOutcome, SystemdUnitConfig
from xlumi_notify.ops_probes import OpsProbeService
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

    def test_wiki_search_create_and_append_boundaries(self) -> None:
        client, calls, _ = self._make_client(
            [
                # 1) search_wiki_docs builds recursive tree: root + 2 folders
                (
                    200,
                    {
                        "nodes": [
                            {"nodeId": "doc-conv", "name": "工作台与项目状态约定.adoc", "type": "FILE", "hasChildren": False},
                            {"nodeId": "f-orrery", "name": "Orrery", "type": "FOLDER", "hasChildren": True},
                        ]
                    },
                ),
                (
                    200,
                    {
                        "nodes": [
                            {"nodeId": "doc-oidc", "name": "排障复盘-OIDC.adoc", "type": "FILE", "hasChildren": False},
                        ]
                    },
                ),
                # 2) root-doc content fallback when title search misses ("自动追踪")
                (
                    200,
                    {
                        "success": True,
                        "result": {
                            "data": [
                                {"blockType": "paragraph", "paragraph": {"text": "自动追踪：已接入线上运行态与部署监控。"}}
                            ]
                        },
                    },
                ),
                # 3) create_wiki_doc -> resolve workspaceId -> list root -> list Orrery siblings (duplicate check)
                (200, {"node": {"nodeId": "wikiRoot0", "workspaceId": "ws-1", "type": "FOLDER"}}),
                (200, {"nodes": [{"nodeId": "f-orrery", "name": "Orrery", "type": "FOLDER", "hasChildren": True}]}),
                (200, {"nodes": [{"nodeId": "doc-oidc", "name": "排障复盘-OIDC.adoc", "type": "FILE", "hasChildren": False}]}),
                # 4) create_wiki_doc (unique title) -> list root -> list Orrery -> POST create -> POST 2 blocks
                (200, {"nodes": [{"nodeId": "f-orrery", "name": "Orrery", "type": "FOLDER", "hasChildren": True}]}),
                (200, {"nodes": [{"nodeId": "doc-oidc", "name": "排障复盘-OIDC.adoc", "type": "FILE", "hasChildren": False}]}),
                (200, {"nodeId": "doc-new-1", "url": "https://alidocs.dingtalk.com/i/nodes/doc-new-1"}),
                (200, {"success": True}),
                (200, {"success": True}),
                # 5) append_wiki_doc outside workspace rejected
                (200, {"node": {"nodeId": "doc-other", "workspaceId": "ws-other", "type": "FILE", "name": "外部文档"}}),
                # 6) append_wiki_doc valid doc -> GET node info -> POST 1 block
                (200, {"node": {"nodeId": "doc-new-1", "workspaceId": "ws-1", "type": "FILE", "name": "运维记录"}}),
                (200, {"success": True}),
            ],
            operator_union_id="union-fixed",
        )

        # Title/path search hits across nested folder
        hit = client.search_wiki_docs("owner1", query="OIDC")
        self.assertEqual(hit["count"], 1)
        self.assertEqual(hit["results"][0]["node_id"], "doc-oidc")
        self.assertEqual(hit["results"][0]["folder"], "Orrery")

        # Cached index + root doc content fallback
        body_hit = client.search_wiki_docs("owner1", query="自动追踪")
        self.assertEqual(body_hit["count"], 1)
        self.assertEqual(body_hit["results"][0]["node_id"], "doc-conv")
        self.assertEqual(body_hit["results"][0]["match_source"], "root_doc_content")

        # Duplicate title rejected without overwriting
        dup = client.create_wiki_doc("owner1", title="排障复盘-OIDC", content="新内容", project_name="Orrery")
        self.assertEqual(dup["error"], "doc_already_exists")

        # New doc creation + initial block append
        created = client.create_wiki_doc(
            "owner1",
            title="运维记录-2026-12-08",
            content="## 巡检结论\n- 服务正常",
            project_name="Orrery",
        )
        self.assertTrue(created["ok"])
        self.assertEqual(created["node_id"], "doc-new-1")
        self.assertEqual(created["appended_blocks"], 2)

        # Append rejected for node outside configured workspace
        outside = client.append_wiki_doc("owner1", node_id="doc-other", content="追加")
        self.assertEqual(outside["error"], "node_outside_workspace")

        # Append succeeds for doc inside workspace
        appended = client.append_wiki_doc("owner1", node_id="doc-new-1", content="后续跟进正常")
        self.assertTrue(appended["ok"])
        self.assertEqual(appended["appended_blocks"], 1)


class TestBotChat(unittest.TestCase):
    def test_chat_completion_request_budget_and_round_limit(self) -> None:
        from xlumi_notify.bot_chat import MAX_TOOL_ROUNDS
        self.assertEqual(MAX_TOOL_ROUNDS, 20)
        client = OpenAIChatClient(base_url="https://example.test/v1", api_key="key", model="test")
        request = client._build_request([])  # noqa: SLF001
        self.assertEqual(json.loads(request.data.decode("utf-8"))["max_tokens"], 512000)

    def test_notify_engine_starts_recovery_for_running_turns(self) -> None:
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(db_path=str(Path(td) / "startup.sqlite3"), dingtalk=DingTalkConfig(mode="mock"))
            store = NotifyStore(cfg.db_path)
            now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
            snapshot = {"turn_id": "startup", "user_id": "owner1", "out_track_id": "lumi-chat-startup",
                "template_id": "tpl", "messages": [], "round_index": 0, "tool_calls": [], "started_at": now}
            store.create_chat_turn(snapshot)
            started = __import__("threading").Event()
            seen: list[dict[str, Any]] = []
            def resume(_handler: Any, item: dict[str, Any]) -> None:
                seen.append(item)
                started.set()
            with patch.object(BotChatHandler, "resume_turn", resume):
                engine = NotifyEngine(cfg, clock=FakeClock(), store=store)
                try:
                    self.assertTrue(started.wait(2))
                    self.assertEqual(seen[0]["turn_id"], "startup")
                finally:
                    engine.close()

    def test_recovery_resumes_existing_snapshot_and_marks_done(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = NotifyStore(str(Path(td) / "turns.sqlite3"))
            cfg = AppConfig(dingtalk=DingTalkConfig(mode="app_oto", chat_card_template_id="tpl"))
            now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
            messages = [{"role": "system", "content": BOT_SYSTEM_PROMPT}, {"role": "user", "content": "你好"}]
            store.create_chat_turn({"turn_id": "turn-resume", "user_id": "owner1", "out_track_id": "lumi-chat-fixed",
                "template_id": "tpl", "messages": messages, "round_index": 0, "tool_calls": [], "started_at": now})

            class _Cloud:
                def __init__(self) -> None:
                    self.updates: list[dict[str, Any]] = []
                def update_chat_card(self, *, out_track_id: str, card_params: dict[str, Any]) -> None:
                    self.updates.append(card_params)
                def stream_chat_card(self, **kwargs: Any) -> None:
                    pass

            cloud = _Cloud()
            llm = _FakeStreamingLLM([[_sse_line({"choices": [{"delta": {"content": "已续上"}}]}), b"data: [DONE]\\n"]])
            handler = BotChatHandler(config=cfg, get_status_fn=lambda _limit: {}, cloud_client=cloud,
                llm_client=llm, store=store, async_card_stream=False)
            try:
                handler.resume_turn(store.list_running_chat_turns()[0])
                self.assertEqual(llm.calls[0], messages)
                self.assertEqual(store.list_running_chat_turns(), [])
                self.assertTrue(any(p.get("flowStatus") == AI_CARD_STATUS_FINISHED for p in cloud.updates))
            finally:
                store.close()

    def test_recovery_reuses_completed_tool_result_without_reexecution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = NotifyStore(str(Path(td) / "turns.sqlite3"))
            cfg = AppConfig(dingtalk=DingTalkConfig(mode="app_oto", chat_card_template_id="tpl"))
            assistant_tool_call = {"role": "assistant", "content": "", "tool_calls": [{
                "id": "write-1", "type": "function", "function": {"name": "update_project_progress", "arguments": '{"project_id":"etscaper"}'}}]}
            messages = [{"role": "system", "content": BOT_SYSTEM_PROMPT}, {"role": "user", "content": "更新进度"},
                        assistant_tool_call, {"role": "tool", "tool_call_id": "write-1", "content": '{"ok":true}'}]
            now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
            store.create_chat_turn({"turn_id": "dedupe", "user_id": "owner1", "out_track_id": "lumi-chat-dedupe",
                "template_id": "tpl", "messages": messages, "round_index": 1,
                "tool_calls": [{"id": "write-1", "name": "update_project_progress", "arguments": '{"project_id":"etscaper"}', "status": "done", "result": {"ok": True}}], "started_at": now})

            class _Cloud:
                def update_chat_card(self, **kwargs: Any) -> None:
                    pass
                def stream_chat_card(self, **kwargs: Any) -> None:
                    pass

            llm = _FakeStreamingLLM([[_sse_line({"choices": [{"delta": {"content": "进度已更新"}}]}), b"data: [DONE]\\n"]])
            handler = BotChatHandler(config=cfg, get_status_fn=lambda _limit: {}, cloud_client=_Cloud(), llm_client=llm, store=store, async_card_stream=False)
            executed: list[str] = []
            handler._execute_tool = lambda *_args: (executed.append("called") or {"ok": False})  # noqa: SLF001
            try:
                handler.resume_turn(store.list_running_chat_turns()[0])
                self.assertEqual(executed, [])
                self.assertEqual(store.list_running_chat_turns(), [])
            finally:
                store.close()

    def test_recovered_turn_can_be_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = NotifyStore(str(Path(td) / "turns.sqlite3"))
            cfg = AppConfig(dingtalk=DingTalkConfig(mode="app_oto", chat_card_template_id="tpl"))
            now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
            store.create_chat_turn({"turn_id": "cancel", "user_id": "owner1", "out_track_id": "lumi-chat-cancel",
                "template_id": "tpl", "messages": [{"role": "system", "content": BOT_SYSTEM_PROMPT}, {"role": "user", "content": "继续"}],
                "round_index": 0, "tool_calls": [], "started_at": now})

            class _Cloud:
                def update_chat_card(self, **kwargs: Any) -> None:
                    pass
                def stream_chat_card(self, **kwargs: Any) -> None:
                    pass

            class _CancellingLLM:
                is_configured = True
                def stream_complete(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
                    self.cancelled = handler.cancel_current_turn("owner1")
                    kwargs["cancel_event"].set()
                    BotChatHandler._raise_if_cancelled(kwargs["cancel_event"])
                    return {"choices": []}

            llm = _CancellingLLM()
            handler = BotChatHandler(config=cfg, get_status_fn=lambda _limit: {}, cloud_client=_Cloud(), llm_client=llm, store=store, async_card_stream=False)
            try:
                handler.resume_turn(store.list_running_chat_turns()[0])
                self.assertTrue(llm.cancelled)
                self.assertFalse(store.list_running_chat_turns())
                self.assertEqual(store._conn.execute("SELECT status FROM chat_turns WHERE turn_id='cancel'").fetchone()[0], "cancelled")
            finally:
                store.close()

    def test_expired_recovery_does_not_call_llm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = NotifyStore(str(Path(td) / "turns.sqlite3"))
            cfg = AppConfig(dingtalk=DingTalkConfig(mode="app_oto", chat_card_template_id="tpl"))
            llm = _FakeStreamingLLM([])
            handler = BotChatHandler(config=cfg, get_status_fn=lambda _limit: {}, llm_client=llm, store=store)
            snapshot = {"turn_id": "old", "user_id": "owner1", "out_track_id": "lumi-chat-old", "template_id": "tpl",
                "messages": [], "round_index": 0, "tool_calls": [], "started_at": "2000-01-01T00:00:00+00:00"}
            try:
                store.create_chat_turn(snapshot)
                handler.resume_turn(store.list_running_chat_turns()[0])
                self.assertEqual(store.list_running_chat_turns(), [])
                self.assertEqual(llm.calls, [])
                self.assertEqual(store._conn.execute("SELECT status FROM chat_turns WHERE turn_id='old'").fetchone()[0], "expired")
            finally:
                store.close()

    def test_chat_turn_snapshot_persists_and_clears_running_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = NotifyStore(str(Path(td) / "turns.sqlite3"))
            try:
                snapshot = {"turn_id": "turn-1", "user_id": "owner1", "out_track_id": "lumi-chat-abc",
                    "template_id": "tpl", "messages": [{"role": "user", "content": "hi"}],
                    "round_index": 2, "tool_calls": [{"id": "call-1", "status": "done", "result": {"ok": True}}],
                    "started_at": "2026-01-01T00:00:00+00:00"}
                store.create_chat_turn(snapshot)
                rows = store.list_running_chat_turns()
                self.assertEqual(rows[0]["messages"], snapshot["messages"])
                self.assertEqual(rows[0]["tool_calls"], snapshot["tool_calls"])
                store.update_chat_turn("turn-1", messages=snapshot["messages"], round_index=3,
                    tool_calls=snapshot["tool_calls"], status="done")
                self.assertEqual(store.list_running_chat_turns(), [])
            finally:
                store.close()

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


class _FakeStreamingLLM:
    """Fake LLM that replays SSE byte streams (or raises errors) across tool-calling rounds."""

    def __init__(self, turns: list[list[bytes] | Exception], *, clock_steps: list[float] | None = None) -> None:
        self._turns = list(turns)
        self._clock_steps = list(clock_steps or [])
        self.calls: list[list[dict[str, Any]]] = []
        self.is_configured = True
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now

    def stream_complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        on_text_delta: Any = None,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(list(messages))
        turn = self._turns.pop(0)
        if isinstance(turn, Exception):
            raise turn

        def _wrapped_delta(piece: str, full: str) -> None:
            if self._clock_steps:
                self.now += self._clock_steps.pop(0)
            if on_text_delta is not None:
                on_text_delta(piece, full)

        return parse_sse_chat_stream(turn, on_text_delta=_wrapped_delta)


def _sse_line(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


class TestStreamingAICard(unittest.TestCase):
    def test_parse_sse_tool_calls_and_text_deltas(self) -> None:
        tool_stream = [
            b": keep-alive\n",
            _sse_line(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "id": "call_a", "type": "function", "function": {"name": "list_wiki_docs", "arguments": '{"project_'}},
                                ]
                            }
                        }
                    ]
                }
            ),
            _sse_line(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "function": {"arguments": 'name":"Orrery"}'}},
                                    {"index": 1, "id": "call_b", "type": "function", "function": {"name": "list_projects", "arguments": "{}"}},
                                ]
                            }
                        }
                    ]
                }
            ),
            b"data: [DONE]\n\n",
        ]
        deltas: list[str] = []
        parsed_tc = parse_sse_chat_stream(tool_stream, on_text_delta=lambda p, _f: deltas.append(p))
        self.assertEqual(deltas, [])
        tcs = parsed_tc["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(tcs), 2)
        self.assertEqual(tcs[0]["id"], "call_a")
        self.assertEqual(tcs[0]["function"]["name"], "list_wiki_docs")
        self.assertEqual(json.loads(tcs[0]["function"]["arguments"]), {"project_name": "Orrery"})
        self.assertEqual(tcs[1]["function"]["name"], "list_projects")

        text_stream = [
            _sse_line({"choices": [{"delta": {"content": "  \n"}}]}),
            _sse_line({"choices": [{"delta": {"content": "### 结论\n"}}]}),
            _sse_line({"choices": [{"delta": {"content": "一切正常。"}}]}),
            b"data: [DONE]\n",
        ]
        seen: list[tuple[str, str]] = []
        parsed_txt = parse_sse_chat_stream(text_stream, on_text_delta=lambda p, f: seen.append((p, f)))
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][0], "### 结论\n")
        self.assertEqual(parsed_txt["choices"][0]["message"]["content"], "  \n### 结论\n一切正常。")

    def test_text_delta_emitted_even_with_tool_calls(self) -> None:
        # 长任务里模型先在工具调用前说话，文本必须照常上屏，不能被 tool_calls 吞掉。
        stream = [
            _sse_line({"choices": [{"delta": {"content": "我先查一下，"}}]}),
            _sse_line(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "id": "c1", "type": "function", "function": {"name": "get_notify_status", "arguments": "{}"}}
                                ]
                            }
                        }
                    ]
                }
            ),
            _sse_line({"choices": [{"delta": {"content": "稍等。"}}]}),
            b"data: [DONE]\n",
        ]
        seen: list[str] = []
        parsed = parse_sse_chat_stream(stream, on_text_delta=lambda p, _f: seen.append(p))
        self.assertEqual(seen, ["我先查一下，", "稍等。"])
        self.assertEqual(parsed["choices"][0]["message"]["content"], "我先查一下，稍等。")
        self.assertEqual(len(parsed["choices"][0]["message"]["tool_calls"]), 1)

    def test_cancel_event_aborts_stream_read(self) -> None:
        import threading

        cancel = threading.Event()
        stream = [
            _sse_line({"choices": [{"delta": {"content": "开头"}}]}),
            _sse_line({"choices": [{"delta": {"content": "中段"}}]}),
            b"data: [DONE]\n",
        ]

        def _cancel_after_first(_piece: str, _full: str) -> None:
            cancel.set()

        with self.assertRaises(Exception):  # _TurnCancelled
            parse_sse_chat_stream(stream, on_text_delta=_cancel_after_first, cancel_event=cancel)

    def test_ensure_markdown_table_blank_lines(self) -> None:
        raw = "结论如下：\n| 项目 | 状态 |\n| --- | --- |\n| xLumi | 正常 |\n```md\n说明\n| a | b |\n| - | - |\n```"
        fixed = ensure_markdown_table_blank_lines(raw)
        self.assertIn("结论如下：\n\n| 项目 | 状态 |", fixed)
        self.assertIn("```md\n说明\n| a | b |\n| - | - |\n```", fixed)

    def test_normalize_and_sanitize_streaming_markdown(self) -> None:
        # Headings demoted to compact bold outside code fences, untouched inside bash fences
        norm = normalize_chat_markdown("### 根因分析\n```bash\n# 注释不动\necho ok\n```")
        self.assertTrue(norm.startswith("**根因分析**\n```bash\n# 注释不动"))

        # Unclosed fenced code block auto-closed mid-stream
        s_code = sanitize_streaming_markdown("命令如下：\n```bash\nprintf %s $SECRET")
        self.assertTrue(s_code.endswith("\n```"))

        # Unclosed bold, inline code, HTML tag, and partial link sanitized mid-stream
        self.assertEqual(sanitize_streaming_markdown("结果：**尚未闭合"), "结果：**尚未闭合**")
        self.assertEqual(sanitize_streaming_markdown("路径：`/var/lib/xlumi"), "路径：`/var/lib/xlumi`")
        self.assertEqual(sanitize_streaming_markdown("状态正常<font color='red"), "状态正常")
        self.assertEqual(sanitize_streaming_markdown("详见 [排障文档](https://alidocs.dingtalk"), "详见 排障文档")
        self.assertEqual(
            sanitize_streaming_markdown("<font color='red'>告警"),
            "<font color='red'>告警</font>",
        )

        # Incomplete trailing table header held back until divider arrives
        s_tbl = sanitize_streaming_markdown("汇总如下：\n| 项目 | 状态 |")
        self.assertEqual(s_tbl, "汇总如下：")

        # Short plain reply detection for native text bubble routing (allows 1-3 short plain lines)
        self.assertTrue(is_short_plain_reply("在的，有什么需要？"))
        self.assertTrue(is_short_plain_reply("你好，我在。\n需要什么直接说。"))
        self.assertFalse(is_short_plain_reply("第一行\n第二行\n第三行\n第四行"))
        self.assertFalse(is_short_plain_reply("**加粗标题**"))
        self.assertFalse(is_short_plain_reply("> 引用结论"))
        self.assertFalse(
            is_short_plain_reply(
                "这是一句明显超过了单行视觉宽度上限的普通文本回复，应当自动升级为钉钉 AI 流式对话卡片来进行清晰展示。"
            )
        )

        # Dynamic width heuristics: short multi-line lists stay narrow; tables/code/wide lines widen
        self.assertFalse(needs_wide_card_layout("已清空当前对话上下文。"))
        self.assertFalse(
            needs_wide_card_layout(
                "你好，我在。需要什么直接说，例如：\n\n"
                "- 查询服务健康、备份和部署\n"
                "- 查询项目清单或修改状态\n"
                "- 查询钉钉待办或新建待办\n"
                "- 查阅知识库设计规范"
            )
        )
        self.assertTrue(needs_wide_card_layout("| 项目 | 状态 |\n| --- | --- |\n| xLumi | 正常 |"))
        self.assertTrue(needs_wide_card_layout("命令：\n```bash\necho ok\n```"))
        self.assertTrue(needs_wide_card_layout("这是一段较长的说明文字。" * 25))

    def test_streaming_card_throttling_tool_links_and_finalize(self) -> None:
        recorded_http: list[dict[str, Any]] = []

        def _fake_http(
            method: str,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any] | None,
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            recorded_http.append({"method": method, "url": url, "body": body})
            if "/notable/bases/" in url:
                return (
                    200,
                    {
                        "hasMore": False,
                        "records": [
                            {
                                "id": "rec-1",
                                "fields": {"project_id": "orrery", "名称": "Orrery", "状态": "已暂停"},
                            }
                        ],
                    },
                )
            if "/doc/suites/documents/doc-oidc/blocks" in url:
                return (
                    200,
                    {
                        "result": {
                            "data": [
                                {"blockType": "heading", "heading": {"level": "heading-1", "text": "OIDC 排障"}},
                            ]
                        }
                    },
                )
            return (200, {"success": True})

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                db_path=str(Path(td) / "notify.sqlite3"),
                dingtalk=DingTalkConfig(
                    mode="app_oto",
                    app_key="app-k",
                    app_secret="app-s",
                    robot_code="app-k",
                    oto_user_ids=("owner1",),
                    chat_card_template_id="chat-tpl-001.schema",
                    projects_base_id="base123",
                    projects_sheet_id="sheet456",
                    wiki_root_node_id="wikiRoot0",
                    operator_union_id="union-1",
                ),
            )
            clock = FakeClock()
            cloud = DingTalkCloudClient(
                cfg.dingtalk,
                clock=clock,
                token_manager=_FakeTokenManager(),
                http_fn=_fake_http,
            )
            # Round 1: list_projects + read_wiki_doc (read_wiki_doc should win footer button priority)
            # Round 2: 4 SSE text chunks with timestamps:
            #   chunk 0 (+0.0s) -> initial flush (INPUTING + stream #1)
            #   chunk 1 (+0.05s) -> throttled (skipped)
            #   chunk 2 (+0.25s) -> flushed (stream #2)
            #   chunk 3 (+0.05s) -> throttled, then finalized by finish() (stream #3 isFinalize=True)
            fake_llm = _FakeStreamingLLM(
                turns=[
                    [
                        _sse_line(
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "tool_calls": [
                                                {"index": 0, "id": "tc1", "type": "function", "function": {"name": "list_projects", "arguments": "{}"}},
                                                {"index": 1, "id": "tc2", "type": "function", "function": {"name": "read_wiki_doc", "arguments": '{"node_id":"doc-oidc"}'}},
                                            ]
                                        }
                                    }
                                ]
                            }
                        ),
                        b"data: [DONE]\n",
                    ],
                    [
                        _sse_line({"choices": [{"delta": {"content": "> 结论：OIDC 密钥不匹配。\n"}}]}),
                        _sse_line({"choices": [{"delta": {"content": "详情：\n"}}]}),
                        _sse_line({"choices": [{"delta": {"content": "| 项 | 值 |\n| --- | --- |\n"}}]}),
                        _sse_line({"choices": [{"delta": {"content": "| 服务 | hbd.service |"}}]}),
                        b"data: [DONE]\n",
                    ],
                ],
                clock_steps=[0.0, 0.05, 0.25, 0.05],
            )
            webhook_replies: list[tuple[str, str]] = []
            handler = BotChatHandler(
                config=cfg,
                get_status_fn=lambda limit: {"ok": True},
                cloud_client=cloud,
                llm_client=fake_llm,
                reply_fn=lambda u, t: (webhook_replies.append((u, t)) or (200, "{}")),
                stream_throttle_seconds=0.2,
                stream_min_chars=80,
                monotonic_fn=fake_llm.monotonic,
            )

            code, resp = handler.handle_stream_message(
                {
                    "msgId": "m-card-1",
                    "msgtype": "text",
                    "text": {"content": "查一下 Orrery 排障文档和项目状态"},
                    "senderStaffId": "owner1",
                    "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
                },
                background=False,
            )
            self.assertEqual(code, 200)
            self.assertTrue(resp["ok"])
            self.assertEqual(webhook_replies, [])

            card_calls = [c for c in recorded_http if "/v1.0/card/" in c["url"]]
            # 1) Tool call immediately promotes to wide AI card (autoLayout=true) + silent notificationOff
            self.assertTrue(card_calls[0]["url"].endswith("/v1.0/card/instances/createAndDeliver"))
            init_params = card_calls[0]["body"]["cardData"]["cardParamMap"]
            self.assertEqual(card_calls[0]["body"]["cardTemplateId"], "chat-tpl-001.schema")
            self.assertEqual(init_params["flowStatus"], AI_CARD_STATUS_PROCESSING)
            self.assertEqual(init_params["status_text"], "正在查阅项目清单…")
            self.assertEqual(init_params["autoLayout"], "true")
            self.assertEqual(json.loads(init_params["config"]), {"autoLayout": True})
            space_model = card_calls[0]["body"]["imRobotOpenSpaceModel"]
            self.assertNotIn("lastMessageI18n", space_model)
            self.assertEqual(space_model.get("notification"), {"notificationOff": True})

            # 2) Subsequent tool status updates occurred during PROCESSING
            status_updates = [
                c["body"]["cardData"]["cardParamMap"]["status_text"]
                for c in card_calls
                if c["url"].endswith("/v1.0/card/instances")
                and "status_text" in c["body"]["cardData"]["cardParamMap"]
            ]
            self.assertIn("正在读取知识库文档…", status_updates)

            # 3) Transition to INPUTING happened before real streaming; progress
            #    frames may precede it (they are visible placeholders on the card).
            streaming_calls = [c for c in card_calls if c["url"].endswith("/v1.0/card/streaming")]
            progress_frames = [c for c in streaming_calls if c["body"]["content"].startswith("⏳")]
            content_frames = [c for c in streaming_calls if not c["body"]["content"].startswith("⏳")]
            self.assertTrue(progress_frames)  # long tool phase showed visible progress
            self.assertIn("正在查阅项目清单", progress_frames[0]["body"]["content"])
            self.assertEqual(len(content_frames), 3)  # chunk0 + chunk2 + finalize
            self.assertFalse(content_frames[0]["body"]["isFinalize"])
            self.assertFalse(content_frames[1]["body"]["isFinalize"])
            self.assertTrue(content_frames[2]["body"]["isFinalize"])
            self.assertTrue(content_frames[2]["body"]["isFull"])
            # Table blank line inserted cleanly
            self.assertIn("详情：\n\n| 项 | 值 |", content_frames[2]["body"]["content"])

            # 4) Final PUT /v1.0/card/instances sets FINISHED + widened layout (table present) + summary + button
            final_call = card_calls[-1]
            self.assertTrue(final_call["url"].endswith("/v1.0/card/instances"))
            final_params = final_call["body"]["cardData"]["cardParamMap"]
            self.assertEqual(final_params["flowStatus"], AI_CARD_STATUS_FINISHED)
            self.assertEqual(final_params["autoLayout"], "true")
            self.assertEqual(json.loads(final_params["config"]), {"autoLayout": True})
            self.assertEqual(final_params["summary"], "结论：OIDC 密钥不匹配。")
            self.assertEqual(json.loads(final_params["sys_lastMessageI18n"])["ZH_CN"], "结论：OIDC 密钥不匹配。")
            self.assertEqual(final_params["action_text"], "查看原文")
            self.assertEqual(final_params["action_url"], "https://alidocs.dingtalk.com/i/nodes/doc-oidc")
            self.assertIn("btn-detail-light.png", final_params["action_icon_l"])
            self.assertIn("btn-detail-dark.png", final_params["action_icon_d"])
            # Ensure INPUTING update preceded first real content frame
            inputing_idx = next(
                i
                for i, c in enumerate(card_calls)
                if c["url"].endswith("/v1.0/card/instances")
                and c["body"]["cardData"]["cardParamMap"].get("flowStatus") == AI_CARD_STATUS_INPUTING
            )
            first_content_idx = next(
                i
                for i, c in enumerate(card_calls)
                if c["url"].endswith("/v1.0/card/streaming")
                and not c["body"]["content"].startswith("⏳")
            )
            self.assertLess(inputing_idx, first_content_idx)

    def test_streaming_card_ordinary_chat_hides_button_and_projects_link(self) -> None:
        recorded_http: list[dict[str, Any]] = []

        def _fake_http(
            method: str,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any] | None,
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            recorded_http.append({"method": method, "url": url, "body": body})
            if "/notable/bases/" in url:
                return (200, {"hasMore": False, "records": []})
            return (200, {"success": True})

        cfg = AppConfig(
            dingtalk=DingTalkConfig(
                mode="app_oto",
                app_key="app-k",
                app_secret="app-s",
                oto_user_ids=("owner1",),
                chat_card_template_id="chat-tpl-001.schema",
                projects_base_id="base123",
                projects_sheet_id="sheet456",
                operator_union_id="union-1",
            ),
        )
        cloud = DingTalkCloudClient(cfg.dingtalk, clock=FakeClock(), token_manager=_FakeTokenManager(), http_fn=_fake_http)

        # Case A: Short plain chat WITH sessionWebhook -> native text bubble (zero AI card calls!)
        webhook_replies: list[tuple[str, str]] = []
        llm_short = _FakeStreamingLLM(
            turns=[[_sse_line({"choices": [{"delta": {"content": "在的，有什么需要？"}}]}), b"data: [DONE]\n"]],
        )
        handler_short = BotChatHandler(
            config=cfg,
            get_status_fn=lambda limit: {"ok": True},
            cloud_client=cloud,
            llm_client=llm_short,
            reply_fn=lambda u, t: (webhook_replies.append((u, t)) or (200, "{}")),
            monotonic_fn=llm_short.monotonic,
        )
        handler_short.handle_stream_message(
            {
                "msgId": "m-short-bubble",
                "msgtype": "text",
                "text": {"content": "在吗"},
                "senderStaffId": "owner1",
                "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
            },
            background=False,
        )
        self.assertEqual(recorded_http, [])
        self.assertEqual(len(webhook_replies), 1)
        self.assertEqual(webhook_replies[0][1], "在的，有什么需要？")

        # Case A2: Ordinary short chat WITHOUT sessionWebhook (card-only) -> compact AI card, action hidden
        llm_plain = _FakeStreamingLLM(
            turns=[[_sse_line({"choices": [{"delta": {"content": "你好，随时待命。"}}]}), b"data: [DONE]\n"]],
        )
        handler = BotChatHandler(
            config=cfg,
            get_status_fn=lambda limit: {"ok": True},
            cloud_client=cloud,
            llm_client=llm_plain,
        )
        handler.handle_stream_message(
            {"msgId": "m-plain", "msgtype": "text", "text": {"content": "在吗"}, "senderStaffId": "owner1"},
            background=False,
        )
        final_plain = [c for c in recorded_http if c["url"].endswith("/v1.0/card/instances")][-1]["body"]["cardData"]["cardParamMap"]
        self.assertEqual(final_plain["flowStatus"], AI_CARD_STATUS_FINISHED)
        self.assertEqual(final_plain["autoLayout"], "false")
        self.assertEqual(json.loads(final_plain["config"]), {"autoLayout": False})
        self.assertEqual(final_plain["action_url"], "")
        self.assertEqual(final_plain["action_text"], "")

        # Case B: Projects tool -> "打开项目清单" button with base+sheet deep link
        recorded_http.clear()
        llm_proj = _FakeStreamingLLM(
            turns=[
                [
                    _sse_line({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "p1", "type": "function", "function": {"name": "list_projects", "arguments": "{}"}}]}}]}),
                    b"data: [DONE]\n",
                ],
                [_sse_line({"choices": [{"delta": {"content": "当前无项目。"}}]}), b"data: [DONE]\n"],
            ]
        )
        handler2 = BotChatHandler(
            config=cfg,
            get_status_fn=lambda limit: {"ok": True},
            cloud_client=cloud,
            llm_client=llm_proj,
        )
        handler2.handle_stream_message(
            {"msgId": "m-proj", "msgtype": "text", "text": {"content": "列出项目"}, "senderStaffId": "owner1"},
            background=False,
        )
        final_proj = [c for c in recorded_http if c["url"].endswith("/v1.0/card/instances")][-1]["body"]["cardData"]["cardParamMap"]
        self.assertEqual(final_proj["action_text"], "打开项目清单")
        self.assertEqual(
            final_proj["action_url"],
            "https://alidocs.dingtalk.com/i/nodes/base123?iframeQuery=entrance%3Ddata%26sheetId%3Dsheet456",
        )

    def test_streaming_card_failure_and_create_fallback(self) -> None:
        recorded_http: list[dict[str, Any]] = []

        def _fake_http(
            method: str,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any] | None,
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            recorded_http.append({"method": method, "url": url, "body": body})
            return (200, {"success": True})

        cfg = AppConfig(
            dingtalk=DingTalkConfig(
                mode="app_oto",
                app_key="app-k",
                app_secret="app-s",
                oto_user_ids=("owner1",),
                chat_card_template_id="chat-tpl-001.schema",
                operator_union_id="union-1",
            ),
        )
        cloud = DingTalkCloudClient(cfg.dingtalk, clock=FakeClock(), token_manager=_FakeTokenManager(), http_fn=_fake_http)

        # Case 1: LLM raises exception -> card transitions cleanly to FAILED
        llm_err = _FakeStreamingLLM(turns=[RuntimeError("gateway timeout")])
        handler = BotChatHandler(
            config=cfg,
            get_status_fn=lambda limit: {"ok": True},
            cloud_client=cloud,
            llm_client=llm_err,
        )
        handler.handle_stream_message(
            {"msgId": "m-fail", "msgtype": "text", "text": {"content": "测试失败"}, "senderStaffId": "owner1"},
            background=False,
        )
        fail_params = [c for c in recorded_http if c["url"].endswith("/v1.0/card/instances")][-1]["body"]["cardData"]["cardParamMap"]
        self.assertEqual(fail_params["flowStatus"], AI_CARD_STATUS_FAILED)
        self.assertIn("gateway timeout", fail_params["error_text"])
        self.assertEqual(fail_params["action_url"], "")

        # Case 2: createAndDeliver fails -> falls back to sessionWebhook reply
        def _fail_create_http(
            method: str,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any] | None,
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            return (500, {"code": "SystemError", "message": "card unavailable"})

        cloud_down = DingTalkCloudClient(
            cfg.dingtalk, clock=FakeClock(), token_manager=_FakeTokenManager(), http_fn=_fail_create_http
        )
        fallback_replies: list[tuple[str, str]] = []
        llm_ok = _FakeLLM([{"choices": [{"message": {"content": "回退成功"}}]}])
        handler_fb = BotChatHandler(
            config=cfg,
            get_status_fn=lambda limit: {"ok": True},
            cloud_client=cloud_down,
            llm_client=llm_ok,
            reply_fn=lambda u, t: (fallback_replies.append((u, t)) or (200, "{}")),
        )
        handler_fb.handle_stream_message(
            {
                "msgId": "m-fb",
                "msgtype": "text",
                "text": {"content": "测试回退"},
                "senderStaffId": "owner1",
                "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=xyz",
            },
            background=False,
        )
        self.assertEqual(len(fallback_replies), 1)
        self.assertEqual(fallback_replies[0][1], "回退成功")

    def test_reset_command_with_chat_card_enabled(self) -> None:
        recorded_http: list[dict[str, Any]] = []

        def _fake_http(
            method: str,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any] | None,
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            recorded_http.append({"method": method, "url": url, "body": body})
            return (200, {"success": True})

        cfg = AppConfig(
            dingtalk=DingTalkConfig(
                mode="app_oto",
                app_key="app-k",
                app_secret="app-s",
                oto_user_ids=("owner1",),
                chat_card_template_id="chat-tpl-001.schema",
                operator_union_id="union-1",
            ),
        )
        cloud = DingTalkCloudClient(cfg.dingtalk, clock=FakeClock(), token_manager=_FakeTokenManager(), http_fn=_fake_http)
        webhook_replies: list[tuple[str, str]] = []
        handler = BotChatHandler(
            config=cfg,
            get_status_fn=lambda limit: {"ok": True},
            cloud_client=cloud,
            llm_client=_FakeStreamingLLM([]),
            reply_fn=lambda u, t: (webhook_replies.append((u, t)) or (200, "{}")),
        )
        handler._save_history("owner1", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])

        # With sessionWebhook: instant reply via sessionWebhook without creating a blank streaming card
        code, _ = handler.handle_stream_message(
            {
                "msgId": "m-reset-1",
                "msgtype": "text",
                "text": {"content": " /RESET "},
                "senderStaffId": "owner1",
                "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
            },
            background=False,
        )
        self.assertEqual(code, 200)
        self.assertEqual(handler._get_history("owner1"), [])
        self.assertEqual(len(webhook_replies), 1)
        self.assertIn("已清空", webhook_replies[0][1])
        self.assertEqual(recorded_http, [])

        # Without sessionWebhook (card-only fallback): ensures INPUTING + streaming(isFinalize=True) + FINISHED
        code2, _ = handler.handle_stream_message(
            {
                "msgId": "m-reset-2",
                "msgtype": "text",
                "text": {"content": "/clear"},
                "senderStaffId": "owner1",
            },
            background=False,
        )
        self.assertEqual(code2, 200)
        stream_calls = [c for c in recorded_http if c["url"].endswith("/v1.0/card/streaming")]
        self.assertEqual(len(stream_calls), 1)
        self.assertTrue(stream_calls[0]["body"]["isFinalize"])
        self.assertIn("已清空", stream_calls[0]["body"]["content"])
        final_params = [c for c in recorded_http if c["url"].endswith("/v1.0/card/instances")][-1]["body"]["cardData"]["cardParamMap"]
        self.assertEqual(final_params["flowStatus"], AI_CARD_STATUS_FINISHED)

    def test_ops_tool_dispatch_and_ten_round_tool_limit(self) -> None:
        cfg = AppConfig(
            dingtalk=DingTalkConfig(
                mode="mock",
                oto_user_ids=("owner1",),
                wiki_root_node_id="wikiRoot0",
                operator_union_id="union-1",
            ),
            projects=(
                ProjectRuntimeConfig(
                    project_id="etscaper",
                    name="ETScaper",
                    github_repo="Lu-Mine/ETScaper",
                    systemd_units=(SystemdUnitConfig(unit="etscaper.service", allow_restart=True),),
                    health_urls=("http://127.0.0.1:8010/healthz",),
                ),
            ),
        )
        ops = OpsProbeService(
            cfg,
            cmd_runner=lambda argv, t: (
                0,
                "Id=etscaper.service\nLoadState=loaded\nActiveState=active\nSubState=running\nMainPID=100\n"
                if argv[0] == "systemctl"
                else "log line",
                "",
            ),
            http_probe_fn=lambda url, t: {"url": url, "ok": True, "status_code": 200, "latency_ms": 5, "error": ""},
            host_metrics_fn=lambda: {"loadavg": {"1m": 0.1}},
            docker_helper_path="/nonexistent/helper",
        )

        # Build 7 consecutive tool-calling turns (> old limit of 5, <= new limit of 10) + final reply
        llm_turns: list[dict[str, Any]] = []
        tool_seq = [
            ("inspect_runtime_status", {"project_id": "etscaper"}),
            ("probe_service_health", {"project_id": "etscaper"}),
            ("read_service_logs", {"source": "etscaper.service", "lines": 10}),
            ("restart_runtime_service", {"target": "etscaper.service", "confirm": False}),
            ("inspect_runtime_status", {"project_id": "etscaper", "include_host": False}),
            ("probe_service_health", {"url": "http://127.0.0.1:8010/healthz"}),
            ("restart_runtime_service", {"target": "sshd.service", "confirm": True}),
        ]
        for idx, (tname, targs) in enumerate(tool_seq):
            llm_turns.append(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"call_{idx}",
                                        "type": "function",
                                        "function": {"name": tname, "arguments": json.dumps(targs)},
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        llm_turns.append({"choices": [{"message": {"content": "ETScaper 运行正常，已完成 7 轮巡检。"}}]})

        fake_llm = _FakeLLM(llm_turns)
        handler = BotChatHandler(
            config=cfg,
            get_status_fn=lambda limit: {"ok": True},
            ops_probes=ops,
            llm_client=fake_llm,
        )
        reply = handler.generate_reply("owner1", "检查 ETScaper 运行态和日志")
        self.assertIn("ETScaper 运行正常", reply)
        self.assertEqual(len(fake_llm.calls), 8)
        # Verify the confirm=False pre-check and non-whitelisted block tool outputs reached the LLM context
        tool_messages = [m for m in fake_llm.calls[-1] if m.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 7)
        self.assertTrue(json.loads(tool_messages[3]["content"]).get("confirmation_required"))
        self.assertIn("target_not_whitelisted", json.loads(tool_messages[6]["content"]).get("error", ""))


class _StubWb2api:
    """Records bot tool calls and returns a canned panel view."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    def query(self, *, scope: str = "credits", hours: int | None = None, account: str | None = None) -> dict[str, Any]:
        self.calls.append({"scope": scope, "hours": hours, "account": account})
        return self.payload


class TestWb2apiBotTool(unittest.TestCase):
    def test_tool_is_registered_with_scope_parameter(self) -> None:
        names = [item["function"]["name"] for item in BOT_TOOL_DEFINITIONS]
        self.assertIn("get_wb2api_status", names)
        self.assertIn("get_wb2api_status", TOOL_STATUS_HINTS)
        spec = next(item for item in BOT_TOOL_DEFINITIONS if item["function"]["name"] == "get_wb2api_status")
        self.assertEqual(spec["function"]["parameters"]["properties"]["scope"]["enum"], ["credits", "usage", "health"])

    def test_tool_dispatches_scope_hours_and_account(self) -> None:
        stub = _StubWb2api({"summary": "12 个账号共 5321 积分；今日消耗 14.5。", "total_credits": 5321})
        fake_llm = _FakeLLM(
            [
                {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_wb2",
                                        "type": "function",
                                        "function": {
                                            "name": "get_wb2api_status",
                                            "arguments": json.dumps(
                                                {"scope": "usage", "hours": 72, "account": "lu-mine"}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
                {"choices": [{"message": {"content": "近 72 小时用了 55.5 积分。"}}]},
            ]
        )
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
            wb2api_client=stub,  # type: ignore[arg-type]
            llm_client=fake_llm,
        )
        reply = handler.generate_reply("owner1", "wb2api 最近三天用了多少积分")

        self.assertIn("55.5 积分", reply)
        self.assertEqual(stub.calls, [{"scope": "usage", "hours": 72, "account": "lu-mine"}])
        tool_messages = [m for m in fake_llm.calls[-1] if m.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertIn("5321", json.loads(tool_messages[0]["content"])["summary"])

    def test_unconfigured_client_reports_reason_to_llm(self) -> None:
        from xlumi_notify.wb2api import Wb2apiPanelClient as RealClient

        fake_llm = _FakeLLM(
            [
                {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_wb2",
                                        "type": "function",
                                        "function": {"name": "get_wb2api_status", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ]
                },
                {"choices": [{"message": {"content": "wb2api 还没配密钥。"}}]},
            ]
        )
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
            wb2api_client=RealClient(AppConfig().wb2api),
            llm_client=fake_llm,
        )
        handler.generate_reply("owner1", "wb2api 还有多少积分")
        tool_messages = [m for m in fake_llm.calls[-1] if m.get("role") == "tool"]
        payload = json.loads(tool_messages[0]["content"])
        self.assertEqual(payload["error"], "wb2api_not_configured")


class _StubOps:
    """Stands in for Wb2apiOps: records calls, replays canned payloads."""

    def __init__(self, raise_error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.raise_error = raise_error

    def _record(self, name: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"name": name, **kwargs})
        if self.raise_error is not None:
            raise self.raise_error
        return {"confirmation_required": True, "action": name}

    def automation(self, *, confirm: bool = False, steps: list[str] | None = None) -> dict[str, Any]:
        return self._record("automation", confirm=confirm, steps=steps)

    def automation_status(self) -> dict[str, Any]:
        return self._record("automation_status")

    def pause_account(self, *, account: str, days: int = 3, confirm: bool = False, reason: str = "") -> dict[str, Any]:
        return self._record("pause_account", account=account, days=days, confirm=confirm, reason=reason)

    def resume_account(self, *, account: str, confirm: bool = False) -> dict[str, Any]:
        return self._record("resume_account", account=account, confirm=confirm)

    def list_scheduled(self) -> dict[str, Any]:
        return self._record("scheduled")

    def burn_expiring(self, *, days: int = 0, confirm: bool = False) -> dict[str, Any]:
        return self._record("burn_expiring", days=days, confirm=confirm)

    def revert(self, *, confirm: bool = False) -> dict[str, Any]:
        return self._record("revert", confirm=confirm)


class TestWb2apiOpsTool(unittest.TestCase):
    def test_tool_is_registered_with_action_enum(self) -> None:
        spec = next(item for item in BOT_TOOL_DEFINITIONS if item["function"]["name"] == "operate_wb2api")
        self.assertEqual(
            spec["function"]["parameters"]["properties"]["action"]["enum"],
            [
                "automation",
                "automation_status",
                "pause_account",
                "resume_account",
                "scheduled",
                "burn_expiring",
                "revert",
            ],
        )
        self.assertEqual(spec["function"]["parameters"]["required"], ["action"])

    def test_dispatch_passes_action_parameters_and_confirm(self) -> None:
        stub = _StubOps()
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
            wb2api_ops=stub,  # type: ignore[arg-type]
        )
        result = handler._execute_tool(  # noqa: SLF001 - 直接验证分发层
            "owner1",
            "operate_wb2api",
            json.dumps({"action": "pause_account", "account": "lu-mine", "days": 2, "confirm": False, "reason": "出差"}),
        )
        self.assertTrue(result["confirmation_required"])
        self.assertEqual(
            stub.calls,
            [{"name": "pause_account", "account": "lu-mine", "days": 2, "confirm": False, "reason": "出差"}],
        )

    def test_confirm_flag_only_true_when_literally_true(self) -> None:
        stub = _StubOps()
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
            wb2api_ops=stub,  # type: ignore[arg-type]
        )
        handler._execute_tool("owner1", "operate_wb2api", json.dumps({"action": "revert", "confirm": "true"}))  # noqa: SLF001
        self.assertFalse(stub.calls[-1]["confirm"])

    def test_steps_and_days_defaults(self) -> None:
        stub = _StubOps()
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
            wb2api_ops=stub,  # type: ignore[arg-type]
        )
        handler._execute_tool(  # noqa: SLF001
            "owner1",
            "operate_wb2api",
            json.dumps({"action": "automation", "steps": ["checkin", "balance"], "confirm": True}),
        )
        handler._execute_tool("owner1", "operate_wb2api", json.dumps({"action": "burn_expiring"}))  # noqa: SLF001
        handler._execute_tool("owner1", "operate_wb2api", json.dumps({"action": "pause_account", "account": "x"}))  # noqa: SLF001
        self.assertEqual(stub.calls[0]["steps"], ["checkin", "balance"])
        self.assertEqual(stub.calls[1]["days"], 0)
        self.assertEqual(stub.calls[2]["days"], 3)

    def test_ambiguous_account_surfaces_candidates(self) -> None:
        from xlumi_notify.wb2api_ops import Wb2apiOpsError

        stub = _StubOps(
            raise_error=Wb2apiOpsError(
                "「u」匹配到 2 个账号",
                candidates=[{"nickname": "a", "uid": "u-1"}, {"nickname": "b", "uid": "u-2"}],
            )
        )
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
            wb2api_ops=stub,  # type: ignore[arg-type]
        )
        result = handler._execute_tool(  # noqa: SLF001
            "owner1", "operate_wb2api", json.dumps({"action": "pause_account", "account": "u", "confirm": True})
        )
        self.assertEqual(result["error"], "wb2api_ops_rejected")
        self.assertEqual(len(result["candidates"]), 2)

    def test_tool_without_ops_layer_explains_itself(self) -> None:
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
        )
        result = handler._execute_tool("owner1", "operate_wb2api", json.dumps({"action": "scheduled"}))  # noqa: SLF001
        self.assertEqual(result["error"], "wb2api_ops_unavailable")


class TestReplyMarkdownCompaction(unittest.TestCase):
    def test_blank_runs_and_trailing_spaces_are_collapsed(self) -> None:
        text = (
            "第一段结论   \n"
            "\n"
            "\n"
            "\n"
            "第二段\n"
            "\n"
            "\n"
            "| 项 | 值 |\n"
            "| --- | --- |\n"
            "| a | 1 |\n"
            "\n"
            "\n"
        )
        out = normalize_chat_markdown(text)
        self.assertEqual(out, "第一段结论\n\n第二段\n\n| 项 | 值 |\n| --- | --- |\n| a | 1 |")

    def test_headings_become_bold_and_fences_are_preserved(self) -> None:
        text = "# 标题\n\n```python\nprint(1)\n```\n\n\n尾句"
        out = normalize_chat_markdown(text)
        self.assertIn("**标题**", out)
        self.assertIn("```python\nprint(1)\n```", out)
        self.assertNotIn("\n\n\n", out)


class TestPromptLayering(unittest.TestCase):
    def test_standing_prompt_stays_minimal(self) -> None:
        # 常驻 prompt 不塞场景细则、排版规则、confirm 口径，交给模型自己判断。
        for keyword in ("wb2api", "12 行", "结论先行", "引用块", "restart_runtime_service", "operate_wb2api", "confirm=false"):
            self.assertNotIn(keyword, BOT_SYSTEM_PROMPT)
        self.assertIn("事实", BOT_SYSTEM_PROMPT)
        self.assertIn("工具", BOT_SYSTEM_PROMPT)


class TestModelOwnsReply(unittest.TestCase):
    def test_model_answer_is_not_overridden_by_tool_markdown(self) -> None:
        # 工具 markdown 只是素材，用户问概念时模型自己的解释必须原样保留。
        canon = "**12 个号 5604 分**（cn 3697 · global 1907）"
        stub = _StubWb2api({"summary": "12 个号共 5604 分", "markdown": canon})
        explanation = "还原点是把先烧阈值自动还原的时间；pause 只关参与选号，签到和余额刷新照常。"
        fake_llm = _FakeLLM(
            [
                {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_c1",
                                        "type": "function",
                                        "function": {"name": "get_wb2api_status", "arguments": json.dumps({"scope": "credits"})},
                                    }
                                ],
                            }
                        }
                    ]
                },
                {"choices": [{"message": {"content": explanation}}]},
            ]
        )
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
            wb2api_client=stub,  # type: ignore[arg-type]
            llm_client=fake_llm,
        )
        reply = handler.generate_reply("owner1", "还原点是什么，暂停后还会签到吗")
        self.assertEqual(reply, explanation)


class TestTurnCancellation(unittest.TestCase):
    def test_cancel_command_stops_running_turn(self) -> None:
        import threading

        class _BlockingLLM:
            is_configured = True

            def __init__(self) -> None:
                self.calls: list[Any] = []

            def complete(self, messages, tools=None):
                return {"choices": [{"message": {"content": "不该走这里"}}]}

            def stream_complete(self, messages, tools=None, *, on_text_delta=None, cancel_event=None):
                self.calls.append(list(messages))
                # 模拟长任务：边等边吐字，直到 cancel_event 置位。
                for chunk in range(200):
                    if cancel_event is not None and cancel_event.is_set():
                        raise _TurnCancelled()
                    if on_text_delta is not None:
                        on_text_delta("字", "".join(["字"] * (chunk + 1)))
                    time.sleep(0.01)
                return {"choices": [{"message": {"content": "不该走到这里"}}]}

        recorded_http: list[dict[str, Any]] = []

        def _fake_http(method: str, url: str, headers, body, timeout: float):
            recorded_http.append({"method": method, "url": url, "body": body})
            return (200, {"success": True})

        cfg = AppConfig(
            dingtalk=DingTalkConfig(
                mode="app_oto",
                app_key="app-k",
                app_secret="app-s",
                robot_code="app-k",
                oto_user_ids=("owner1",),
                chat_card_template_id="chat-tpl-001.schema",
            ),
        )
        clock = FakeClock()
        cloud = DingTalkCloudClient(
            cfg.dingtalk,
            clock=clock,
            token_manager=_FakeTokenManager(),
            http_fn=_fake_http,
        )
        llm = _BlockingLLM()
        handler = BotChatHandler(
            config=cfg,
            get_status_fn=lambda limit: {"ok": True},
            cloud_client=cloud,
            llm_client=llm,  # type: ignore[arg-type]
            async_card_stream=False,
        )
        result: dict[str, Any] = {}

        def _run_turn() -> None:
            try:
                card = ChatCardSession(
                    cloud=cloud,
                    config=cfg.dingtalk,
                    user_id="owner1",
                    template_id="chat-tpl-001.schema",
                )
                handler._run_chat_turn("owner1", "帮我跑个很长的任务", card=card)  # noqa: SLF001
                result["reply"] = "done"
            except Exception as exc:  # noqa: BLE001
                result["error"] = type(exc).__name__

        t = threading.Thread(target=_run_turn)
        t.start()
        time.sleep(0.15)
        # 取消命令必须命中正在跑的 turn
        self.assertTrue(handler.cancel_current_turn("owner1"))
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(result.get("error"), "_TurnCancelled")
        # turn 结束后注册表应清理干净
        self.assertNotIn("owner1", handler._active_turns)  # noqa: SLF001

    def test_cancel_command_with_no_active_turn(self) -> None:
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock")),
            get_status_fn=lambda limit: {"ok": True},
        )
        self.assertFalse(handler.cancel_current_turn("nobody"))

    def test_cancel_keywords_recognized(self) -> None:
        for word in ("停", "停止", "取消", "stop", "CANCEL", " 停一下 "):
            self.assertIn(word.strip().lower(), CANCEL_COMMANDS)
        self.assertNotIn("取消订单", CANCEL_COMMANDS)

    def test_handle_stream_message_cancel_acks_without_llm(self) -> None:
        replies: list[str] = []
        handler = BotChatHandler(
            config=AppConfig(dingtalk=DingTalkConfig(mode="mock", oto_user_ids=("owner1",))),
            get_status_fn=lambda limit: {"ok": True},
            reply_fn=lambda url, text: (replies.append(text) or (200, "{}")),
        )
        code, resp = handler.handle_stream_message(
            {
                "senderStaffId": "owner1",
                "msgId": "msg-cancel-1",
                "msgtype": "text",
                "text": {"content": "停"},
                "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=cancel",
            },
            background=False,
        )
        self.assertEqual(code, 200)
        self.assertTrue(resp["cancelled"] is False)
        self.assertEqual(replies, ["当前没有正在进行的回复。"])


if __name__ == "__main__":
    unittest.main()
