param([ValidateSet('Production','Mock')][string]$Mode='Production')
$ErrorActionPreference='Stop'
$raw = & (Join-Path $PSScriptRoot 'check_status.ps1') -Mode $Mode
$stats = ($raw | Out-String) | ConvertFrom-Json
$lastAck = if ($stats.last_upload) {$stats.last_upload.reason} else {'not yet uploaded'}
Write-Host ''
Write-Host '===== BR status ====='
Write-Host ('UDP received : {0}' -f $stats.firmware_udp.datagrams)
Write-Host ('Nodes        : {0}' -f $stats.distinct_nodes)
Write-Host ('Cloud ACK    : {0}' -f $lastAck)
$preferred = if ($stats.preferred_transport -eq 'wss') {'WSS'} elseif ($stats.backend_mode -eq 'render-ingest') {'HTTPS'} else {'HTTP'}
$actual = if ($stats.last_upload.transport) {$stats.last_upload.transport.ToUpperInvariant()} else {'--'}
Write-Host ('Preferred    : {0}' -f $preferred)
Write-Host ('Last link    : {0}' -f $actual)
if ($stats.wss) {
    Write-Host ('WSS connected: {0}' -f $stats.wss.connected)
    Write-Host ('HTTPS fallback: {0}' -f $stats.wss.https_fallback_attempts)
}
Write-Host ('Pending      : {0}' -f $stats.pending_reports)
Write-Host ('Delivered    : {0}' -f $stats.delivered_batches)
Write-Host ('Errors       : {0}' -f $stats.errors)
Write-Host ('Failed       : {0}' -f $stats.failed_reports)
Write-Host ('Invalid UDP  : {0}' -f $stats.firmware_udp.invalid_datagrams)
$recent = @($stats.firmware_udp.recent | Where-Object {$_})
if ($recent.Count -gt 0) {
    Write-Host ''
    Write-Host 'Recent UDP node IDs:'
    $recent | Select-Object -First 5 device_id,sequence | Format-Table -AutoSize | Out-Host
}
if ($stats.last_upload -and $stats.last_upload.reason -ne 'render_persisted_ack' -and $stats.last_upload.reason -ne 'mock_backend_ack') {
    Write-Host ('Last HTTP    : {0}' -f $stats.last_upload.http_status)
}
Write-Host ''
Write-Host 'Dashboard: https://sound-backend.onrender.com/dashboard'
