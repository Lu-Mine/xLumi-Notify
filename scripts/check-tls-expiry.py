#!/usr/bin/env python3
"""Check TLS certificate expiry for the xlumi.cn whitelist and report to xLumi Notify.

Reads notAfter with the standard library only (`ssl`), and posts `service.cert_expiring`
to `POST /api/v1/events` when a certificate drops to the warning window (default 14 days).
The event carries no logs or secrets: meta holds tls_days_left, tls_not_after, url and
project_id.

Usage:
    check-tls-expiry.py                     # daily run: report only <=14 days left
    check-tls-expiry.py --dry-run           # print payloads, post nothing
    check-tls-expiry.py --warn-days 999 --only n0t1fy.xlumi.cn --prefix "【测试】"
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_DOMAINS = (
    "xlumi.cn",
    "id.xlumi.cn",
    "plm.xlumi.cn",
    "syn.xlumi.cn",
    "ets.xlumi.cn",
    "n0t1fy.xlumi.cn",
    "hbd.xlumi.cn",
    "api.xlumi.cn",
)

FALLBACK_PROJECTS = {
    "xlumi.cn": "xlumi",
    "id.xlumi.cn": "xlumi-id",
    "plm.xlumi.cn": "polumix",
    "syn.xlumi.cn": "synconym",
    "ets.xlumi.cn": "etscaper",
    "n0t1fy.xlumi.cn": "xlumi-notify",
    "hbd.xlumi.cn": "orrery",
    "api.xlumi.cn": "infra",
}

EVENT_ENDPOINT_DEFAULT = os.environ.get(
    "XLUMI_NOTIFY_LOCAL_URL", "http://127.0.0.1:8787/api/v1/events"
)
ENV_FILE_DEFAULT = os.environ.get("XLUMI_NOTIFY_ENV_FILE", "/var/lib/xlumi-notify/.env")
CONFIG_DEFAULT = os.environ.get("XLUMI_NOTIFY_CONFIG", "/var/lib/xlumi-notify/sources.json")


def load_env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path or not os.path.exists(path):
        return values
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_project_map(config_path: str) -> dict[str, str]:
    """host -> project_id, derived from sources.json so the config stays the single source."""
    mapping = dict(FALLBACK_PROJECTS)
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return mapping
    for project in raw.get("projects", []) or []:
        project_id = str(project.get("project_id") or "").strip()
        site_url = str(project.get("site_url") or "").strip()
        if not project_id or not site_url:
            continue
        host = site_url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
        if host:
            mapping[host] = project_id
    return mapping


def _decode_unverified(host: str, port: int, timeout: float) -> dict:
    """Fetch the served certificate with chain validation off, so expired certs stay readable."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
    pem = ssl.DER_cert_to_PEM_cert(der)
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False, encoding="ascii") as fh:
            fh.write(pem)
            tmp_path = fh.name
        return ssl._ssl._test_decode_cert(tmp_path)  # type: ignore[attr-defined]
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


