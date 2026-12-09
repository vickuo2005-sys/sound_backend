# Local Gateway V1 第二階段三機驗收

手機 A 為 `node_01`，手機 B 為 `node_02`，手機 C 執行獨立的 Android BR Simulator。Windows Gateway 將單節點回報先存入 SQLite，組成 `reports[]`，再送本機 Mock Backend。

## 建置與安裝

已驗證的工具為 Flutter 3.38.5、Dart 3.10.4、Android SDK 36 與 Android Studio 的 JDK。`gatewayTest` 只提供 debug 變體。Node 測試套件 `com.example.sound_detector_clean.gatewaytest` 可與原正式 App 同時安裝。兩個測試 APK 的 target SDK 均為 36。

```powershell
$nodeRepo = 'C:\Users\vicku\.codex\worktrees\local-gateway-android-v1\sound_detector_clean'
$gatewayRepo = 'C:\Users\vicku\.codex\worktrees\local-gateway-simulator-v1\sound_backend'
Set-Location $nodeRepo
flutter pub get
flutter build apk --debug --flavor gatewayTest --no-pub
$nodeApk = Join-Path $nodeRepo 'build\app\outputs\flutter-apk\app-gatewaytest-debug.apk'

Set-Location (Join-Path $gatewayRepo 'android_br_simulator')
flutter pub get
flutter build apk --debug --no-pub
$brApk = Join-Path $PWD.Path 'build\app\outputs\flutter-apk\app-debug.apk'

$sdk = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { Join-Path $env:LOCALAPPDATA 'Android\Sdk' }
$adb = Join-Path $sdk 'platform-tools\adb.exe'
& $adb devices
& $adb -s '手機A序號' install -r $nodeApk
& $adb -s '手機B序號' install -r $nodeApk
& $adb -s '手機C序號' install -r $brApk
```

