#!/usr/bin/env bash
# Dump one PostgreSQL database into /var/backups/pg and report the outcome to xLumi Notify.
# Runs as root from /etc/cron.d/xlumi-pg-backup; the dump itself still executes as the
# postgres user (peer auth), so dump files stay postgres:postgres.
#
# Usage: xlumi-pg-backup.sh <xlumi_id|polumix>
set -uo pipefail

DB="${1:-}"
PG_DIR="${XLUMI_PG_BACKUP_DIR:-/var/backups/pg}"
PG_USER="postgres"
RETENTION_DAYS=14
REPORT="${XLUMI_BACKUP_REPORT:-/opt/xlumi-notify/scripts/report-ecs-backup.sh}"
MONITOR="ecs-pg-backup"

case "$DB" in
  xlumi_id|polumix) ;;
  *) echo "usage: $(basename "$0") <xlumi_id|polumix>" >&2; exit 2 ;;
esac

mkdir -p "$PG_DIR" || { echo "cannot create $PG_DIR" >&2; exit 1; }

# xlumi_id runs every 6h (minute-resolution stamp); polumix runs daily (date stamp).
if [ "$DB" = "xlumi_id" ]; then
  STAMP="$(date +%Y%m%d-%H%M)"
else
  STAMP="$(date +%Y%m%d)"
fi
DST="$PG_DIR/${DB}-${STAMP}.dump"

runuser -u "$PG_USER" -- bash -c 'umask 002; exec pg_dump -Fc "$1" > "$2"' _ "$DB" "$DST"
rc=$?

if [ "$rc" -ne 0 ] || [ ! -s "$DST" ]; then
  rm -f "$DST"
  "$REPORT" --monitor "$MONITOR" --status failed \
    --event-id "pg-backup-${DB}-$(date +%Y%m%d%H%M)" \
    --label "$DB" --project "infra" \
    --summary "pg_dump 失败：${DB}（退出码 ${rc}），未产出快照" \
    --best-effort || true
  echo "pg_dump failed for ${DB} (exit ${rc})" >&2
  exit 1
fi

find "$PG_DIR" -maxdepth 1 -type f -name "${DB}-*.dump" -mtime +"$RETENTION_DAYS" -delete

bytes="$(stat -c %s "$DST" 2>/dev/null || echo 0)"
human="$(du -h "$DST" 2>/dev/null | cut -f1)"
"$REPORT" --monitor "$MONITOR" --status succeeded \
  --event-id "pg-backup-${DB}-$(date +%Y%m%d%H%M)" \
  --label "$DB" --project "infra" \
  --snapshot "$DST" \
  --summary "${DB} 备份完成 ${human}（${bytes} 字节）" \
  --best-effort || true

echo "pg_dump ok ${DB} -> ${DST} (${bytes} bytes)"
exit 0