def probe(host: str, port: int, timeout: float) -> dict:
    """Return cert facts for host; verified handshake first, unverified fallback second."""
    result: dict = {"domain": host, "hostname_ok": True, "verify_error": ""}
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                info = tls.getpeercert()
    except ssl.SSLCertVerificationError as exc:
        result["hostname_ok"] = False
        result["verify_error"] = str(exc.verify_message or exc)[:160]
        info = _decode_unverified(host, port, timeout)

    not_after = info.get("notAfter")
    if not not_after:
        raise ValueError("certificate has no notAfter field")
    expiry_epoch = ssl.cert_time_to_seconds(not_after)
    issuer_parts = [f"{k}={v}" for pair in info.get("issuer", ()) for k, v in pair]
    result["not_after"] = datetime.fromtimestamp(expiry_epoch, timezone.utc)
    result["days_left"] = int((expiry_epoch - time.time()) // 86400)
    result["issuer"] = ", ".join(issuer_parts)[:160]
    subject_parts = [f"{k}={v}" for pair in info.get("subject", ()) for k, v in pair]
    result["subject"] = ", ".join(subject_parts)[:160]
    return result


def build_event(
    fact: dict,
    *,
    project_id: str,
    warn_days: int,
    prefix: str,
) -> dict:
    domain = fact["domain"]
    days_left = fact["days_left"]
    not_after = fact["not_after"]
    title = "证书即将到期"
    summary = (
        f"{domain} 证书剩余 {days_left} 天（{not_after:%Y-%m-%d} 到期，"
        f"阈值 {warn_days} 天）"
    )
    if not fact["hostname_ok"]:
        title = "证书校验异常且即将到期"
        summary = f"{domain} 证书校验未通过（{fact['verify_error']}）；" + summary
    if prefix:
        title = f"{prefix}{title}"
        summary = f"{prefix}{summary}"

    meta = {
        "tls_days_left": days_left,
        "tls_not_after": f"{not_after:%Y-%m-%dT%H:%M:%SZ}",
        "url": f"https://{domain}/",
        "project_id": project_id,
        "domain": domain,
        "tls_hostname_ok": bool(fact["hostname_ok"]),
    }
    if fact.get("issuer"):
        meta["tls_issuer"] = fact["issuer"]

    return {
        "event_id": f"tls-expiry-{domain}-{days_left}d",
        "event_type": "service.cert_expiring",
        "environment": "prod",
        "severity": "error" if days_left <= 3 else "warning",
        "title": title,
        "summary": summary,
        "occurred_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "url": f"https://{domain}/",
        "meta": meta,
    }


def post_event(payload: dict, endpoint: str, token: str, timeout: float) -> tuple[int, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status), resp.read().decode("utf-8", "replace")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domains", nargs="+", default=list(DEFAULT_DOMAINS))
    parser.add_argument("--only", nargs="+", default=[], help="restrict to these domains")
    parser.add_argument("--warn-days", type=int, default=14)
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--endpoint", default=EVENT_ENDPOINT_DEFAULT)
    parser.add_argument("--env-file", default=ENV_FILE_DEFAULT)
    parser.add_argument("--config", default=CONFIG_DEFAULT)
    parser.add_argument("--prefix", default="", help="prefix for title/summary (manual tests)")
    parser.add_argument("--dry-run", action="store_true", help="print payloads, post nothing")
    parser.add_argument(
        "--notify-errors",
        action="store_true",
        help="also report probe failures as service.cert_check_failed",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 when any domain could not be probed (default: only report failures fail)",
    )
    args = parser.parse_args(argv)

    domains = [d.strip().lower() for d in (args.only or args.domains) if d.strip()]
    project_map = load_project_map(args.config)

    token = os.environ.get("SOURCE_TOKEN_XLUMI_APPS", "")
    if not token and not args.dry_run:
        token = load_env_file(args.env_file).get("SOURCE_TOKEN_XLUMI_APPS", "")
    if not token and not args.dry_run:
        print("Missing SOURCE_TOKEN_XLUMI_APPS", file=sys.stderr)
        return 2

    exit_code = 0
    probe_errors = 0
    expiring = 0
    for domain in domains:
        project_id = project_map.get(domain, "infra")
        try:
            fact = probe(domain, args.port, args.timeout)
        except Exception as exc:  # DNS, TCP, TLS, decode
            detail = f"{type(exc).__name__}: {exc}"[:180]
            print(f"{domain:18} ERROR {detail}", flush=True)
            probe_errors += 1
            if args.notify_errors and not args.dry_run:
                payload = {
                    "event_id": f"tls-check-failed-{domain}-{datetime.now(timezone.utc):%Y%m%d}",
                    "event_type": "service.cert_check_failed",
                    "environment": "prod",
                    "severity": "error",
                    "title": f"{args.prefix}证书探测失败：{domain}",
                    "summary": f"{domain} 证书探测失败：{detail}",
                    "occurred_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "url": f"https://{domain}/",
                    "meta": {"domain": domain, "project_id": project_id, "error": detail[:160]},
                }
                try:
                    status, text = post_event(payload, args.endpoint, token, args.timeout)
                    print(f"{domain:18} reported check_failed http={status} {text}", flush=True)
                except Exception as post_exc:
                    print(f"{domain:18} report failed: {post_exc}", file=sys.stderr, flush=True)
            continue

        state = "OK" if fact["hostname_ok"] else "VERIFY-FAIL"
        print(
            f"{domain:18} {fact['days_left']:>5}d left  {fact['not_after']:%Y-%m-%d}  "
            f"issuer={fact['issuer']}  {state}",
            flush=True,
        )
        if fact["days_left"] > args.warn_days:
            continue

        expiring += 1
        payload = build_event(
            fact,
            project_id=project_id,
            warn_days=args.warn_days,
            prefix=args.prefix,
        )
        if args.dry_run:
            print(json.dumps(payload, ensure_ascii=False), flush=True)
            continue
        try:
            status, text = post_event(payload, args.endpoint, token, args.timeout)
            print(f"{domain:18} reported cert_expiring http={status} {text}", flush=True)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            print(f"{domain:18} report failed http={exc.code} {body}", file=sys.stderr, flush=True)
            exit_code = 1
        except Exception as exc:
            print(f"{domain:18} report failed: {exc}", file=sys.stderr, flush=True)
            exit_code = 1

    print(
        f"summary: domains={len(domains)} probed={len(domains) - probe_errors} "
        f"probe_errors={probe_errors} expiring={expiring} warn_days={args.warn_days}"
        f"{' dry_run=1' if args.dry_run else ''}",
        flush=True,
    )
    if args.strict and probe_errors:
        exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