兩個 APK 均宣告 `INTERNET`。SDK 36 預設可使用 LAN，若曾在 Android 16 啟用 Local Network Protections 相容性測試，另查其設定。日後升至 target SDK 37 以上須處理 `ACCESS_LOCAL_NETWORK` 執行時權限。明文 HTTP 設定僅存在 Node 的 `gatewayTestDebug` 與 BR 的 debug 建置。使用可信的私有 Wi-Fi，測試回報和 BR 的 Gateway Token 會在區網以明文傳送。 [Android LAN 權限](https://developer.android.com/privacy-and-security/local-network-permission) · [Android 網路安全設定](https://developer.android.com/privacy-and-security/security-config)

## 啟動 Windows Gateway

四台裝置連同一受控 Wi-Fi。先確認 Windows 的 IPv4。若介面名稱異於 `Wi-Fi`，使用第一個指令列出的名稱。

```powershell
Get-NetConnectionProfile | Select-Object InterfaceAlias, NetworkCategory
Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias 'Wi-Fi' |
    Select-Object IPAddress, PrefixLength
```

在可信的測試 Wi-Fi 使用 Windows **私人**設定檔。若防火牆阻擋，以系統管理員 PowerShell 新增僅限當前 LAN IPv4、連接埠和本機子網的規則。離開測試環境前可執行移除指令。

```powershell
$gatewayIp = '192.168.1.20'  # 換成 Windows 的 Wi-Fi IPv4
$gatewayPort = 8765
New-NetFirewallRule -DisplayName 'Local Gateway V1 Android Lab' -Direction Inbound -Action Allow -Protocol TCP -Profile Private -LocalAddress $gatewayIp -LocalPort $gatewayPort -RemoteAddress LocalSubnet
# 完成後執行
# Remove-NetFirewallRule -DisplayName 'Local Gateway V1 Android Lab'
```

在一般 PowerShell 視窗啟動服務。輸入測試專用英數 Token，稍後在手機 C 輸入相同值。Mock Upload Token 由同一工作階段產生。以下設定使用獨立的 SQLite 檔案，重啟同一組服務時保留此路徑。

```powershell
$gatewayRepo = 'C:\Users\vicku\.codex\worktrees\local-gateway-simulator-v1\sound_backend'
Set-Location $gatewayRepo
$gatewayIp = '192.168.1.20'  # 換成 Windows 的 Wi-Fi IPv4
$gatewayPort = 8765
if (-not (Test-Path '.\venv\Scripts\python.exe')) {
    python -m venv venv
}
$gatewayPython = (Resolve-Path '.\venv\Scripts\python.exe').Path
& $gatewayPython -m pip install -r .\local_gateway\requirements.txt

$env:GATEWAY_BACKEND_MODE = 'mock'
$env:GATEWAY_BACKEND_URL = 'http://127.0.0.1:8766/api/test-gateway'
$env:GATEWAY_DB_PATH = '.local-runtime\gateway-android-lab.db'
$env:GATEWAY_BATCH_INTERVAL_SECONDS = '4' # 手動驗收時讓兩支手機更容易落在同一包
$env:GATEWAY_RECEIVE_TOKEN = [System.Net.NetworkCredential]::new(
    '', (Read-Host 'Gateway 測試 Token' -AsSecureString)
).Password
$env:GATEWAY_UPLOAD_TOKEN = [guid]::NewGuid().ToString('N')

$mockJob = Start-Job -ArgumentList $gatewayRepo,$gatewayPython -ScriptBlock {
    param($repoPath, $pythonExe)
    Set-Location -LiteralPath $repoPath
    & $pythonExe -m local_gateway mock --host 127.0.0.1 --port 8766
}
$gatewayJob = Start-Job -ArgumentList $gatewayRepo,$gatewayPython,$gatewayIp,$gatewayPort -ScriptBlock {
    param($repoPath, $pythonExe, $listenIp, $listenPort)
    Set-Location -LiteralPath $repoPath
    & $pythonExe -m local_gateway gateway --host $listenIp --port $listenPort
}
$gatewayOrigin = "http://${gatewayIp}:$gatewayPort"
$headers = @{ 'x-gateway-token' = $env:GATEWAY_RECEIVE_TOKEN }

# 等兩個程序啟動後執行
Invoke-RestMethod 'http://127.0.0.1:8766/health'
Invoke-RestMethod "$gatewayOrigin/health"
Invoke-RestMethod "$gatewayOrigin/stats" -Headers $headers
```

若服務啟動失敗，用 `Receive-Job -Job $gatewayJob,$mockJob -Keep` 看日誌。用 `Get-NetTCPConnection -LocalPort 8765 -State Listen` 核對 Windows 監聽位址。在 C 的瀏覽器開啟明文 `http://<Windows IP>:8765/health`。Windows 可查但 C 無法查時，核對 Wi-Fi 設定檔、防火牆與訪客網路的用戶端隔離。

## 三機驗收

1. 在 C 開啟 **Android BR Simulator**，填入 Windows IPv4、Gateway Port（`8765`）、BR Port（`8767`）及測試 Token。按 **啟動監聽**，從 BR 畫面或 C 的 Wi-Fi 設定取得 C 的 IPv4。
2. 在 A、B 開啟 **Gateway Test Node**，到 **系統** 分別儲存 `node_01`、`node_02`，並從 **設定 BR** 輸入 C 的 IPv4 與 `8767`。確認可從 A、B 瀏覽器開啟 `http://<手機 C IP>:8767/health`。依 App 提示授予必要的麥克風與 GPS 權限。
3. 在 4 秒內讓 A、B 各按一次 **送出例行回報**。BR 應列出兩個節點及兩筆 Gateway ACK。全新 SQLite 在 Mock ACK 後預期 `received_reports=2`、`distinct_nodes=2`、`pending_reports=0`、`delivered_batches=1`，最近結果為 `mock_backend_ack`。重複驗收時看計數增量。
4. 在 A 的 **監控** 開始監聽，用既有測試音源觸發 AI，並在 B 送一筆例行回報。在批次核對 `node_01` 的事件 ID、`detected=true`、聲音事件時間，以及 `node_02` 的 `detected=false`。前景監聽期間，Node 每 30 秒也會送一筆例行回報。
5. 使用 `Stop-Job -Job $gatewayJob` 停 Gateway，讓 C 保持前景，再從 A、B 送出回報。C 應增加失敗筆數，A、B 的待送筆數應保留。也可關閉再開其中一支 Node，確認佇列仍存在。保留同一 SQLite 路徑並重新執行 Gateway 的 `Start-Job` 區塊，待退避到期後查看 ACK 與原始時間、事件 ID。
6. 將 C 送回背景，BR 會停止監聽。回前景後按 **啟動監聽**。Node 在背景暫停發起新傳輸，回到前景後續送。正式驗收時三支手機保持前景、避免鎖屏。

```powershell
Invoke-RestMethod "$gatewayOrigin/stats" -Headers $headers | ConvertTo-Json -Depth 6
Invoke-RestMethod "$gatewayOrigin/debug/last-batch" -Headers $headers | ConvertTo-Json -Depth 6
$node = 'node_01'
$nodeTimestamp = Read-Host '回報的 timestamp_ms'
Invoke-RestMethod "$gatewayOrigin/debug/report-timing?device_id=$node&timestamp_ms=$nodeTimestamp" -Headers $headers |
    ConvertTo-Json -Depth 6
```

使用 `& $adb -s '手機A序號' logcat -s flutter | Select-String 'GATEWAY_NODE'` 查 Node 建立時間及事件 ID，使用 `& $adb -s '手機C序號' logcat -s flutter | Select-String 'GATEWAY_BR'` 查 BR 收件、開始轉送及轉送結果。Gateway 提供 SQLite 收件時間、最近批次上傳結果時間和 HTTP 耗時。可對照 `device_id`、`timestamp_ms` 與 `event_id`。跨裝置差值包含時鐘偏移，原時間欄位保持原值。

```powershell
Stop-Job -Job $gatewayJob,$mockJob
Remove-Job -Job $gatewayJob,$mockJob
```

## 自動化測試與限制

```powershell
Set-Location $nodeRepo
flutter test --no-pub

Set-Location (Join-Path $gatewayRepo 'android_br_simulator')
flutter test --no-pub

Set-Location $gatewayRepo
& $gatewayPython -m local_gateway.android_smoke
& $gatewayPython -m pytest -q tests/test_local_gateway.py tests/test_telemetry_v1.py tests/test_gateway_test_api.py
```

若 Python 環境缺少既有後端測試依賴，先執行 `& $gatewayPython -m pip install -r .\requirements.txt -r .\requirements-dev.txt`。`android_smoke` 啟動臨時 Python Gateway 與 Mock Backend，再以兩個 Dart 模擬 Node 走 BR 的完整 HTTP 路徑。實體 Wi-Fi、麥克風偵測與前景切換由上述三機步驟驗收。

BR 等 Windows 回 `201 accepted` 或 `200 duplicate` 才向 Node 確認。暫時錯誤由 Node 使用 1 秒起、最高 60 秒的退避重送。永久拒收保留原文，手機 SQLite 目前沒有長期保留期限。清除測試 App 資料也會清除其佇列。Gateway 契約要求有效電池百分比，若 Android 無法提供，會顯示回報建立失敗。GPS 未取得時可送空值。

## 回到正式模式與更換實體 BR

在 A、B 停止監聽並關閉 **Gateway Test Node**，開啟原本的 **Sound Detector Node**。正式建置沿用 `production` flavor、原簽章流程與環境設定。Gateway 測試佇列留在測試套件的資料目錄，再次開啟可接續。

未來用實體 Wi-SUN BR 取代 C 時，板端回報仍應解碼成單筆 `NodeReport`，保留事件 ID 與節點原始時間，帶 `x-gateway-token` 呼叫 `POST /v1/reports`。若實體 BR 要先持久化，應為「BR 持久化」和「Gateway 持久化」定義不同的 ACK，並各自指定重送責任。
