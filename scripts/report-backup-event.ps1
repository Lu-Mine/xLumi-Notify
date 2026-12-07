<#
.SYNOPSIS
    Report Windows -> LumiNAS Restic backup outcome to xLumi Notify (/api/v1/events).
    Holds only a scoped source token (never DingTalk robot credentials) and never sends raw logs.

.EXAMPLE
    # After Restic saves a snapshot:
    .\scripts\report-backup-event.ps1 -Status succeeded -Summary "snapshot 9a8b7c6d saved" -SnapshotId "9a8b7c6d"

.EXAMPLE
    # On backup failure:
    .\scripts\report-backup-event.ps1 -Status failed -Summary "restic backup exited 1" -BestEffort
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("succeeded", "failed")]
    [string]$Status,

    [Parameter(Mandatory = $true)]
    [string]$Summary,

    [string]$Endpoint = $env:XLUMI_NOTIFY_URL,
    [string]$Token = $env:XLUMI_NOTIFY_BACKUP_TOKEN,
    [string]$MonitorId = "windows-luminas-backup",
    [string]$Environment = "prod",
    [string]$EventId = "",
    [string]$SnapshotId = "",
    [int]$TimeoutSec = 10,
    [switch]$BestEffort
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($Endpoint)) {
    $msg = "XLUMI_NOTIFY_URL / -Endpoint is not set."
    if ($BestEffort) { Write-Warning $msg; exit 0 }
    throw $msg
}

if ([string]::IsNullOrWhiteSpace($Token)) {
    $msg = "XLUMI_NOTIFY_BACKUP_TOKEN / -Token is not set."
    if ($BestEffort) { Write-Warning $msg; exit 0 }
    throw $msg
}

$nowUtc = [DateTimeOffset]::UtcNow
if ([string]::IsNullOrWhiteSpace($EventId)) {
    $suffix = if (-not [string]::IsNullOrWhiteSpace($SnapshotId)) {
        $SnapshotId.Trim()
    } else {
        $nowUtc.ToString("yyyyMMddTHHmmssZ")
    }
    $EventId = "win-luminas-$Status-$suffix"
}

$cleanSummary = ($Summary -replace "[\r\n]+", " ").Trim()
if ($cleanSummary.Length -gt 480) {
    $cleanSummary = $cleanSummary.Substring(0, 479) + "..."
}

$meta = @{
    host = $env:COMPUTERNAME
}
if (-not [string]::IsNullOrWhiteSpace($SnapshotId)) {
    $meta["snapshot_id"] = $SnapshotId.Trim()
}

$payload = @{
    event_id    = $EventId
    event_type  = "backup.$Status"
    environment = $Environment
    monitor_id  = $MonitorId
    summary     = $cleanSummary
    occurred_at = $nowUtc.ToString("yyyy-MM-ddTHH:mm:ssZ")
    meta        = $meta
} | ConvertTo-Json -Depth 4 -Compress

$uri = $Endpoint.TrimEnd("/") + "/api/v1/events"
$headers = @{
    "Authorization" = "Bearer $Token"
    "Content-Type"  = "application/json; charset=utf-8"
}

try {
    $resp = Invoke-RestMethod -Uri $uri -Method Post -Headers $headers -Body ([System.Text.Encoding]::UTF8.GetBytes($payload)) -TimeoutSec $TimeoutSec
    Write-Output ($resp | ConvertTo-Json -Compress)
} catch {
    if ($BestEffort) {
        Write-Warning "xLumi Notify report failed (ignored due to -BestEffort): $_"
        exit 0
    }
    throw
}
