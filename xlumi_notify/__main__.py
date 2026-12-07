"""CLI entry point: python -m xlumi_notify [serve | demo | check-config]."""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys

from .config import ConfigError, load_config
from .demo import run_demo
from .server import run_server
from .worker import NotifyEngine


def _configure_logging(verbose: bool) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m xlumi_notify",
        description="xLumi Notify: lightweight GitHub deploy & backup watchdog -> DingTalk service",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run zero-secret local end-to-end demo (no real keys)")
    p_demo.set_defaults(command="demo")

    p_serve = sub.add_parser("serve", help="Start HTTP server and background worker")
    p_serve.add_argument("--config", default=None, help="Path to sources JSON config")
    p_serve.add_argument("--env-file", default=".env", help="Path to .env file (default: .env)")
    p_serve.add_argument("--dev", action="store_true", help="Local mock mode with ephemeral dev tokens")
    p_serve.add_argument("--host", default=None, help="Override bind host")
    p_serve.add_argument("--port", type=int, default=None, help="Override bind port")

    p_check = sub.add_parser("check-config", help="Validate configuration without starting the server")
    p_check.add_argument("--config", default=None, help="Path to sources JSON config")
    p_check.add_argument("--env-file", default=".env", help="Path to .env file (default: .env)")
    p_check.add_argument("--dev", action="store_true", help="Validate with dev defaults")

    args = parser.parse_args(argv)
    _configure_logging(args.verbose)

    if args.command == "demo":
        return run_demo()

    try:
        cfg = load_config(args.config, env_file=args.env_file, dev_mode=bool(args.dev))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.command == "check-config":
        print(
            f"Config OK: mode={cfg.dingtalk.mode}, db={cfg.db_path}, "
            f"github_repos={len(cfg.github_repos)}, sources={len(cfg.sources)}, monitors={len(cfg.monitors)}"
        )
        return 0

    if args.command == "serve":
        if args.host is not None:
            cfg = dataclasses.replace(cfg, host=args.host)
        if args.port is not None:
            cfg = dataclasses.replace(cfg, port=args.port)
        if args.dev:
            logging.getLogger("xlumi_notify").info(
                "Running in --dev mock mode (mock log: %s, github_secret=dev-github-webhook-secret, "
                "source tokens: dev-token-<source_id>, admin_token=dev-admin-token)",
                cfg.dingtalk.mock_log_path,
            )
        engine = NotifyEngine(cfg)
        run_server(engine, host=cfg.host, port=cfg.port)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
