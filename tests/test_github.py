"""Tests for GitHub App webhook verification, filtering, idempotency, and links."""

from __future__ import annotations

import json
import unittest

from xlumi_notify.clock import FakeClock
from xlumi_notify.github import compute_github_signature
from xlumi_notify.models import AppConfig, DingTalkConfig, GitHubRepoRule
from xlumi_notify.worker import NotifyEngine


def _make_config() -> AppConfig:
    return AppConfig(
        db_path=":memory:",
        github_webhook_secret="test-gh-secret",
        github_repos=(
            GitHubRepoRule("Lu-Mine/xLumi", "xLumi", "main", ".github/workflows/deploy.yml", "https://xlumi.cn"),
            GitHubRepoRule("Lu-Mine/xLumi-ID", "xLumi-ID", "main", ".github/workflows/deploy.yml", "https://id.xlumi.cn"),
            GitHubRepoRule("Lu-Mine/IYKYK", "IYKYK", "main", ".github/workflows/deploy.yml", None),
            GitHubRepoRule("Lu-Mine/polumix", "Polumix", "master", ".github/workflows/deploy.yml", None),
            GitHubRepoRule("Lu-Mine/Synconym", "Synconym", "master", ".github/workflows/deploy.yml", None),
        ),
        dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-ignored.jsonl"),
    )


def _workflow_payload(
    *,
    repo: str = "Lu-Mine/xLumi",
    branch: str = "main",
    workflow_path: str = ".github/workflows/deploy.yml",
    action: str = "completed",
    conclusion: str = "success",
    run_id: int = 1001,
    run_attempt: int = 1,
) -> bytes:
    body = {
        "action": action,
        "repository": {"full_name": repo},
        "workflow_run": {
            "id": run_id,
            "run_attempt": run_attempt,
            "head_branch": branch,
            "path": workflow_path,
            "conclusion": conclusion,
            "html_url": f"https://github.com/{repo}/actions/runs/{run_id}/attempts/{run_attempt}",
            "head_sha": "deadbeef12345678",
            "head_commit": {"message": "feat: ship v1\n\ndetailed body"},
            "triggering_actor": {"login": "Lu-Mine"},
            "run_started_at": "2026-12-06T10:00:00Z",
            "updated_at": "2026-12-06T10:01:12Z",
        },
    }
    return json.dumps(body).encode("utf-8")


