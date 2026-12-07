#!/usr/bin/env python3
"""Probe ETScaper local /healthz endpoint and report heartbeat to xLumi Notify."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


def _load_env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    if not os.path.exists(path):
        return values
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def main() -> int:
    env_file = os.environ.get("XLUMI_NOTIFY_ENV_FILE", "/var/lib/xlumi-notify/.env")
    file_env = _load_env_file(env_file)

    health_url = os.environ.get("ETSCAPER_HEALTH_URL", "http://127.0.0.1:8010/healthz")
    notify_url = os.environ.get("XLUMI_NOTIFY_LOCAL_URL", "http://127.0.0.1:8787/api/v1/events")
    token = os.environ.get("SOURCE_TOKEN_XLUMI_APPS") or file_env.get("SOURCE_TOKEN_XLUMI_APPS", "")
    if not token:
        print("Missing SOURCE_TOKEN_XLUMI_APPS", file=sys.stderr)
        return 2

    started = time.monotonic()
    ok = False
    detail = ""
    http_status = 0
    try:
        req = urllib.request.Request(health_url, method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            http_status = int(resp.status)
            body = json.loads(resp.read().decode("utf-8"))
            ok = http_status == 200 and bool(body.get("ok"))
            detail = f"HTTP {http_status} service={body.get('service', 'etscaper')}"
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code)
        detail = f"HTTP {exc.code}"
    except Exception as exc:
        detail = str(exc)[:180]

    latency_ms = int((time.monotonic() - started) * 1000)
    now_dt = datetime.now(timezone.utc)
    bucket = int(now_dt.timestamp() // 60)

    payload = {
        "source_id": "xlumi-apps",
        "event_type": "heartbeat.ok" if ok else "heartbeat.failed",
        "event_id": f"etscaper-hb-{bucket}",
        "monitor_id": "etscaper-health",
        "environment": "prod",
        "severity": "info" if ok else "error",
        "title": "ETScaper 健康心跳正常" if ok else "ETScaper 健康心跳异常",
        "summary": f"{detail} ({latency_ms}ms)" if ok else f"ETScaper /healthz 探测失败：{detail}",
        "occurred_at": now_dt.isoformat().replace("+00:00", "Z"),
        "url": "https://ets.xlumi.cn",
        "meta": {
            "http_status": http_status,
            "latency_ms": latency_ms,
        },
    }

    req = urllib.request.Request(
        notify_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp_text = resp.read().decode("utf-8")
        print(f"reported ok={ok} status={resp.status} body={resp_text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
