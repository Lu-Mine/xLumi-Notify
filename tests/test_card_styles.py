"""Tests for the DingTalk card type registry: per-type layout, longest-prefix matching, severity fallback."""

from __future__ import annotations

import json
import unittest

from xlumi_notify.dingtalk import (
    TYPE_STYLES,
    render_card_params,
    render_dingtalk_payload,
    resolve_type_style,
)
from xlumi_notify.models import DingTalkConfig, NormalizedEvent


def _event(
    event_type: str,
    *,
    meta: dict | None = None,
    severity: str = "info",
    title: str = "",
    summary: str = "事件摘要",
    url: str | None = None,
    secondary_url: str | None = None,
    event_key: str = "evt-1",
    environment: str = "prod",
    source_id: str = "xlumi-apps",
    monitor_id: str | None = None,
) -> NormalizedEvent:
    return NormalizedEvent(
        source_id=source_id,
        event_key=event_key,
        event_type=event_type,
        environment=environment,
        severity=severity,
        title=title or event_type,
        summary=summary,
        occurred_at="2026-12-10T06:05:00Z",
        url=url,
        secondary_url=secondary_url,
        meta=meta or {},
        monitor_id=monitor_id,
    )


def _card(event: NormalizedEvent) -> dict[str, str]:
    return render_card_params(event, summary_title="summary")["cardParamMap"]