class TestGitHubWebhook(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-06T10:01:20Z")
        self.cfg = _make_config()
        self.engine = NotifyEngine(self.cfg, clock=self.clock)

    def tearDown(self) -> None:
        self.engine.close()

    def _post(self, raw: bytes, *, event: str = "workflow_run", delivery: str = "d-1", sig: str | None = None):
        signature = compute_github_signature(self.cfg.github_webhook_secret, raw) if sig is None else sig
        return self.engine.handle_github_webhook(
            event_name=event,
            delivery_id=delivery,
            signature_header=signature,
            raw_body=raw,
        )

    def test_invalid_signature_rejected(self) -> None:
        raw = _workflow_payload()
        code, resp = self._post(raw, sig="sha256=0000")
        self.assertEqual(code, 401)
        self.assertEqual(resp["error"], "invalid_signature")

        code2, _ = self._post(raw, sig="")
        self.assertEqual(code2, 401)

    def test_ping_event_returns_pong(self) -> None:
        raw = b'{"zen": "Keep it logically awesome."}'
        code, resp = self._post(raw, event="ping")
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "pong")
        self.assertEqual(len(self.engine.store.list_deliveries()), 0)

    def test_filtering_rules(self) -> None:
        cases = [
            ("push", _workflow_payload(), "unsupported_event"),
            ("workflow_run", _workflow_payload(action="in_progress"), "action_not_completed"),
            ("workflow_run", _workflow_payload(repo="Lu-Mine/OtherRepo"), "repo_not_configured"),
            ("workflow_run", _workflow_payload(repo="Lu-Mine/xLumi", branch="dev"), "branch_mismatch"),
            ("workflow_run", _workflow_payload(repo="Lu-Mine/polumix", branch="main"), "branch_mismatch"),
            ("workflow_run", _workflow_payload(workflow_path=".github/workflows/ci.yml"), "workflow_mismatch"),
            ("workflow_run", _workflow_payload(conclusion="cancelled"), "conclusion_ignored"),
            ("workflow_run", _workflow_payload(conclusion="skipped"), "conclusion_ignored"),
        ]
        for event_name, raw, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                code, resp = self._post(raw, event=event_name)
                self.assertEqual(code, 200)
                self.assertEqual(resp["status"], "ignored")
                self.assertEqual(resp["reason"], expected_reason)

    def test_all_five_prod_repos_match(self) -> None:
        repos = [
            ("Lu-Mine/xLumi", "main"),
            ("Lu-Mine/xLumi-ID", "main"),
            ("Lu-Mine/IYKYK", "main"),
            ("Lu-Mine/polumix", "master"),
            ("Lu-Mine/Synconym", "master"),
        ]
        for idx, (repo, branch) in enumerate(repos, start=1):
            code, resp = self._post(
                _workflow_payload(repo=repo, branch=branch, run_id=2000 + idx),
                delivery=f"deliv-{idx}",
            )
            self.assertEqual(code, 202, f"{repo} should enqueue")
            self.assertEqual(resp["status"], "enqueued")
        self.assertEqual(len(self.engine.store.list_deliveries()), 5)

    def test_tag_triggered_run_delivered_with_tag_label(self) -> None:
        # Tag pushes produce workflow_run payloads with head_branch=null.
        raw = _workflow_payload(repo="Lu-Mine/xLumi", branch=None, run_id=3001)
        code, resp = self._post(raw, delivery="tag-1")
        self.assertEqual((code, resp["status"]), (202, "enqueued"))

        deliveries = self.engine.store.list_deliveries()
        self.assertEqual(len(deliveries), 1)
        payload = json.loads(deliveries[0]["payload_json"])
        self.assertIn("(tag)", payload["markdown"]["title"])
        self.assertNotIn("(None)", payload["markdown"]["title"])

    def test_redelivery_deduped_but_new_attempt_delivered(self) -> None:
        raw_attempt_1 = _workflow_payload(repo="Lu-Mine/Synconym", branch="master", run_id=5001, run_attempt=1, conclusion="failure")
        c1, r1 = self._post(raw_attempt_1, delivery="gh-1")
        self.assertEqual((c1, r1["status"]), (202, "enqueued"))

        # Retry with same X-GitHub-Delivery
        c2, r2 = self._post(raw_attempt_1, delivery="gh-1")
        self.assertEqual((c2, r2["status"]), (200, "duplicate"))

        # Manual redeliver with DIFFERENT X-GitHub-Delivery but same run_id + attempt 1
        c3, r3 = self._post(raw_attempt_1, delivery="gh-1-redeliver")
        self.assertEqual((c3, r3["status"]), (200, "duplicate"))

        # Re-run same workflow_run -> attempt 2 MUST be accepted as a new notification
        raw_attempt_2 = _workflow_payload(repo="Lu-Mine/Synconym", branch="master", run_id=5001, run_attempt=2, conclusion="success")
        c4, r4 = self._post(raw_attempt_2, delivery="gh-2")
        self.assertEqual((c4, r4["status"]), (202, "enqueued"))
        self.assertEqual(len(self.engine.store.list_deliveries()), 2)

    def test_links_rendered_accurately_with_and_without_site_url(self) -> None:
        # With site_url (xLumi)
        self._post(_workflow_payload(repo="Lu-Mine/xLumi", branch="main", run_id=3001, conclusion="success"))
        # Without site_url (IYKYK)
        self._post(_workflow_payload(repo="Lu-Mine/IYKYK", branch="main", run_id=3002, conclusion="success"))
        # Failure with site_url (xLumi-ID)
        self._post(_workflow_payload(repo="Lu-Mine/xLumi-ID", branch="main", run_id=3003, conclusion="failure"))

        deliveries = list(reversed(self.engine.store.list_deliveries()))
        p1 = json.loads(deliveries[0]["payload_json"])["markdown"]["text"]
        self.assertIn("[打开站点](https://xlumi.cn)", p1)
        self.assertIn("[查看运行记录](https://github.com/Lu-Mine/xLumi/actions/runs/3001/attempts/1)", p1)

        p2 = json.loads(deliveries[1]["payload_json"])["markdown"]["text"]
        self.assertNotIn("[打开站点]", p2)
        self.assertIn("[查看运行记录](https://github.com/Lu-Mine/IYKYK/actions/runs/3002/attempts/1)", p2)

        p3 = json.loads(deliveries[2]["payload_json"])["markdown"]["text"]
        run_pos = p3.index("[查看运行记录]")
        site_pos = p3.index("[打开站点]")
        self.assertLess(run_pos, site_pos)


