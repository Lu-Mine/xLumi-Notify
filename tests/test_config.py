"""Tests for configuration loading and strict production secret checks."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xlumi_notify.config import ConfigError, load_config


class TestConfig(unittest.TestCase):
    def test_dev_mode_loads_example_without_secrets(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = load_config(env_file=None, dev_mode=True)
            self.assertEqual(cfg.dingtalk.mode, "mock")
            self.assertEqual(len(cfg.github_repos), 4)
            self.assertIn("windows-backup", cfg.sources)
            self.assertIn("xlumi-apps", cfg.sources)
            self.assertEqual(
                sorted(m.id for m in cfg.monitors),
                ["ecs-pg-backup", "ecs-sqlite-backup", "etscaper-health", "windows-luminas-backup", "xlumi-site-probe"],
            )
            probe = next(m for m in cfg.monitors if m.kind == "probe")
            self.assertEqual(probe.probe_url, "https://xlumi.cn/healthz")
            self.assertEqual(probe.failure_threshold, 3)
            self.assertTrue(cfg.github_webhook_secret)

    def test_webhook_mode_requires_secrets(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "DINGTALK_MODE": "webhook",
                "XLUMI_NOTIFY_CONFIG": "config/sources.example.json",
            },
            clear=True,
        ):
            with self.assertRaises(ConfigError):
                load_config(env_file=None, dev_mode=False)

    def test_webhook_mode_validates_with_all_required_env(self) -> None:
        env = {
            "DINGTALK_MODE": "webhook",
            "XLUMI_NOTIFY_CONFIG": "config/sources.example.json",
            "GITHUB_WEBHOOK_SECRET": "gh-prod-secret",
            "SOURCE_TOKEN_WINDOWS_BACKUP": "tok-win",
            "SOURCE_TOKEN_XLUMI_APPS": "tok-app",
            "NEWAPI_ROUTEK_WEBHOOK_SECRET": "routek-secret",
            "DINGTALK_WEBHOOK_URL": "https://oapi.dingtalk.com/robot/send?access_token=dummy",
            "DINGTALK_SECRET": "SECdummy",
            "DINGTALK_AT_ON_ERROR": "mobiles",
            "DINGTALK_AT_MOBILES": "13800000000",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = load_config(env_file=None, dev_mode=False)
            self.assertEqual(cfg.dingtalk.mode, "webhook")
            self.assertEqual(cfg.dingtalk.at_on_error, "mobiles")
            self.assertEqual(cfg.dingtalk.at_mobiles, ("13800000000",))
            self.assertEqual(cfg.sources["windows-backup"].token, "tok-win")
            self.assertEqual(cfg.sources["routek"].webhook_secret, "routek-secret")

    def test_dev_cannot_combine_with_webhook_mode(self) -> None:
        with mock.patch.dict(os.environ, {"DINGTALK_MODE": "webhook"}, clear=True):
            with self.assertRaises(ConfigError):
                load_config(env_file=None, dev_mode=True)

    def test_app_oto_mode_requires_credentials_and_user_ids(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "DINGTALK_MODE": "app_oto",
                "XLUMI_NOTIFY_CONFIG": "config/sources.example.json",
            },
            clear=True,
        ):
            with self.assertRaises(ConfigError):
                load_config(env_file=None, dev_mode=False)

    def test_app_oto_mode_validates_with_all_required_env(self) -> None:
        env = {
            "DINGTALK_MODE": "app_oto",
            "XLUMI_NOTIFY_CONFIG": "config/sources.example.json",
            "GITHUB_WEBHOOK_SECRET": "gh-prod-secret",
            "SOURCE_TOKEN_WINDOWS_BACKUP": "tok-win",
            "SOURCE_TOKEN_XLUMI_APPS": "tok-app",
            "NEWAPI_ROUTEK_WEBHOOK_SECRET": "routek-secret",
            "DINGTALK_APP_KEY": "ding_test_key",
            "DINGTALK_APP_SECRET": "ding_test_secret",
            "DINGTALK_OTO_USER_IDS": "manager1234",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = load_config(env_file=None, dev_mode=False)
            self.assertEqual(cfg.dingtalk.mode, "app_oto")
            self.assertEqual(cfg.dingtalk.robot_code, "ding_test_key")
            self.assertEqual(cfg.dingtalk.oto_user_ids, ("manager1234",))

    def test_projects_config_loading_and_validation(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = load_config(env_file=None, dev_mode=True)
            by_id = {p.project_id: p for p in cfg.projects}
            self.assertIn("etscaper", by_id)
            self.assertIn("infra", by_id)
            nginx_units = {u.unit: u.allow_restart for u in by_id["infra"].systemd_units}
            self.assertFalse(nginx_units["nginx.service"])
            self.assertTrue(nginx_units["wb2api-lightcone-socks.service"])

        with tempfile.TemporaryDirectory() as td:
            bad_path = Path(td) / "bad_sources.json"
            bad_path.write_text(
                json.dumps(
                    {
                        "projects": [
                            {
                                "project_id": "demo",
                                "name": "Demo",
                                "log_paths": ["/var/log/../etc/shadow"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ConfigError):
                    load_config(config_path=str(bad_path), env_file=None, dev_mode=True)

            bad_unit = Path(td) / "bad_unit.json"
            bad_unit.write_text(
                json.dumps(
                    {
                        "projects": [
                            {
                                "project_id": "demo",
                                "name": "Demo",
                                "systemd_units": ["bad;rm -rf /"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ConfigError):
                    load_config(config_path=str(bad_unit), env_file=None, dev_mode=True)


    def _write_monitors_config(self, td: str, monitors: list[dict]) -> str:
        path = Path(td) / "sources_monitors.json"
        path.write_text(json.dumps({"monitors": monitors}, ensure_ascii=False), encoding="utf-8")
        return str(path)

    def test_monitor_kind_and_probe_settings_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            config_path = self._write_monitors_config(
                td,
                [
                    {
                        "id": "xlumi-main-probe",
                        "name": "xLumi 主站探活",
                        "source_id": "monitor-probe",
                        "kind": "probe",
                        "project_id": "xlumi",
                        "probe_url": "https://xlumi.cn/healthz",
                        "probe_interval_seconds": 120,
                        "probe_timeout_seconds": 3.5,
                        "failure_threshold": 2,
                        "cert_expiry_days": 7,
                        "alert_on_success": True,
                    },
                    {
                        "id": "windows-luminas-backup",
                        "name": "Windows -> LumiNAS 备份",
                        "source_id": "windows-backup",
                    },
                ],
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = load_config(config_path=config_path, env_file=None, dev_mode=True)

        by_id = {mon.id: mon for mon in cfg.monitors}
        probe = by_id["xlumi-main-probe"]
        self.assertEqual(probe.kind, "probe")
        self.assertEqual(probe.project_id, "xlumi")
        self.assertEqual(probe.probe_url, "https://xlumi.cn/healthz")
        self.assertEqual(probe.probe_interval_seconds, 120)
        self.assertEqual(probe.probe_timeout_seconds, 3.5)
        self.assertEqual(probe.failure_threshold, 2)
        self.assertEqual(probe.cert_expiry_days, 7)
        self.assertTrue(probe.alert_on_success)

        # Defaults must keep the existing dead-man's-switch behavior (success stays silent).
        heartbeat = by_id["windows-luminas-backup"]
        self.assertEqual(heartbeat.kind, "heartbeat")
        self.assertIsNone(heartbeat.probe_url)
        self.assertEqual(heartbeat.probe_interval_seconds, 300)
        self.assertEqual(heartbeat.probe_timeout_seconds, 8.0)
        self.assertEqual(heartbeat.failure_threshold, 3)
        self.assertEqual(heartbeat.cert_expiry_days, 14)
        self.assertEqual(heartbeat.project_id, "")
        self.assertFalse(heartbeat.alert_on_success)

    def test_probe_monitor_requires_probe_url(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            config_path = self._write_monitors_config(
                td,
                [{"id": "probe-only", "name": "Probe", "source_id": "monitor-probe", "kind": "probe"}],
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ConfigError):
                    load_config(config_path=config_path, env_file=None, dev_mode=True)

    def test_unknown_monitor_kind_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            config_path = self._write_monitors_config(
                td,
                [{"id": "weird", "name": "Weird", "source_id": "monitor-probe", "kind": "ping"}],
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ConfigError):
                    load_config(config_path=config_path, env_file=None, dev_mode=True)

    def test_alert_on_success_defaults_from_env_and_per_monitor_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            config_path = self._write_monitors_config(
                td,
                [
                    {"id": "inherit", "name": "Inherit", "source_id": "monitor-probe"},
                    {"id": "explicit-off", "name": "Off", "source_id": "monitor-probe", "alert_on_success": False},
                ],
            )
            with mock.patch.dict(os.environ, {"XLUMI_NOTIFY_ALERT_ON_SUCCESS": "1"}, clear=True):
                cfg = load_config(config_path=config_path, env_file=None, dev_mode=True)

        by_id = {mon.id: mon for mon in cfg.monitors}
        self.assertTrue(by_id["inherit"].alert_on_success)
        self.assertFalse(by_id["explicit-off"].alert_on_success)


    def test_wb2api_defaults_to_disabled_without_key(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = load_config(env_file=None, dev_mode=True)
        self.assertEqual(cfg.wb2api.base_url, "http://127.0.0.1:8318")
        self.assertEqual(cfg.wb2api.api_key, "")
        self.assertFalse(cfg.wb2api.enabled)
        self.assertEqual(cfg.wb2api.low_credit_threshold, 100)
        self.assertEqual(cfg.wb2api.expiry_warn_days, 7)
        self.assertEqual(cfg.wb2api.timeout_seconds, 8.0)

    def test_wb2api_env_overrides_and_validation(self) -> None:
        env = {
            "WB2API_BASE_URL": "https://api.xlumi.cn/",
            "WB2API_API_KEY": "wb2-key",
            "WB2API_LOW_CREDIT_THRESHOLD": "250",
            "WB2API_EXPIRY_WARN_DAYS": "3",
            "WB2API_TIMEOUT_SECONDS": "4.5",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = load_config(env_file=None, dev_mode=True)
        self.assertEqual(cfg.wb2api.base_url, "https://api.xlumi.cn")
        self.assertTrue(cfg.wb2api.enabled)
        self.assertEqual(cfg.wb2api.low_credit_threshold, 250)
        self.assertEqual(cfg.wb2api.expiry_warn_days, 3)
        self.assertEqual(cfg.wb2api.timeout_seconds, 4.5)

        for bad in (
            {"WB2API_BASE_URL": "127.0.0.1:8318"},
            {"WB2API_BASE_URL": "http://127.0.0.1:8318", "WB2API_TIMEOUT_SECONDS": "0"},
            {"WB2API_BASE_URL": "http://127.0.0.1:8318", "WB2API_EXPIRY_WARN_DAYS": "-1"},
        ):
            with mock.patch.dict(os.environ, bad, clear=True):
                with self.assertRaises(ConfigError):
                    load_config(env_file=None, dev_mode=True)

    def test_wb2api_json_config_wins_over_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sources_wb2api.json"
            path.write_text(
                json.dumps({"wb2api": {"base_url": "http://10.0.0.5:8318", "api_key": "json-key", "expiry_warn_days": 14}}),
                encoding="utf-8",
            )
            env = {"WB2API_BASE_URL": "http://127.0.0.1:8318", "WB2API_API_KEY": "env-key"}
            with mock.patch.dict(os.environ, env, clear=True):
                cfg = load_config(config_path=str(path), env_file=None, dev_mode=True)
        self.assertEqual(cfg.wb2api.base_url, "http://10.0.0.5:8318")
        self.assertEqual(cfg.wb2api.api_key, "json-key")
        self.assertEqual(cfg.wb2api.expiry_warn_days, 14)


if __name__ == "__main__":
    unittest.main()
