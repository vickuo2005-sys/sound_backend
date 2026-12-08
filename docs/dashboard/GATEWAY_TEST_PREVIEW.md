# 現有 Dashboard 的 Gateway 測試回報

啟用時，既有 `/dashboard` 的導覽會出現 **Gateway 回報**。可直接開啟 `/dashboard/gateway-test`。頁面顯示各節點最新送件時間與電池，以及最近偵測事件的時間、標籤、信心值和事件 ID。

測試頁的資料來源是 Windows Local Gateway 已由後端 ACK 的 SQLite 批次。匯出程序唯讀掃描 outbox，送出前清空 GPS 欄位。既有 Dashboard 的即時地圖、警報、事件表與融合仍用原路徑。記憶體資料只保留最近 32 批，重新部署或重啟會清空。要重新顯示歷史，可再次啟動匯出程序。測試視窗設計供單一 Web 程序使用。

## 本機預覽

使用隔離的本機環境啟動後端，設定兩組不同的臨時 Token。讀取 Token 用於網頁，寫入 Token 只提供給匯出程序。

```powershell
Remove-Item Env:DATABASE_URL,Env:GOOGLE_APPLICATION_CREDENTIALS -ErrorAction SilentlyContinue
$env:APP_ENV = 'development'
$env:DASHBOARD_V2_ENABLED = 'true'
$env:GATEWAY_DASHBOARD_ENABLED = 'true'
$env:GATEWAY_DASHBOARD_READ_TOKEN = [System.Net.NetworkCredential]::new(
    '', (Read-Host '輸入檢視 Token，至少 16 個英數字元' -AsSecureString)
).Password
$env:GATEWAY_DASHBOARD_WRITE_TOKEN = [System.Net.NetworkCredential]::new(
    '', (Read-Host '輸入另一組寫入 Token，至少 16 個英數字元' -AsSecureString)
).Password
python -m uvicorn main:app --host 127.0.0.1 --port 8770
```

在另一個 PowerShell 工作階段設定**相同的寫入 Token**，以實際 Gateway 的 SQLite 路徑啟動匯出程序。Token 經環境變數傳入，避免出現在指令參數中。

```powershell
$env:GATEWAY_DASHBOARD_WRITE_TOKEN = [System.Net.NetworkCredential]::new(
    '', (Read-Host 'Dashboard 寫入 Token' -AsSecureString)
).Password
python -m local_gateway.dashboard_feed --db 'C:\Users\vicku\.codex\worktrees\local-gateway-simulator-v1\sound_backend\.local-runtime\gateway-android-lab.db' --follow
```

在同一台電腦打開 [Gateway 測試回報](http://127.0.0.1:8770/dashboard/gateway-test) 並輸入檢視 Token。頁面每 5 秒刷新。可省略 `--follow` 做一次歷史匯入。

## Render 上線前

此分頁預設停用。先核對現有 Render 服務、工作區、正式來源分支、執行程序數及管理者批准，並審閱預覽。既有 `UPLOAD_TOKEN` 與 Dashboard 管理 Token 維持原用途。啟用需另外設定 `GATEWAY_DASHBOARD_ENABLED`、`GATEWAY_DASHBOARD_READ_TOKEN` 及 `GATEWAY_DASHBOARD_WRITE_TOKEN`。Windows 匯出程序的雲端目標是 `https://sound-backend.onrender.com/api/gateway-dashboard/reports`。正式上線與雲端匯入屬獨立步驟。

## 監控總覽的公開摘要

正式總覽以 `GATEWAY_DASHBOARD_OVERVIEW_ENABLED=true` 顯示 Gateway 區塊。公開端點 `/api/gateway-dashboard/overview` 只回傳節點 ID、最近回報時間與新鮮度，以及最新五筆偵測的節點 ID、事件時間、標籤與信心值。總覽每五秒讀取一次，節點超過 90 秒未有新回報時會顯示「等待新回報」。完整 Gateway 分頁繼續使用檢視 Token。
