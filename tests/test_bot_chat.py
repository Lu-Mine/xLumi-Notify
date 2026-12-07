from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from xlumi_notify.bot_chat import (
    BotChatHandler,
    compute_bot_callback_signature,
    verify_bot_callback_signature,
)
from xlumi_notify.clock import FakeClock
from xlumi_notify.models import AppConfig, DingTalkConfig
from xlumi_notify.worker import NotifyEngine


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
                    mock_log_path=str(Path(td) / "mock.jsonl"),
                ),
            )
            clock = FakeClock()
            engine = NotifyEngine(cfg, clock=clock)
            try:
                engine.store.upsert_project(
                    project_id="etscaper",
                    name="ETScaper",
                    path="E:\\AgentProjects\\ETScaper",
                    category="学习",
                    truth_mode="A",
                    status="active",
                    todo_prefix="[ETScaper]",
                    note="已接心跳",
                    now=clock.now(),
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
                                            }
                                        ],
                                    }
                                }
                            ]
                        },
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": "当前学习类项目有 ETScaper（A 类，active）。",
                                    }
                                }
                            ]
                        },
                    ]
                )
                handler = BotChatHandler(
                    config=cfg,
                    get_status_fn=lambda limit: engine.get_status_payload(limit=limit),
                    list_projects_fn=lambda cat, st: engine.store.list_projects(category=cat, status=st),
                    upsert_project_fn=lambda d: engine.store.upsert_project(now=clock.now(), **d),
                    touch_project_fn=lambda pid, note, st: engine.store.touch_project(
                        pid, note=note, status=st, now=clock.now()
                    ),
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

                # Valid owner message triggers tool call and posts reply
                ok_body = json.dumps(
                    {
                        "msgId": "m-1",
                        "msgtype": "text",
                        "text": {"content": "学习类项目有哪些？"},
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
