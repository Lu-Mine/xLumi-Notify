#!/bin/sh
# xlumi-nas-report.sh —— 把 LumiNAS 的阵列/卷/Hyper Backup 状态报到 xLumi Notify。
#
# 三项检查：
#   1. /proc/mdstat：任一阵列不是 [UU]（降级/重建/缺盘）→ service.nas_degraded
#   2. /volume1 是否只读挂载 → service.nas_volume_readonly
#   3. Hyper Backup 最近一次结果与新鲜度 → service.nas_backup_failed / service.nas_backup_stale
# 每次运行都顺带发一条 heartbeat.nas_dsm：服务端心跳 monitor 靠它判断 NAS 上报是否断了。
#
# 依赖：/etc/xlumi-nas.env 里的 XLUMI_NOTIFY_URL 与 XLUMI_NAS_TOKEN（600，root）。
# 上报失败只写日志、退出 0，不干扰 NAS 自身任务。

set -u

ENV_FILE="${XLUMI_NAS_ENV:-/etc/xlumi-nas.env}"
LOG_FILE="${XLUMI_NAS_LOG:-/var/log/xlumi-nas-report.log}"
HB_LAST="/var/packages/HyperBackup/var/last_result/backup.last"
HB_MAX_AGE_HOURS="${XLUMI_NAS_HB_MAX_AGE_HOURS:-36}"

log() {
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >>"$LOG_FILE" 2>/dev/null || true
}

if [ -f "$ENV_FILE" ]; then
    # shellcheck disable=SC1090
    . "$ENV_FILE"
fi

URL="${XLUMI_NOTIFY_URL:-}"
TOKEN="${XLUMI_NAS_TOKEN:-}"
HOSTNAME_VALUE="$(hostname 2>/dev/null || echo nas)"

if [ -z "$URL" ] || [ -z "$TOKEN" ]; then
    log "missing XLUMI_NOTIFY_URL / XLUMI_NAS_TOKEN in $ENV_FILE; nothing sent"
    exit 0
fi

post_event() {
    event_type="$1"
    severity="$2"
    title="$3"
    summary="$4"
    SEQ="${SEQ:-0}"
    SEQ=$((SEQ + 1))
    event_id="nas-dsm-$(date +%Y%m%dT%H%M%S)-$SEQ"
    body=$(cat <<EOF
{"event_id":"$event_id","event_type":"$event_type","severity":"$severity","title":"$title","summary":"$summary","environment":"prod","monitor_id":"nas-dsm","meta":{"project_id":"infra"}}
EOF
)
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer $TOKEN" \
        -X POST "$URL" -d "$body" 2>>"$LOG_FILE")
    log "report $event_type -> http ${code:-000}"
}

# ---------------------------------------------------------------- RAID / 阵列
DEGRADED=""
if [ -r /proc/mdstat ]; then
    DEGRADED=$(awk '/^md[0-9]+ :/ {name=$1; line=$0} /\[[U_]+\]/ {if (line != "" && $0 !~ /\[U+\]/) {print name ":" line " -> " $0}; line=""}' /proc/mdstat 2>/dev/null)
    if grep -q "degraded" /proc/mdstat 2>/dev/null; then
        DEGRADED="${DEGRADED} $(grep -m1 'degraded' /proc/mdstat)"
    fi
fi

if [ -n "$DEGRADED" ]; then
    post_event "service.nas_degraded" "error" "LumiNAS 阵列降级" "mdstat: $(echo "$DEGRADED" | tr '\n' ' ' | cut -c1-160)"
fi

# ---------------------------------------------------------------- 卷只读
VOLUME_RO=""
VOLUME1_LINE=$(mount 2>/dev/null | grep " /volume1 " | head -1)
case "$VOLUME1_LINE" in
    *"(ro"*|*"(ro,"*) VOLUME_RO="mount 只读" ;;
esac
if [ -z "$VOLUME_RO" ] && [ -d /volume1 ]; then
    if ! ( : > /volume1/.xlumi-write-probe 2>/dev/null ); then
        VOLUME_RO="写入探测失败"
    else
        rm -f /volume1/.xlumi-write-probe 2>/dev/null
    fi
fi

if [ -n "$VOLUME_RO" ]; then
    post_event "service.nas_volume_readonly" "error" "LumiNAS 卷只读" "volume1: $VOLUME_RO"
fi

# ---------------------------------------------------------------- Hyper Backup
HB_STATE="unknown"
HB_SUMMARY=""
if [ -r "$HB_LAST" ]; then
    HB_RESULT=$(grep -m1 '^result=' "$HB_LAST" | cut -d= -f2- | tr -d '"')
    HB_ERROR=$(grep -m1 '^error=' "$HB_LAST" | cut -d= -f2- | tr -d '"')
    HB_SUCCESS_TS=$(grep -m1 '^last_backup_success_time=' "$HB_LAST" | cut -d= -f2- | tr -d '"')
    HB_STATE="result=${HB_RESULT:-?}"
    if [ -n "${HB_ERROR:-}" ] && [ "${HB_ERROR}" != "" ]; then
        post_event "service.nas_backup_failed" "error" "LumiNAS Hyper Backup 失败" "error=$HB_ERROR result=${HB_RESULT:-?}"
    elif [ "${HB_RESULT:-}" != "done" ]; then
        post_event "service.nas_backup_failed" "error" "LumiNAS Hyper Backup 结果异常" "result=${HB_RESULT:-?}"
    fi
    if [ -n "${HB_SUCCESS_TS:-}" ] && [ "${HB_SUCCESS_TS:-0}" -gt 0 ] 2>/dev/null; then
        NOW_TS=$(date +%s)
        AGE_H=$(( (NOW_TS - HB_SUCCESS_TS) / 3600 ))
        HB_SUMMARY="last success ${AGE_H}h ago"
        if [ "$AGE_H" -gt "$HB_MAX_AGE_HOURS" ]; then
            post_event "service.nas_backup_stale" "warning" "LumiNAS 备份超过预期未成功" "距上次成功 ${AGE_H} 小时（阈值 ${HB_MAX_AGE_HOURS}h）"
        fi
    fi
else
    HB_STATE="missing"
fi

# ---------------------------------------------------------------- 心跳
VOLUME_USAGE=$(df -h /volume1 2>/dev/null | awk 'NR==2 {print $5}')
HEARTBEAT_SUMMARY="raid=$(grep -c '^md[0-9]' /proc/mdstat 2>/dev/null || echo 0) ${HB_STATE} volume1=${VOLUME_USAGE:-?} ${HB_SUMMARY}"
if [ -n "$DEGRADED" ] || [ -n "$VOLUME_RO" ]; then
    post_event "heartbeat.failed" "error" "LumiNAS 心跳（异常）" "$HEARTBEAT_SUMMARY"
    exit 1
fi
post_event "heartbeat.ok" "info" "LumiNAS 心跳" "$HEARTBEAT_SUMMARY"
exit 0
