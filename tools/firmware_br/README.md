# Firmware BR / Windows Gateway 串接手冊

## 使用方式

本工具將 Wi-SUN BR 送往 Windows 的單節點 UDP JSON 接收後，轉為既有 Gateway 契約，寫入本機 SQLite、批次組包，以上傳專用 Token 經 WSS 長連線傳送到正式雲端，連線或 ACK 無法確認時可自動回退 HTTPS。手機 C 的 HTTP 轉送亦使用同一收件及組包程序。

正式 WSS 端點為 wss://sound-backend.onrender.com/api/gateway/v1/ws ；既有 HTTPS 端點為 https://sound-backend.onrender.com/api/gateway/v1/batches ，Dashboard 為 https://sound-backend.onrender.com/dashboard 。

### 1. 安裝、設定及啟動

1. 將 ZIP 完整解壓到硬體組 Windows 電腦的可寫目錄，例如 D:\Firmware_BR_Release。需 Python 3.11 以上（含 py launcher）、PowerShell、可連網安裝依賴。首次啟動會在解壓目錄建立獨立 .venv 並安裝 requirements.txt。
2. 複製 config.example.json 為 config.json，依 Wi-SUN BR 實際 Windows 介面設定 udp_host、udp_port。預設 0.0.0.0:7892 監聽所有 IPv4 介面，亦可填指定本機 IPv4。http_host 預設 127.0.0.1，僅供本機操作。手機 DEMO 時改為 Windows Wi-Fi IPv4 或 0.0.0.0，http_port 保持 8765。
3. 預設透過 `cloud_transport: "wss"` 與 `wss_http_fallback: true` 上傳。若以前的 `config.json` 缺少這兩個欄位，新版啟動時也會使用 WSS 與 HTTPS 回退。若現場網路只允許 HTTPS POST，可將 `cloud_transport` 改成 `"http"`，重啟後生效。兩種模式共用原 SQLite 及 Gateway ID。
4. 在此資料夾開啟 PowerShell，執行下列指令，或直接雙擊 `1_Start_BR.cmd`。若因執行原則禁止本機腳本，可使用該行的 process-scope 執行方式。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start_br.ps1
```

正式 Gateway 已開啟時，程式會提示輸入由系統管理者單獨提供、與 gateway_id 對應的專用 Gateway Cloud Token。Token 由提問時遮蔽輸入，使用 Windows DPAPI 保存於 .runtime-production\upload.dpapi（僅同帳戶及電腦可解密）。本機 HTTP Token 會自動產生，與雲端 Token 各自獨立。運行視窗保持開啟。

4. 在另一個 PowerShell 查詢：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\check_status.ps1
```

5. 停止和重啟：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\stop_br.ps1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start_br.ps1
```

停止時等待 SQLite 工作結束，未完成的批次於重啟後依相同 queue 設定重送。請保留 .runtime-production\gateway.sqlite3 及其 WAL 檔案，並沿用相同 gateway_id。正式服務確認可使用後才會建立 production-verified 標記，後續已知網路中斷時可加 -Offline 啟動並累積待送，恢復後自動重送。若 401/403 或無效 ACK，批次將保存為 failed，需先由管理者檢查原因及安排重送。更換雲端 Token 時先停止 Gateway，再將舊 upload.dpapi 移至安全備份位置，下一次啟動會重新提示。

### 2. 無正式寫入的本機測試

使用獨立 SQLite 和 loopback Mock Backend，不需正式 Token。先停止正式模式，避免 Port 衝突。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start_br.ps1 -Mode Mock
# 在另一個視窗
py -3 .\test_udp.py --host 127.0.0.1 --port 7892 --repeat 2
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\check_status.ps1 -Mode Mock
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\stop_br.ps1 -Mode Mock
```

測試程式以 UTF-8 送一筆明確標示的模擬 background，重送相同內容兩次。也可用 --file <封包.json> 重播實際擷取檔。正式模式會將收到的資料上傳並永久寫入，測試程式僅在測試目的地允許時使用。Mock 驗證成功可開始 Wi-SUN 實機 UDP 測試，Mock 佇列與正式佇列存放在不同目錄。

### 3. 收件與成功判斷

實體節點發送原始 v1 UDP JSON，一個 datagram 一個 JSON object，Windows BR 目的位址為該 Windows 介面 IP 及設定 Port（週報 7892）。可在 BR 類比發包或 Wi-SUN 接收程序設定目的位址。UDP 無傳輸層 ACK；Windows 接收後的 SQLite 和雲端 ACK 才可確定已提交。