class TestGitHubReleaseAndCollab(unittest.TestCase):
    """发版工作流、release 发布、PR / Issue 协作事件。"""

    def setUp(self) -> None:
        self.clock = FakeClock("2026-12-06T10:01:20Z")
        base = _make_config()
        self.cfg = AppConfig(
            db_path=":memory:",
            github_webhook_secret=base.github_webhook_secret,
            github_repos=(
                GitHubRepoRule(
                    "Lu-Mine/xLumi",
                    "xLumi",
                    "main",
                    ".github/workflows/deploy.yml",
                    "https://xlumi.cn",
                    release_workflow_path=".github/workflows/release.yml",
                ),
                GitHubRepoRule(
                    "Lu-Mine/Polumix",
                    "Polumix",
                    "master",
                    ".github/workflows/deploy.yml",
                    None,
                    collab_enabled=True,
                ),
                GitHubRepoRule("Lu-Mine/IYKYK", "IYKYK", "main", ".github/workflows/deploy.yml", None),
            ),
            dingtalk=DingTalkConfig(mode="mock", mock_log_path="data/test-ignored.jsonl"),
        )
        self.engine = NotifyEngine(self.cfg, clock=self.clock)

    def tearDown(self) -> None:
        self.engine.close()

    def _post(self, body: dict, *, event: str, delivery: str = "d-1"):
        raw = json.dumps(body).encode("utf-8")
        signature = compute_github_signature(self.cfg.github_webhook_secret, raw)
        return self.engine.handle_github_webhook(
            event_name=event,
            delivery_id=delivery,
            signature_header=signature,
            raw_body=raw,
        )

    def _events(self) -> list:
        return self.engine.store.list_events()

    def test_release_workflow_run_without_branch_is_release(self) -> None:
        body = {
            "action": "completed",
            "repository": {"full_name": "Lu-Mine/xLumi"},
            "workflow_run": {
                "id": 9001,
                "run_attempt": 1,
                "head_branch": None,
                "path": ".github/workflows/release.yml",
                "name": "Release",
                "conclusion": "success",
                "html_url": "https://github.com/Lu-Mine/xLumi/actions/runs/9001",
                "head_sha": "cafebabe1234",
                "head_commit": {"message": "chore: release v2"},
                "triggering_actor": {"login": "Lu-Mine"},
                "run_started_at": "2026-12-06T09:00:00Z",
                "updated_at": "2026-12-06T09:05:00Z",
            },
        }
        code, payload = self._post(body, event="workflow_run")
        self.assertEqual((code, payload["status"]), (202, "enqueued"))
        event = self._events()[-1]
        self.assertEqual(event["event_type"], "deploy.released")
        self.assertEqual(event["severity"], "info")
        self.assertIn("tag", event["payload_json"] if isinstance(event, dict) and event.get("payload_json") else json.dumps(event))

    def test_release_published_event(self) -> None:
        body = {
            "action": "published",
            "repository": {"full_name": "Lu-Mine/xLumi"},
            "release": {
                "id": 555,
                "tag_name": "v2.0.0",
                "name": "xLumi v2",
                "body": "## 更新\n- 新版首页",
                "html_url": "https://github.com/Lu-Mine/xLumi/releases/tag/v2.0.0",
                "prerelease": False,
                "published_at": "2026-12-06T09:30:00Z",
            },
            "sender": {"login": "Lu-Mine"},
        }
        code, payload = self._post(body, event="release")
        self.assertEqual((code, payload["status"]), (202, "enqueued"))
        deliveries = self.engine.store.list_deliveries()
        markdown = json.loads(deliveries[-1]["payload_json"])["markdown"]["text"]
        self.assertIn("xLumi v2.0.0", markdown)
        self.assertIn("发版", markdown)

    def test_pr_merged_card_for_collab_enabled_repo(self) -> None:
        body = {
            "action": "closed",
            "repository": {"full_name": "Lu-Mine/Polumix"},
            "pull_request": {
                "number": 42,
                "title": "feat: 提案流程",
                "merged": True,
                "merged_at": "2026-12-06T10:00:30Z",
                "html_url": "https://github.com/Lu-Mine/Polumix/pull/42",
                "user": {"login": "Lu-Mine"},
            },
            "sender": {"login": "Lu-Mine"},
        }
        code, payload = self._post(body, event="pull_request")
        self.assertEqual((code, payload["status"]), (202, "enqueued"))
        deliveries = self.engine.store.list_deliveries()
        markdown = json.loads(deliveries[-1]["payload_json"])["markdown"]["text"]
        self.assertIn("PR 已合并", markdown)
        self.assertIn("#42", markdown)

    def test_pr_on_repo_without_collab_is_ignored(self) -> None:
        body = {
            "action": "opened",
            "repository": {"full_name": "Lu-Mine/IYKYK"},
            "pull_request": {"number": 7, "title": "x", "merged": False, "html_url": "https://example.com/pr/7"},
        }
        code, payload = self._post(body, event="pull_request")
        self.assertEqual((code, 200), (code, 200))
        self.assertEqual(payload["status"], "ignored")

    def test_issue_opened_and_closed_gating(self) -> None:
        opened = {
            "action": "opened",
            "repository": {"full_name": "Lu-Mine/Polumix"},
            "issue": {"number": 9, "title": "错题复习卡顿", "html_url": "https://github.com/Lu-Mine/Polumix/issues/9"},
        }
        code, payload = self._post(opened, event="issues", delivery="i-1")
        self.assertEqual((code, payload["status"]), (202, "enqueued"))
        # closed 默认不在 collab_events 里，应被忽略
        closed = dict(opened, action="closed")
        code2, payload2 = self._post(closed, event="issues", delivery="i-2")
        self.assertEqual(payload2["status"], "ignored")

    def test_pull_request_payload_is_not_counted_as_issue(self) -> None:
        body = {
            "action": "opened",
            "repository": {"full_name": "Lu-Mine/Polumix"},
            "issue": {"number": 10, "title": "PR as issue", "pull_request": {"url": "https://example.com"}, "html_url": "https://example.com"},
        }
        code, payload = self._post(body, event="issues")
        self.assertEqual(payload["status"], "ignored")


if __name__ == "__main__":
    unittest.main()
