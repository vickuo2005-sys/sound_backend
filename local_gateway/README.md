# Local Gateway V1

Windows 上的本地驗證流程。Node Simulator 向 BR 的 `POST /relay` 送出單節點 JSON。BR 逐筆呼叫 Gateway 的 `POST /v1/reports`。Gateway 提交 SQLite 後回應，獨立工作程序建立批次，再由 HTTP 上傳器送到 `POST /api/test-gateway`。每個 `reports[]` 元素是獨立節點回報。

## 一鍵測試

在 `feat/local-gateway-simulator-v1` 的 worktree 根目錄執行。使用 Python 3.11 以上。

```powershell
Set-Location 'C:\Users\vicku\.codex\worktrees\local-gateway-simulator-v1\sound_backend'
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r .\local_gateway\requirements.txt
.\venv\Scripts\python.exe -m local_gateway smoke
```

Smoke test 使用三個獨立的 Windows 子程序、隨機 loopback 連接埠、臨時 SQLite 和短效 Token。它預設並固定使用 Mock Backend，即使當前環境設定了 Render。驗證完成後會關閉程序及清除臨時資料庫。可以用 `> .\artifacts\gateway-batch.json` 將標準輸出另存為 JSON，先建立 `artifacts` 目錄。

成功時會看到 `node_01: accepted`、`node_02: accepted` 和 `Mock Backend ACK verified: 2 reports, 2 nodes, 1 batch.`。JSON 會顯示 `node_01` 的偵測事件及 `node_02` 的例行回報。完整固定範例見 [two-node-batch.json](examples/two-node-batch.json)。

## 啟動可反覆使用的本機服務

從 worktree 根目錄在 PowerShell 啟動三個服務。Token 經本次工作階段的環境變數傳入子程序。設定欄位見 [.env.example](.env.example)。

```powershell
$gatewayPython = (Resolve-Path '.\venv\Scripts\python.exe').Path
$gatewayRepo = (Get-Location).Path
$env:GATEWAY_BACKEND_MODE = 'mock'
$env:GATEWAY_BACKEND_URL = 'http://127.0.0.1:8766/api/test-gateway'
$env:GATEWAY_DB_PATH = '.local-runtime\gateway-mock.db'
$env:GATEWAY_RECEIVE_TOKEN = [guid]::NewGuid().ToString('N')
$env:GATEWAY_UPLOAD_TOKEN = [guid]::NewGuid().ToString('N')
$env:GATEWAY_RELAY_TARGET = 'http://127.0.0.1:8765/v1/reports'
$env:GATEWAY_RELAY_URL = 'http://127.0.0.1:8767/relay'

$gatewayJobs = foreach ($service in 'mock','gateway','relay') {
    Start-Job -Name "local-gateway-$service" -ArgumentList $gatewayRepo,$gatewayPython,$service -ScriptBlock {
        param($repoPath, $pythonExe, $serviceName)
        Set-Location -LiteralPath $repoPath
        & $pythonExe -m local_gateway $serviceName
    }
}
```

三個 `/health` 都回傳 `{"status":"ok"}` 後，送出兩筆回報並檢查結果。`/health` 檢查程序狀態，後端 ACK 以 `/stats` 為準。

```powershell
8765,8766,8767 | ForEach-Object { Invoke-RestMethod "http://127.0.0.1:$_/health" }
& $gatewayPython -m local_gateway nodes
$gatewayHeaders = @{ 'x-gateway-token' = $env:GATEWAY_RECEIVE_TOKEN }
Invoke-RestMethod 'http://127.0.0.1:8765/stats' -Headers $gatewayHeaders | ConvertTo-Json -Depth 5
(Invoke-WebRequest 'http://127.0.0.1:8765/debug/last-batch' -Headers $gatewayHeaders -UseBasicParsing).Content
```

在全新資料庫中，上傳成功後可見 `received_reports = 2`、`distinct_nodes = 2`、`pending_reports = 0`、`delivered_batches = 1` 和 `last_upload.reason = "mock_backend_ack"`。若仍待送，稍後再查一次。統計包含此 SQLite 檔案的歷史資料。`/debug/last-batch` 回傳最近組成的批次，包括仍待送或已判定失敗的批次。兩個診斷路由都需要 Gateway Token。

查看背景程序輸出與停止服務的指令如下。重啟時使用相同的 Gateway ID、後端 URL、模式及資料庫路徑，即可繼續處理待送資料。

```powershell
$gatewayJobs | Receive-Job -Keep
$gatewayJobs | Stop-Job
$gatewayJobs | Remove-Job
```

## 選用 Render 測試 API

需要既有 staging 的 Upload Token。從 PowerShell 設定以下環境變數，再執行上面的 `Start-Job` 區塊，服務清單改為 `'gateway','relay'`。用 `nodes` 送測試資料。Gateway 僅接受設定中的 staging HTTPS 測試端點。正式站與寫入路由會在設定階段被拒絕。

```powershell
$env:GATEWAY_BACKEND_MODE = 'render-test'
$env:GATEWAY_BACKEND_URL = 'https://sound-backend-staging.onrender.com/api/test-gateway'
$env:GATEWAY_DB_PATH = '.local-runtime\gateway-render-test.db'
$env:GATEWAY_UPLOAD_TOKEN = [System.Net.NetworkCredential]::new(
    '', (Read-Host 'Staging Upload Token' -AsSecureString)
).Password
```

