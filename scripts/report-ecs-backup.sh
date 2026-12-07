#!/usr/bin/env bash
# Report an ECS backup / scheduled-job outcome to xLumi Notify (POST /api/v1/events).
#
# Holds only the scoped xlumi-apps source token (never DingTalk credentials) and never
# sends logs, payload bodies, OTPs or secrets — meta carries snapshot path/size only.
#
# Usage:
#   report-ecs-backup.sh --monitor ecs-pg-backup --status succeeded \
#       --event-id pg-backup-202612080600 --label xlumi_id \
#       --snapshot /var/backups/pg/xlumi_id-20261208-0600.dump \
#       --summary "xlumi_id dump 111 KB" --best-effort
#
# Exit codes: 0 reported (or --best-effort swallowed the failure), 1 report failed,
#             2 usage / configuration error.
set -uo pipefail

PROG="$(basename "$0")"
DEFAULT_ENDPOINT="${XLUMI_NOTIFY_LOCAL_URL:-http://127.0.0.1:8787/api/v1/events}"
DEFAULT_ENV_FILE="${XLUMI_NOTIFY_ENV_FILE:-/var/lib/xlumi-notify/.env}"
DEFAULT_TIMEOUT=10
SUMMARY_MAX=480

STATUS=""
MONITOR=""
SUMMARY=""
EVENT_ID=""
SNAPSHOT=""
URL=""
PROJECT=""
LABEL=""
ENVIRONMENT="prod"
ENDPOINT="$DEFAULT_ENDPOINT"
ENV_FILE="$DEFAULT_ENV_FILE"
TIMEOUT="$DEFAULT_TIMEOUT"
BEST_EFFORT=0
QUIET=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --status) STATUS="${2:-}"; shift 2 ;;
    --monitor|--monitor-id) MONITOR="${2:-}"; shift 2 ;;
    --summary) SUMMARY="${2:-}"; shift 2 ;;
    --event-id) EVENT_ID="${2:-}"; shift 2 ;;
    --snapshot) SNAPSHOT="${2:-}"; shift 2 ;;
    --url) URL="${2:-}"; shift 2 ;;
    --project|--project-id) PROJECT="${2:-}"; shift 2 ;;
    --label) LABEL="${2:-}"; shift 2 ;;
    --environment) ENVIRONMENT="${2:-}"; shift 2 ;;
    --endpoint) ENDPOINT="${2:-}"; shift 2 ;;
    --env-file|--token-file) ENV_FILE="${2:-}"; shift 2 ;;
    --timeout) TIMEOUT="${2:-}"; shift 2 ;;
    --quiet) QUIET=1; shift ;;
    --best-effort) BEST_EFFORT=1; shift ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "$PROG: unknown argument: $1" >&2; exit 2 ;;
  esac
done

fail_usage() {
  echo "$PROG: $1" >&2
  exit 2
}

report_failed() {
  if [ "$BEST_EFFORT" = "1" ]; then
    echo "$PROG: warning: notify report failed ($1) — job result unaffected" >&2
    exit 0
  fi
  echo "$PROG: notify report failed: $1" >&2
  exit 1
}

[ -n "$MONITOR" ] || fail_usage "--monitor is required"
[ -n "$STATUS" ] || fail_usage "--status is required"
case "$STATUS" in
  succeeded|failed) ;;
  *) fail_usage "--status must be succeeded or failed" ;;
esac
[ -n "$SUMMARY" ] || fail_usage "--summary is required"
[ -n "$ENDPOINT" ] || fail_usage "--endpoint (or XLUMI_NOTIFY_LOCAL_URL) is not set"

clean_summary="$(printf '%s' "$SUMMARY" | tr '\r\n\t' '   ' | tr -s ' ' | sed 's/^ *//; s/ *$//')"
if [ "${#clean_summary}" -gt "$SUMMARY_MAX" ]; then
  clean_summary="${clean_summary:0:$((SUMMARY_MAX - 1))}…"
fi

if [ -z "$EVENT_ID" ]; then
  EVENT_ID="$MONITOR-$STATUS-$(date -u +%Y%m%d%H%M%S)"
fi
case "$EVENT_ID" in
  *[![:alnum:]._:/-]*) fail_usage "--event-id may only contain letters, digits, . _ : / -" ;;
esac

