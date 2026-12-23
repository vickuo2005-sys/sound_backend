
# Multi-Gateway Cloud Fusion V1

## 資料流

~~~mermaid
flowchart LR
    N1["Node 01"] --> BRA["BR A"]
    N2["Node 02"] --> BRA
    N3["Node 03"] --> BRB["BR B"]
    N4["Node 04"] --> BRB
    BRA -->|"單筆 JSON"| A["Gateway A · SQLite"]
    BRB -->|"單筆 JSON"| B["Gateway B · SQLite"]
    A -->|"WSS 批次 / HTTPS 回退"| API["FastAPI"]
    B -->|"WSS 批次 / HTTPS 回退"| API
    API -->|"先提交，再 ACK"| PG["PostgreSQL · 批次、來源、待處理紀錄"]
    PG --> F["既有 Event Fusion"]
    F --> L["既有 Localization"]
    L --> T["既有 Tracking"]
    T -->|"同交易提交結果與完成標記"| PG
    PG --> D["既有 Dashboard REST"]
    T -->|"提交後推播"| W["既有 WebSocket"]
    W --> D
~~~

每個 Gateway 可接多台 BR，使用獨立 ID、上傳 Token 和本機 SQLite。BR 只轉送單筆原始資料，Windows Gateway 只驗證、排隊、打包及重送。央端以 Node ID 和事件時間套用現有融合窗口，同一批的資料會個別進入處理流程。Android BR Simulator 透過 Wi-Fi 模擬 relay，部署實體 Wi-SUN BR 時沿用單筆 JSON、x-gateway-token 及 Gateway 的 accepted／duplicate 回應。

## 正式接收契約

| 介面 | 行為 |
|---|---|
| WSS /api/gateway/v1/ws | 長連線，與 HTTPS 共用入庫；正式套件預設。見 [WSS 與 HTTPS 傳輸契約](GATEWAY_WSS_TRANSPORT.md)。 |
| POST /api/gateway/v1/batches | x-upload-token 綁定 Gateway ID，驗證既有 gateway.telemetry.batch.v1。限制 128 KiB、64 筆且最多 32 個不同節點。 |
| GET /api/gateway/v1/status | Dashboard 系統狀態讀取 Gateway ID、最近有效接收時間及經過的節點 ID／原始回報時間。 |
| GET /api/gateway/v1/diagnostics/{gateway_id} | 使用該 Gateway 的 x-upload-token 讀取批次筆數、待處理／已處理及重試次數。 |

新增介面在功能關閉時回 404。POST 驗證失敗會回 401（無效憑證）、403（憑證綁定其他 Gateway）、413（超過位元組上限）或 422（資料欄位、筆數或節點數不符）。暫時無法連到 PostgreSQL 時回 503，由 Gateway 退避重送。既有 staging write freeze 也會阻擋此入庫路徑，隔離測試環境啟用前須確認該環境允許寫入。正式服務的 freeze 設定由原部署維運流程管理。

~~~json
{
  "schema_version": "gateway.telemetry.batch.v1",
  "gateway_id": "gateway-A",
  "reports": [
    {
      "device_id": "node_01",
      "timestamp_ms": 1794650400000,
      "gps_time_ms": 1794650400000,
      "latitude": 25.0478,
      "longitude": 121.517,
      "detected": true,
      "event_id": "event_001",
      "event_time_ms": 1794650399500,
      "label": "drone",
      "confidence": 0.93,
      "battery": 85
    },
    {
      "device_id": "node_02",
      "timestamp_ms": 1794650400000,
      "gps_time_ms": null,
      "latitude": null,
      "longitude": null,
      "detected": false,
      "event_id": null,
      "event_time_ms": null,
      "label": null,
      "confidence": null,
      "battery": 71
    }
  ]
}
~~~

首次接收某個 Gateway 的批次內容回 201。相同 Gateway 重送同一份契約正規化內容回 200，duplicate 為 true，accepted_reports 為 0。不同 Gateway 轉送相同 Node 事件時，可收到 201 且 accepted_reports 為 0，來源關聯仍會保存。收到以下 ACK 時，Gateway 才把本機 outbox 標為已送達。digest 是正規化批次 JSON 的 SHA-256，下例使用占位字串。

~~~json
{
  "status": "ok",
  "message": "gateway batch persisted",
  "gateway_id": "gateway-A",
  "digest": "<64 lowercase hex digits>",
  "report_count": 2,
  "accepted_reports": 2,
  "duplicate": false,
  "received_at_ms": 1794650400540,
  "storage_ms": 6.42
}
~~~

render_persisted_ack 表示原始回報在 PostgreSQL 已提交。Fusion、Localization、Tracking 由背景工作接續，已完成可從 diagnostics 或既有 Dashboard 查詢。mock_backend_ack 和 render_test_api_ack 分別表示收到 Mock 與既有測試 API 的回應。Gateway Test Preview 仍使用獨立的暫存測試資料。

