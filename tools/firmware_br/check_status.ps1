param([ValidateSet('Production','Mock')][string]$Mode='Production',[switch]$ShowMobileToken)
$ErrorActionPreference='Stop'
$config=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'config.json') -Raw | ConvertFrom-Json
$runtime=Join-Path $PSScriptRoot ('.runtime-'+$Mode.ToLowerInvariant())
$hostName=$config.http_host
if($hostName -in '0.0.0.0','::'){$hostName='127.0.0.1'}
if($hostName.Contains(':')){$hostName='['+$hostName+']'}
$base="http://${hostName}:$($config.http_port)"
$token=[System.Net.NetworkCredential]::new('',((Get-Content -LiteralPath (Join-Path $runtime 'receive.dpapi') -Raw).Trim() | ConvertTo-SecureString)).Password
$status=Invoke-RestMethod "$base/health" -TimeoutSec 5
$stats=Invoke-RestMethod "$base/stats" -Headers @{'x-gateway-token'=$token} -TimeoutSec 5
Write-Host "Health: $($status.status) Mode: $($stats.backend_mode)"
$stats | ConvertTo-Json -Depth 8
if($ShowMobileToken){Write-Host "Local Gateway Token for phone C: $token"}
