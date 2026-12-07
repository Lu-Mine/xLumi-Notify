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
            self.assertEqual(len(cfg.monitors), 2)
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


if __name__ == "__main__":
    unittest.main()