## 持久化和定位

- Batch 以 Gateway ID 加批次 digest 去重，事件以 device_id 加 event_id 去重，例行資料使用正規化回報雜湊。節點時間戳可相同，無法據此推斷所有遺漏。原始 Node、GPS、事件時鐘各自保留。
- PostgreSQL 儲存批次和回報 JSON、Gateway 來源及節點最新時間。背景工作以待處理紀錄取件，既有事件、融合、定位、軌跡及完成旗標在同一交易內提交。處理失敗回滾副作用並退避重試，重啟可從 PostgreSQL 繼續。WebSocket 訊息在提交後發送，斷線或程序重啟後由 Dashboard 原有 REST 快照補回。WebSocket 傳遞本身不做持久化。
- 例行回報只更新節點狀態。舊事件補送仍可建立歷史融合及定位，超出即時追蹤窗口時跳過即時追蹤與告警。標準合併窗口、異常速度閾值和軌跡生命週期沿用原本程式。跨 Gateway 來源在既有 Dashboard 的「系統狀態」和「位置與軌跡」可見。
- 單節點保留診斷，雙節點形成 LineString，三個以上非共線有效節點形成 Convex Hull。V1 僅送 GPS 與節點事件時間，缺少時間同步和聲音擷取證據時使用既有區域估測。Polygon 中心應解讀為感測區域中心。
- 雲端部署沿用一個 Uvicorn worker。資料庫待處理記錄可恢復，既有 WebSocket 廣播與追蹤記憶體狀態仍以單 worker 使用。此版本尚無雲端資料保留期自動清除，也沒有多實例推播驗證。
- SQLite 遇上 4xx 永久失敗或不符契約的成功回應，保留批次在 failed。設定修正後先保留原 SQLite，按事故處理流程確認批次內容與接收狀態再重送。使用不同資料庫以切換 mock、render-test、render-ingest，避免將既有測試待送資料帶進正式入口。

## 本地兩台 Gateway 與兩台 BR

使用獨立的 PostgreSQL 17，測試需有建立暫用資料庫權限。測試只允許連到 loopback 上具明確埠的 PostgreSQL，並只建立及清除本次生成的 gateway_e2e_ 資料庫。以下從後端 checkout 根目錄執行，埠號和使用者依本機 PostgreSQL 測試服務調整。

~~~powershell
python -m pip install -r requirements.txt -r requirements-dev.txt -r local_gateway/requirements.txt
$env:MULTI_GATEWAY_TEST_PG_DSN = 'postgresql://gateway_lab@127.0.0.1:55432/postgres?sslmode=disable'
$env:MULTI_GATEWAY_BENCHMARK_OUTPUT = Join-Path $env:TEMP 'multi-gateway-benchmark.json'
python -m pytest -q -s tests/test_multi_gateway_e2e.py
~~~

測試自動開啟兩台 BR、兩台 Gateway 和 FastAPI，執行四個模擬 Node 以及 PostgreSQL、WebSocket、Dashboard 驗證。它會在用畢關閉這些程序。完整自動化測試另執行 python -m pytest -q tests/。

## Windows Gateway LAN 啟動

在兩個 PowerShell 視窗各執行一次，從後端 checkout 根目錄啟動。先確認實際 Windows Wi-Fi IPv4、每個 Gateway ID 對應的上傳憑證，以及 BR 各自使用的本地憑證。以下 Gateway A/B 使用同一台 Windows 的不同埠作示範。正式上線前先用確認已隔離的 staging 環境驗證。

~~~powershell
$lane = 'A'  # 第二個視窗改成 B
$port = if ($lane -eq 'A') { 8765 } else { 8775 }
$lanIP = '192.168.1.20'  # 換成這台 Windows 的 Wi-Fi IPv4
$env:GATEWAY_ID = "gateway-$lane"
$env:GATEWAY_DB_PATH = ".local-runtime/gateway-$lane-cloud.db"
$env:GATEWAY_BACKEND_MODE = 'render-ingest'
$env:GATEWAY_BACKEND_URL = 'https://sound-backend-staging.onrender.com/api/gateway/v1/batches'
$env:GATEWAY_RECEIVE_TOKEN = Read-Host 'BR 使用的本地 Gateway Token' -MaskInput
$env:GATEWAY_UPLOAD_TOKEN = Read-Host '雲端對應 Gateway ID 的 upload token' -MaskInput
python -m local_gateway gateway --host $lanIP --port $port
~~~

以 PowerShell 7 執行。BR A 指向 $lanIP 的 8765 埠，BR B 指向 8775 埠，分別使用對應的本地 Token。同網路裝置的 http://<Windows-IPv4>:8765/health 與 8775 的 /health 應回應 200。需要防火牆規則時，限 Windows Private 網路、Wi-Fi IP、對應 TCP 埠，RemoteAddress 選 LocalSubnet。原有 LAN 操作另見 [Android 第二階段](../../local_gateway/ANDROID_PHASE2.md)。

