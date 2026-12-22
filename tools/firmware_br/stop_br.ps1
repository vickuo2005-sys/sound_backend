param([ValidateSet('Production','Mock')][string]$Mode='Production')
$ErrorActionPreference='Stop'
$runtime=Join-Path $PSScriptRoot ('.runtime-'+$Mode.ToLowerInvariant())
if(!(Test-Path -LiteralPath (Join-Path $runtime 'running.pid'))){Write-Host 'Gateway already stopped.';return}
New-Item -ItemType File -Force -Path (Join-Path $runtime 'stop.request') | Out-Null
Write-Host 'Graceful shutdown requested; waiting for SQLite tasks and HTTP worker.'
for($i=0;$i -lt 45;$i++){
    if(!(Test-Path -LiteralPath (Join-Path $runtime 'running.pid'))){Write-Host 'Stopped.';return}
    Start-Sleep -Seconds 1
}
throw 'Shutdown has not completed. Check the start_br console; pending data remain in SQLite.'