- `mock_backend_ack` 表示本機 Mock Backend 驗證並原樣回傳批次。
- `render_test_api_ack` 表示 Render 測試 API 確認收到資料。上傳器核對 2xx、ACK 欄位和回傳的完整批次。
- 真正的事件入庫與 Dashboard 更新屬於正式後端流程。本階段只實作前兩種 ACK。自動化測試在本機執行 staging 原有路由程式碼，線上的 staging 連線仍待帶 Token 實測。

## 傳輸契約與可靠性

- 外層為 `schema_version`、`gateway_id`、`reports`。每包最多 32 個不同節點及 64 筆回報。新契約獨立於舊 `TelemetryV1`。
- `timestamp_ms` 是節點建立回報的 UTC 毫秒時間。`event_time_ms` 記錄事件的時間。兩者會隨回報原樣轉送及重試。GPS 座標成對提供。可空欄位在批次中會正規化為 `null`。`battery` 採必填整數百分比或 null（未知電量）。
- Gateway 在未打包的第一筆進入後預設最多等 1 秒，累積 64 筆可立即打包。每批依接收順序選取，單一節點可獨立成批。超過上限的回報會完整保留在 SQLite 等下一包。
- `POST /v1/reports` 使用 `x-gateway-token`。SQLite 成功提交後，新資料回 `201 {"status":"accepted"}`，已接收的重複資料回 `200 {"status":"duplicate"}`。`401` 表示 Token 錯誤，`422` 表示資料驗證失敗，`503` 表示本地儲存暫時不可用。
- 偵測事件按 `device_id + event_id` 去重，同一鍵以先提交的內容為準。例行回報使用同一節點的完整正規化 JSON SHA-256，其中包含 `timestamp_ms`。同一毫秒可有多筆不同內容。兩筆內容完全相同的例行回報會合併，時間戳也無法用來辨識所有漏包。
- HTTP `408`、`425`、`429`、`5xx` 與網路錯誤均依指數退避重試，符合格式的 `Retry-After` 會納入計算，上限由設定決定。Gateway 逐批上傳，暫時失敗的最早批次退避時，後續批次仍可入列。後端 400、401、403、404、422 等永久錯誤及無效 ACK 會將該批和原始回報保留在 SQLite，並接續上傳後面的批次。
- 重試逐位元組重用 SQLite 內已保存的批次。若上傳中途重啟，該工作會在本次 HTTP 總逾時加兩秒的認領期限後重新送出。ACK 遺失可能造成測試端收到第二次 HTTP 請求。
- `/stats` 的 `retries` 計算第二次起的上傳嘗試，`errors` 計算已有失敗結果的嘗試。`failed_reports` 是保留待人工處理的原始回報，`pending_reports` 是待組包、待重試或上傳中的回報。`last_upload.latency_ms` 是一次 HTTP 嘗試的經過時間，`oldest_pending_age_ms` 從本機 SQLite 收件時間算起。

## 自動化測試

若使用新的虛擬環境，也安裝既有後端與測試依賴。回歸測試以本機 SQLite 執行。

```powershell
.\venv\Scripts\python.exe -m pip install -r .\requirements.txt -r .\requirements-dev.txt
Remove-Item Env:DATABASE_URL,Env:GOOGLE_APPLICATION_CREDENTIALS -ErrorAction SilentlyContinue
.\venv\Scripts\python.exe -m pytest -q tests/test_local_gateway.py tests/test_telemetry_v1.py tests/test_gateway_test_api.py
```

## 手機 BR 對接與已知限制

1. 接收並解碼 Wi-SUN 板端的單節點回報，保留原始 UTC 毫秒時鐘、GPS、有無事件及事件 ID。每次重送使用相同的事件 ID 和回報內容。
2. 以 `application/json` 逐筆 `POST /v1/reports`，帶 `x-gateway-token`。以 `201 accepted` 或 `200 duplicate` 為 Gateway 已持久化的確認。
3. 若需涵蓋手機離線或重啟，手機先持久化待送回報，等 Gateway 確認再完成。對逾時、連線失敗、`503` 退避重送。對驗證或認證失敗保留診斷。
4. BR Simulator 的預設端點限 loopback。手機對接前需安排 Gateway 的 LAN 位址、Windows 防火牆與安全傳輸，並設定手機端 Token 的儲存與更換方式。
5. V1 保留已送達及失敗的 SQLite 紀錄供去重與診斷。長期運行需規劃磁碟保留與永久失敗的人工復原流程。實體時鐘校正、來源關聯、正式入庫和 Dashboard 待後續階段。


## 實體韌體 UDP

UDP 接收預設關閉。設定 `GATEWAY_UDP_HOST` 和 `GATEWAY_UDP_PORT=7892` 後，原始 v1 韌體 JSON 會與 HTTP 回報共用 SQLite 佇列。完整原始欄位及 Windows 啟停說明見 [Firmware BR 手冊](../tools/firmware_br/README.md)。

## 雲端 WSS 傳輸（正式 Windows 套件預設）

指定 GATEWAY_BACKEND_MODE=render-ingest 和原 GATEWAY_BACKEND_URL，再設定 GATEWAY_CLOUD_TRANSPORT=wss，
可使用相同雲端 origin 的 /api/gateway/v1/ws 長連線。GATEWAY_WSS_HTTP_FALLBACK=true（預設）會於 WSS
連線失敗、暫時性錯誤或未驗證 ACK 時回退至既有 HTTPS API。指定 http 則只使用 HTTPS POST。
本機 UDP、HTTP 入口與原 SQLite queue identity 皆維持不變，因此可直接切換。詳細規格見
[Gateway WSS 與 HTTPS 傳輸契約](../docs/architecture/GATEWAY_WSS_TRANSPORT.md)。