class TestCardTypeStyles(unittest.TestCase):
    def test_backup_styles_grid_and_color(self) -> None:
        ok_card = _card(
            _event(
                "backup.succeeded",
                meta={
                    "snapshot_id": "snap-7a1c9e01",
                    "size_bytes": 1572864,
                    "target": "LumiNAS:/backups",
                },
                summary="snapshot 7a1c9e01 saved",
            )
        )
        self.assertEqual(ok_card["header_color"], "green")
        self.assertIn("/status-ok-light.png", ok_card["type_icon_light"])
        self.assertEqual(
            (ok_card["k1"], ok_card["v1"]), ("状态", "成功")
        )
        self.assertEqual((ok_card["k2"], ok_card["v2"]), ("快照", "snap-7a1c9e01"))
        self.assertEqual((ok_card["k3"], ok_card["v3"]), ("大小", "1.5 MB"))
        self.assertEqual((ok_card["k4"], ok_card["v4"]), ("目标", "LumiNAS:/backups"))
        self.assertIn("备份成功", ok_card["header_title"])

        bad_card = _card(_event("backup.failed", meta={"target": "LumiNAS:/backups"}))
        self.assertEqual(bad_card["header_color"], "red")
        self.assertIn("/status-err-light.png", bad_card["type_icon_light"])
        self.assertEqual(bad_card["v1"], "失败")
        # Missing meta keys degrade to "-" instead of blank cells or raw values.
        self.assertEqual(bad_card["v2"], "-")
        self.assertEqual(bad_card["v3"], "-")

    def test_heartbeat_styles(self) -> None:
        failed = _card(
            _event(
                "heartbeat.failed",
                meta={"probe_url": "https://api.xlumi.cn/healthz", "latency_ms": 542},
            )
        )
        self.assertEqual(failed["header_color"], "red")
        self.assertIn("/status-err-light.png", failed["type_icon_light"])
        self.assertIn("探活失败", failed["header_title"])
        self.assertEqual(failed["v1"], "失败")
        self.assertEqual(failed["v2"], "api.xlumi.cn/healthz")
        self.assertEqual(failed["v3"], "542ms")

        ok = _card(
            _event(
                "heartbeat.ok",
                meta={"probe_url": "https://api.xlumi.cn/healthz", "latency_ms": 88},
            )
        )
        self.assertEqual(ok["header_color"], "green")
        self.assertIn("/status-ok-light.png", ok["type_icon_light"])
        self.assertIn("探活正常", ok["header_title"])
        self.assertEqual(ok["v1"], "正常")
        self.assertEqual(ok["v3"], "88ms")

    def test_service_availability_styles(self) -> None:
        down = _card(
            _event(
                "service.down",
                severity="error",
                meta={
                    "project_id": "xlumi-web",
                    "url": "https://xlumi.cn/healthz",
                    "status_code": 502,
                    "tls_days_left": 41,
                },
            )
        )
        self.assertEqual(down["header_color"], "red")
        self.assertIn("/status-err-light.png", down["type_icon_light"])
        self.assertIn("服务不可达", down["header_title"])
        self.assertEqual((down["k1"], down["v1"]), ("状态", "不可达"))
        self.assertEqual(down["v2"], "xlumi-web")
        self.assertEqual(down["v3"], "502")
        self.assertEqual(down["v4"], "剩 41 天")

        up = _card(
            _event(
                "service.up",
                severity="recovery",
                meta={"project_id": "xlumi-web", "url": "https://xlumi.cn/healthz", "status_code": 200},
            )
        )
        self.assertEqual(up["header_color"], "green")
        self.assertIn("/status-recover-light.png", up["type_icon_light"])
        self.assertIn("服务恢复", up["header_title"])
        self.assertEqual(up["v1"], "已恢复")

    def test_service_cert_expiring_shows_days_left(self) -> None:
        card = _card(
            _event(
                "service.cert_expiring",
                severity="warning",
                meta={
                    "project_id": "id",
                    "url": "https://id.xlumi.cn",
                    "tls_days_left": 9,
                    "tls_not_after": "2026-12-19",
                },
            )
        )
        self.assertEqual(card["header_color"], "orange")
        self.assertIn("/status-warn-light.png", card["type_icon_light"])
        self.assertIn("证书将到期", card["header_title"])
        self.assertEqual((card["k1"], card["v1"]), ("剩余", "剩 9 天"))
        self.assertEqual(card["v2"], "id")
        self.assertEqual((card["k5"], card["v5"]), ("地址", "https://id.xlumi.cn"))

    def test_task_styles(self) -> None:
        done = _card(
            _event(
                "task.finished",
                meta={"project_id": "etscaper", "task_id": "sync-1284", "duration_seconds": 184},
            )
        )
        self.assertEqual(done["header_color"], "green")
        self.assertIn("任务完成", done["header_title"])
        self.assertEqual((done["k1"], done["v1"]), ("状态", "完成"))
        self.assertEqual(done["v2"], "etscaper")
        self.assertEqual(done["v3"], "sync-1284")
        self.assertEqual((done["k4"], done["v4"]), ("耗时", "3m04s"))

        failed = _card(_event("task.failed", severity="error", meta={"task_id": "sync-1285"}))
        self.assertEqual(failed["header_color"], "red")
        self.assertIn("任务失败", failed["header_title"])
        self.assertEqual(failed["v1"], "失败")

    def test_review_pending_style(self) -> None:
        card = _card(
            _event(
                "review.pending",
                meta={"project_id": "polumix", "item_id": "proposal-42", "count": 3},
            )
        )
        self.assertEqual(card["header_color"], "orange")
        self.assertIn("/status-warn-light.png", card["type_icon_light"])
        self.assertIn("待审", card["header_title"])
        self.assertEqual(card["v1"], "待审")
        self.assertEqual(card["v2"], "polumix")
        self.assertEqual(card["v3"], "proposal-42")
        self.assertEqual((card["k4"], card["v4"]), ("数量", "3 条"))

    def test_app_notice_style(self) -> None:
        card = _card(
            _event(
                "app.notice",
                title="IYKYK 新谜题已发布",
                meta={"project_id": "iykyk", "kind": "content"},
                url="https://iykyk.xlumi.cn",
            )
        )
        self.assertEqual(card["header_color"], "blue")
        self.assertIn("/status-info-light.png", card["type_icon_light"])
        self.assertIn("应用通知", card["header_title"])
        self.assertIn("IYKYK 新谜题已发布", card["header_title"])
        self.assertEqual((card["k1"], card["v1"]), ("类别", "content"))
        self.assertEqual(card["v2"], "iykyk")
        self.assertEqual(card["btn1_url"], "https://iykyk.xlumi.cn")

        escalated = _card(_event("app.notice", severity="error", meta={"kind": "crash"}))
        self.assertEqual(escalated["header_color"], "red")

    def test_expand_button_only_when_a_field_is_truncated(self) -> None:
        short = _card(_event("task.finished", summary="同步 3 份试卷，全部通过",
                             meta={"project_id": "etscaper", "task_id": "sync-1"}))
        self.assertEqual(short["expand_btn_text"], "")

        long_summary = "同步完成：" + "很长的内容" * 60
        long_card = _card(_event("task.finished", summary=long_summary,
                                 meta={"project_id": "etscaper", "task_id": "sync-2"}))
        self.assertEqual(long_card["expand_btn_text"], "展开全文")

    def test_expand_matches_what_the_card_face_can_show(self) -> None:
        # 89 个汉字的积分到期摘要：卡片正面只放两行，必须给展开按钮。
        expiry = _card(
            _event(
                "wb2api.expiry_soon",
                summary="7 天内到期 1427 分（最近 2026-12-20）：192****4079 262 分、"
                "192****2479 287 分、192****4184 287 分 等 5 个号",
                meta={
                    "project_id": "infra",
                    "total": 1427,
                    "nearest": "2026-12-20",
                    "window_days": 7,
                    "accounts": "192****4079 262 分、192****2479 287 分、192****4184 287 分 等 5 个号",
                },
            )
        )
        self.assertEqual(expiry["expand_btn_text"], "展开全文")

        # 88 个字符的英文 commit 标题同样超出一行两行。
        deploy = _card(
            _event(
                "deploy.succeeded",
                summary="fix(shares): track sticky sections across all handbook tabs and keep title sizes fixed",
                url="https://xlumi.cn",
                secondary_url="https://github.com/Lu-Mine/xLumi/actions/runs/1",
                meta={
                    "repo": "Lu-Mine/xLumi",
                    "display_name": "xLumi",
                    "branch": "main",
                    "commit_message": "fix(shares): track sticky sections across all handbook tabs and keep title sizes fixed",
                    "commit_sha": "f3c160b",
                    "duration_seconds": 139,
                    "actor": "Lu-Mine",
                },
            )
        )
        self.assertEqual(deploy["expand_btn_text"], "展开全文")

        # 一行放得下的探活结果不显示展开。
        healthy = _card(
            _event("monitor.recovered", summary="HTTP 200 service=etscaper (71ms)", url="https://ets.xlumi.cn")
        )
        self.assertEqual(healthy["expand_btn_text"], "")

        # 60 个字符的账号列表超出单行字段宽度。
        low = _card(
            _event(
                "wb2api.credits_low",
                summary="1 个账号低于阈值",
                meta={
                    "project_id": "infra",
                    "count": 1,
                    "threshold": 100,
                    "accounts": "192****4079 262 分、192****2479 287 分、192****4184 287 分 等 5 个号",
                    "total_credits": 1276,
                },
            )
        )
        self.assertEqual(low["expand_btn_text"], "展开全文")

    def test_longest_prefix_wins_over_family_prefix(self) -> None:
        # Registered exact keys plus family fallbacks must resolve by longest prefix.
        self.assertEqual(resolve_type_style("service.cert_expiring")[0], "service.cert_expiring")
        self.assertEqual(resolve_type_style("service.down")[0], "service.down")
        self.assertEqual(resolve_type_style("service.timeout")[0], "service")
        self.assertEqual(resolve_type_style("backup.succeeded.retry")[0], "backup.succeeded")
        self.assertEqual(resolve_type_style("service")[0], "service")
        self.assertIsNone(resolve_type_style("payment.refunded"))

        # cert_expiring must not be stolen by the service.down branch: orange, not red.
        cert = _card(
            _event("service.cert_expiring", severity="warning", meta={"tls_days_left": 12})
        )
        self.assertEqual(cert["header_color"], "orange")
        self.assertIn("证书将到期", cert["header_title"])

        # Unknown member of a known family still gets the family layout, not the severity fallback.
        unknown = _card(_event("service.timeout", severity="error", meta={"project_id": "xlumi-web"}))
        self.assertEqual(unknown["header_color"], "red")
        self.assertIn("服务不可达", unknown["header_title"])

    def test_unregistered_type_falls_back_to_severity_without_raw_event_type(self) -> None:
        card = _card(
            _event(
                "payment.refunded",
                severity="warning",
                title="退款失败",
                url="https://pay.xlumi.cn/refund/42",
            )
        )
        self.assertEqual(card["header_color"], "orange")
        self.assertEqual(card["header_title"], "退款失败")
        self.assertEqual((card["k1"], card["v1"]), ("环境", "prod"))
        self.assertEqual((card["k2"], card["v2"]), ("级别", "告警"))
        self.assertEqual((card["k3"], card["v3"]), ("来源", "xlumi-apps"))
        self.assertEqual((card["k4"], card["v4"]), ("类别", "payment"))
        self.assertNotIn("payment.refunded", json.dumps(card, ensure_ascii=False))
        self.assertEqual(card["btn1_url"], "https://pay.xlumi.cn/refund/42")

        no_url = _card(_event("payment.refunded", severity="error"))
        self.assertEqual(no_url["header_color"], "red")
        self.assertEqual(no_url["btn1_text"], "")
        self.assertEqual(no_url["btn1_url"], "")

    def test_registry_keeps_legacy_deploy_and_monitor_contract(self) -> None:
        self.assertIn("deploy.succeeded", TYPE_STYLES)
        self.assertIn("monitor.recovered", TYPE_STYLES)
        deploy = _card(
            _event(
                "deploy.succeeded",
                title="xLumi (main)",
                meta={
                    "repo": "Lu-Mine/xLumi",
                    "display_name": "xLumi",
                    "branch": "main",
                    "run_id": 12345,
                    "run_attempt": 1,
                    "commit_sha": "abc1234",
                    "commit_message": "feat: test",
                    "actor": "Lu-Mine",
                    "duration_seconds": 30,
                },
            )
        )
        self.assertEqual(deploy["header_color"], "green")
        self.assertEqual(deploy["source_label"], "GitHub Actions")
        self.assertEqual((deploy["k1"], deploy["v1"]), ("分支", "main"))

        recovered = render_card_params(
            _event(
                "monitor.recovered",
                severity="recovery",
                title="Windows -> LumiNAS 备份",
                monitor_id="windows-luminas-backup",
                meta={
                    "monitor_name": "Windows -> LumiNAS 备份",
                    "previous_state": "逾期后失败",
                    "incident_duration_hours": 3.5,
                },
            ),
            summary_title="[恢复] Windows 备份",
        )["cardParamMap"]
        self.assertEqual(recovered["header_color"], "green")
        self.assertEqual(recovered["header_title"], "Windows 备份 恢复")
        self.assertEqual(recovered["source_label"], "LumiNAS 备份")

    def test_markdown_channel_uses_same_layout_without_raw_type(self) -> None:
        payload = render_dingtalk_payload(
            _event(
                "service.down",
                severity="error",
                meta={
                    "project_id": "xlumi-web",
                    "url": "https://xlumi.cn/healthz",
                    "status_code": 502,
                },
            ),
            DingTalkConfig(mode="mock"),
        )
        text = payload["markdown"]["text"]
        self.assertIn("### 服务不可达 xlumi-web", text)
        self.assertIn("- 状态码：502", text)
        self.assertNotIn("类型：", text)
        self.assertNotIn("service.down", text)
        self.assertIn("https://xlumi.cn/healthz", text)
        self.assertTrue(payload["markdown"]["title"].startswith("[服务不可达]"))


if __name__ == "__main__":
    unittest.main()