若日後正式切換，明確設定 GATEWAY_BACKEND_URL 為 https://sound-backend.onrender.com/api/gateway/v1/batches，並採用專用的正式 Gateway ID、SQLite 路徑及憑證。

## Android Node 和 BR

在 Node 專案執行 flutter pub get 和 flutter build apk --debug --flavor gatewayTest。Android BR 在後端的 android_br_simulator 執行 flutter pub get 和 flutter build apk --debug。Node 01/02 指向 BR A 的 Wi-Fi IPv4 和 relay 埠，Node 03/04 指向 BR B。BR 設置 Windows Gateway IP、埠與本地 Token，再啟動 relay。四支 Node 與兩台 BR 保持前景，在受控的同一區網驗證。Node 的 Gateway Test 模式收到端到端的 Gateway accepted／duplicate 時才出隊，逾時持久保留並重送；切回正常模式，使用原本正式 App 或原本直連模式。測試 flavor 的明文 HTTP 維持開發隔離。

Wi-SUN 實體 BR 需實作節點 JSON 轉送、保留原始時間與識別碼、LAN 或其他到 Gateway 的受控傳輸、端到端 ACK 與重送。六台手機前景、Wi-Fi 延遲與實體 Wi-SUN 時鐘和 RF 路徑需要現場驗收。

## Render 未來部署與回復

1. 確認 Render 服務與 Supabase／PostgreSQL 專案隔離。正式 Render 追蹤 staging，合併本機分支前先確認真正的隔離測試目的地。保留既有應用 Schema 和帳密設定，完成資料庫備份。
2. 唯一新增 Migration 為 migrations/v7_0_multi_gateway_ingestion.sql。它是可重複執行的增量交易。以獨立資料庫遷移角色注入 GATEWAY_MIGRATION_DATABASE_URL，然後執行下列方式。目標名稱與 host 由指定連線做交叉檢查，部署帳號仍要人工辨識正確的 Supabase 專案。
3. 以原 start command 和 1 個 Uvicorn worker 部署到已批准的服務，使用既有 /health 檢查。啟動指令為 uvicorn main:app --host 0.0.0.0 --port $PORT。先確認關閉狀態的 smoke，再配置每台 Gateway 各一組不同的 Token 和開啟功能。用 read-only smoke 驗證物件準備完成。確認隔離後，才使用兩台測試 Gateway 送資料並檢查正式接收路徑的結果。
4. 如要回復且服務仍可寫入，先停止 Gateway 上傳程序並保留本機 SQLite，讓 PostgreSQL 已 ACK 的資料處理至 pending=0。若必須立即回復，關閉功能並保留待處理記錄，下次可接續。若需回到舊程式，使用已驗證的先前 Render 部署，核對該部署的功能開關和自動部署狀態，再以 read-only smoke 驗證既有 Dashboard。已寫入或 ACK 的資料表保留供恢復及稽核。 [Render 部署](https://render.com/docs/deploys) · [Render 健康檢查](https://render.com/docs/health-checks) · [Render 回復](https://render.com/docs/rollbacks)

| 設定 | 值 |
|---|---|
| DATABASE_URL | 已確認的 PostgreSQL 應用程式連線及寫入權限 |
| POSTGRES_SCHEMA_AUTO_INIT | 既有 Render 依原部署設定，建議沿用 false 並先套 Migration |
| GATEWAY_CLOUD_ENABLED | 預設 false，隔離驗收時才設 true |
| GATEWAY_CLOUD_TOKENS_JSON | JSON 物件，key 為 Gateway ID、value 為 16 字元以上且互異的 Token，建議 32 bytes 隨機強度 |
| DASHBOARD_V2_ENABLED | true，提供含 Gateway 來源的原有 Dashboard |
| LOCALIZATION_ENABLED、TRACKING_ENABLED | true |
| TRACK_MIN_REGION_NODES | 2，用於雙節點開始區域追蹤 |
| OBSERVATION_LIVE_TRACKING_MAX_AGE_MS | 沿用環境設定，本機預設 120000 毫秒 |

~~~powershell
# 先透過秘密管理流程注入 $env:GATEWAY_MIGRATION_DATABASE_URL
python tools/multi_gateway_release.py migrate --expect-host $databaseHost --expect-database $databaseName
python tools/multi_gateway_release.py smoke $isolatedRenderOrigin
python tools/multi_gateway_release.py smoke $isolatedRenderOrigin --expect-enabled
~~~

診斷資料需要個別 Gateway Token。部署完成後用真實授權節點回報核對雲端一致性。使用正式環境時採唯讀 smoke，不送合成事件。操作憑證只經程序環境或 Render Secrets 設定。