snapshot_path=""
snapshot_bytes=""
if [ -n "$SNAPSHOT" ]; then
  snapshot_path="$SNAPSHOT"
  if [ -f "$SNAPSHOT" ]; then
    snapshot_bytes="$(stat -c %s "$SNAPSHOT" 2>/dev/null || true)"
  fi
  if [ "${#snapshot_path}" -gt 160 ]; then
    snapshot_path="$(basename "$SNAPSHOT")"
  fi
fi

token="${SOURCE_TOKEN_XLUMI_APPS:-}"
if [ -z "$token" ] && [ -r "$ENV_FILE" ]; then
  token="$(sed -n 's/^[[:space:]]*SOURCE_TOKEN_XLUMI_APPS[[:space:]]*=[[:space:]]*//p' "$ENV_FILE" \
    | tail -n 1 | sed 's/[[:space:]]*$//' \
    | sed 's/^"\(.*\)"$/\1/' | sed "s/^'\(.*\)'$/\1/")"
fi
[ -n "$token" ] || report_failed "SOURCE_TOKEN_XLUMI_APPS missing (env not set and $ENV_FILE unreadable)"

work_dir="$(mktemp -d /tmp/xlumi-report.XXXXXX)" || report_failed "mktemp failed"
trap 'rm -rf "$work_dir"' EXIT

EV_EVENT_ID="$EVENT_ID" \
EV_EVENT_TYPE="backup.$STATUS" \
EV_MONITOR="$MONITOR" \
EV_SUMMARY="$clean_summary" \
EV_ENVIRONMENT="$ENVIRONMENT" \
EV_STATUS="$STATUS" \
EV_URL="$URL" \
EV_PROJECT="$PROJECT" \
EV_LABEL="$LABEL" \
EV_SNAPSHOT="$snapshot_path" \
EV_SNAPSHOT_BYTES="$snapshot_bytes" \
EV_HOST="$(hostname -s 2>/dev/null || echo unknown)" \
EV_OCCURRED="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
python3 - "$work_dir/payload.json" <<'PY' || report_failed "payload rendering failed"
import json
import os
import sys

meta = {}
if os.environ.get("EV_SNAPSHOT"):
    meta["snapshot"] = os.environ["EV_SNAPSHOT"]
if os.environ.get("EV_SNAPSHOT_BYTES"):
    try:
        meta["snapshot_bytes"] = int(os.environ["EV_SNAPSHOT_BYTES"])
    except ValueError:
        pass
if os.environ.get("EV_PROJECT"):
    meta["project_id"] = os.environ["EV_PROJECT"]
if os.environ.get("EV_LABEL"):
    meta["label"] = os.environ["EV_LABEL"]
if os.environ.get("EV_HOST"):
    meta["host"] = os.environ["EV_HOST"]

payload = {
    "event_id": os.environ["EV_EVENT_ID"],
    "event_type": os.environ["EV_EVENT_TYPE"],
    "monitor_id": os.environ["EV_MONITOR"],
    "environment": os.environ["EV_ENVIRONMENT"],
    "severity": "error" if os.environ.get("EV_STATUS") == "failed" else "info",
    "summary": os.environ["EV_SUMMARY"],
    "occurred_at": os.environ["EV_OCCURRED"],
    "meta": meta,
}
url = os.environ.get("EV_URL") or ""
if url:
    payload["url"] = url

if len(meta) > 10:
    print("meta holds more than 10 keys", file=sys.stderr)
    raise SystemExit(1)

with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
PY

http_code="$(curl -sS --max-time "$TIMEOUT" \
  -o "$work_dir/response.json" -w '%{http_code}' \
  -H "Authorization: Bearer $token" \
  -H "Content-Type: application/json; charset=utf-8" \
  --data-binary @"$work_dir/payload.json" \
  "$ENDPOINT" 2>"$work_dir/curl.err")"
curl_rc=$?
resp_body="$(cat "$work_dir/response.json" 2>/dev/null || true)"
resp_err="$(cat "$work_dir/curl.err" 2>/dev/null || true)"

if [ "$curl_rc" -ne 0 ]; then
  report_failed "curl exit $curl_rc ${resp_err:-$resp_body}"
fi
case "$http_code" in
  200|202)
    [ "$QUIET" = "1" ] || echo "$PROG: reported backup.$STATUS monitor=$MONITOR id=$EVENT_ID http=$http_code $resp_body"
    exit 0
    ;;
  *)
    report_failed "http=$http_code $resp_body"
    ;;
esac