- firmware_udp.datagrams 為已完成持久化的 UDP 含重送總數，distinct_nodes 為 UDP 來源節點數。recent 顯示近期節點、sequence、來源 IP 與時間來源。
- received_reports、distinct_nodes 為 HTTP 與 UDP 共用 SQLite 的唯一回報計數，duplicate_reports 為去重數。
- pending_reports 為未完成組包或上傳，delivered_batches 為雲端 ACK 批次。正式成功要見 last_upload.reason 為 render_persisted_ack，last_upload.transport 顯示實際 wss／https，pending_reports 逐步回到 0。Mock 成功則為 mock_backend_ack。
- preferred_transport 為偏好的通道；wss.connected 顯示長連線狀態，wss.connections ／ connection_failures ／ https_fallback_attempts 表示重連及回退重送。即使連線斷開，資料仍會保留並依退避重送。
- retries、errors、failed_reports、last_upload.http_status、last_upload.reason 與 firmware_udp.invalid_datagrams、dropped_datagrams、storage_errors 為除錯欄位。UDP 錯誤累計於程序本次執行，已接受的 raw receipts 及上傳統計跨重啟保存。
- 最新日誌為 .runtime-production\gateway.log。Mock 資料在 .runtime-mock。
- Dashboard 查看對應節點、事件與融合區域。首次冷啟動或雲端處理佇列可能需要等待。background 僅更新節點狀態，偵測事件須使用系統支援的警報 label 及近期有效事件時間。

### 4. 原始欄位約定

| 欄位 | 處理方式 |
| --- | --- |
| version | 僅接受整數 1 |
| device_id | 保留完整原值，各實體板使用唯一 ID |
| sequence | 保留於 SQLite firmware_receipts，診斷重送／漏包；不加入外層 v1 契約。必須非負整數 |
| event_id | detected=true 事件保留原值；background/未偵測時正規化為 null，原值仍保留在 raw_json |
| latitude / longitude | 成對且合乎合法範圍，缺少時成對 null，使用節點原始位置 |
| timestamp_ms | Node 建立回報 UTC epoch ms（正式契約） |
| event_time_ms | Node 原始事件 UTC epoch ms；韌體舊格式未提供 timestamp_ms 時，暫以既有 event_time_ms 作為回報時間的相容來源，SQLite 標記 event_time_ms_fallback。若兩者皆無，拒收 |
| gps_time_ms | 若原始提供則保留，缺少為 null |
| detected / label / confidence | detected=false 或 label=background 時正規化為週期回報；偵測事件要求 event_id 和 event_time_ms 及 label，confidence 可空 |
| battery | 0–100 整數或 null；缺少電池資訊保存 null |

硬體組應確認未偵測時的 event_time_ms 是否為本次採樣／回報時間，並在後續韌體加入獨立 timestamp_ms。請提供每節點 sequence 回繞或重啟規則，與 event_id 唯一性。Gateway 不產生節點時間、GPS 或假電量。原始有效 JSON、封包 digest、sequence、事件欄位與接收時間保留在本地 firmware_receipts 表。JSON 非 UTF-8、異常軸座標、錯誤型別、缺少時間或偵測欄位會被計數並在日誌顯示原因。每批最多 32 節點／64 筆，例行預設 1 秒、偵測合併窗口 50 ms。

### 5. 常見問題

- 收件數為 0：確認 BR 目的位址與 Port、UDP 綁定介面、Windows 網路是否設為可信私人網路、防火牆是否允許 7892/UDP。僅在需要的網段和介面開放。可先使用 Mock 同機發包測試；若本機通過而硬體失敗，檢查 BR 路由與防火牆。
- UDP invalid：確認 UTF-8 JSON、時間是 UTC 毫秒、GPS 範圍、電池型別和有效版本。原始檔可在 Mock 重播。
- HTTP 401/403：核對適用 gateway_id 的雲端專用 Token。手機 C 只需要本機 Token，可在執行中的 Windows 呼叫 check_status.ps1 -ShowMobileToken，避免與雲端金鑰混用。
- 正式 API 404：正式 Gateway 未啟用或網址錯誤，先取得正式部署確認。測試仍可採 Mock 進行。
- pending／5xx：確認網路與 Render 服務；保留 SQLite，等待重送。長時間離線的偵測可能會進歷史但不觸發即時警報。
- Dashboard 只顯示一點：核對兩節點 ID、有效 GPS、事件時間與 drone label。雙節點可呈線段，三台非共線才可形成多邊形區域。固定節點位置設定可能覆蓋接收 GPS。
- Port 已占用：停止本套件舊實例或確認既有應用程序後選擇可用 Port；手機 C 及 Wi-SUN BR 的目的 Port 必須同步修改。

DPAPI 憑證、SQLite 資料和日誌位於解壓目錄 runtime 資料夾，部署版 ZIP 不包含憑證或既有資料庫。交付給硬體組時，正式專用 Token 請另走安全管道。

### WSS 與既有 HTTPS

- WSS 建立連線時沿用 x-upload-token Header，使用標準 TLS 憑證驗證。預設 WebSocket Ping/Pong 心跳每 20 秒，10 秒未回應視為失聯。連線發生錯誤或 ACK 未確認，Gateway 自動重連並使用相同 SQLite 批次；允許回退時可經既有 HTTPS API重送。
- HTTPS POST URL、GatewayBatch 原封包、認證、ACK 與 PostgreSQL 去重保持相容。舊版交付包可繼續使用 HTTPS，手機的本地 HTTP 及實體韌體 UDP 不受影響。
- 雲端 WSS 接收及 ACK 契約詳見架構規格。切換通道不需新建資料庫。
