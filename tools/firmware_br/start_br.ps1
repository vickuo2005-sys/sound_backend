param(
    [ValidateSet('Production','Mock')][string]$Mode = 'Production',
    [string]$PythonExe,
    [switch]$Offline,
    [switch]$NoInstall
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (!(Test-Path -LiteralPath 'config.json')) {
    Copy-Item -LiteralPath 'config.example.json' -Destination 'config.json'
}
$config = Get-Content -LiteralPath 'config.json' -Raw | ConvertFrom-Json
$runtime = Join-Path $PSScriptRoot ('.runtime-' + $Mode.ToLowerInvariant())
New-Item -ItemType Directory -Force -Path $runtime | Out-Null
$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (!$PythonExe) {
    if (!(Test-Path -LiteralPath $venvPython)) {
        if ($NoInstall) { throw 'Missing .venv. Run without -NoInstall first.' }
        & py -3 -m venv (Join-Path $PSScriptRoot '.venv')
        if ($LASTEXITCODE) { throw 'Python venv creation failed. Install Python 3.11+ with py launcher.' }
        & $venvPython -m pip install -r requirements.txt
        if ($LASTEXITCODE) { throw 'Dependency installation failed.' }
    }
    $PythonExe = $venvPython
}
if ($Mode -eq 'Production') {
    $backend = 'https://sound-backend.onrender.com'
    if (!$Offline) {
        try { $cloud = Invoke-RestMethod "$backend/api/gateway/v1/status" -TimeoutSec 60 }
        catch { throw 'Production Gateway status unavailable. Check deployment before sending data. -Offline is for previously verified production outages only.' }
        if ($null -eq $cloud.gateways) { throw 'Production Gateway status response is unexpected.' }
        New-Item -ItemType File -Force -Path (Join-Path $runtime 'production-verified') | Out-Null
    } elseif (!(Test-Path -LiteralPath (Join-Path $runtime 'production-verified'))) {
        throw 'Offline mode requires a previously verified production endpoint on this PC.'
    }
    $env:GATEWAY_BACKEND_MODE = 'render-ingest'
    $env:GATEWAY_BACKEND_URL = "$backend/api/gateway/v1/batches"
} else {
    $env:GATEWAY_BACKEND_MODE = 'mock'
    $env:GATEWAY_BACKEND_URL = 'http://127.0.0.1:8766/api/test-gateway'
}
function Read-LocalSecret($name, $prompt, $random) {
    $path = Join-Path $runtime $name
    if (Test-Path -LiteralPath $path) { return ((Get-Content -LiteralPath $path -Raw).Trim() | ConvertTo-SecureString) }
    $secure = if ($random) {
        ConvertTo-SecureString ([guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')) -AsPlainText -Force
    } else { Read-Host $prompt -AsSecureString }
    if ($secure.Length -eq 0) { throw "Empty token: $name" }
    $secure | ConvertFrom-SecureString | Set-Content -LiteralPath $path -Encoding ascii
    return $secure
}
$receive = Read-LocalSecret 'receive.dpapi' 'Local Gateway token' $true
$upload = Read-LocalSecret 'upload.dpapi' 'Enter dedicated Gateway Cloud upload token' ($Mode -eq 'Mock')
$env:GATEWAY_RECEIVE_TOKEN = [System.Net.NetworkCredential]::new('', $receive).Password
$env:GATEWAY_UPLOAD_TOKEN = [System.Net.NetworkCredential]::new('', $upload).Password
$env:GATEWAY_ID = [string]$config.gateway_id
$env:GATEWAY_DB_PATH = Join-Path $runtime 'gateway.sqlite3'
$env:GATEWAY_UDP_HOST = [string]$config.udp_host
$env:GATEWAY_UDP_PORT = [string]$config.udp_port
$env:GATEWAY_BATCH_INTERVAL_SECONDS = [string]$config.batch_interval_seconds
$env:GATEWAY_HTTP_TIMEOUT_SECONDS = [string]$config.http_timeout_seconds
$env:GATEWAY_RETRY_BASE_SECONDS = [string]$config.retry_base_seconds
$env:GATEWAY_RETRY_MAX_SECONDS = [string]$config.retry_max_seconds
$env:GATEWAY_EVENT_COALESCE_MS = if ($Mode -eq 'Mock') { 'off' } else { [string]$config.event_coalesce_ms }
Write-Host "Mode=$Mode Gateway=$($config.gateway_id) UDP=$($config.udp_host):$($config.udp_port) HTTP=$($config.http_host):$($config.http_port)"
Write-Host "Database: $env:GATEWAY_DB_PATH"
try {
    & $PythonExe run_br.py --runtime $runtime --host $config.http_host --port $config.http_port --mode $Mode.ToLowerInvariant()
    if ($LASTEXITCODE) { throw "Gateway exited with code $LASTEXITCODE" }
} finally {
    Remove-Item Env:GATEWAY_RECEIVE_TOKEN,Env:GATEWAY_UPLOAD_TOKEN -ErrorAction SilentlyContinue
}
