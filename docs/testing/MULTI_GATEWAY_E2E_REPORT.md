
# Multi-Gateway Cloud Fusion V1 端到端驗證

驗證於 Windows 使用兩組 Python Node／BR 模擬鏈、兩個 Gateway Uvicorn 程序、兩份 SQLite、既有 FastAPI 和隔離的 PostgreSQL 17 完成。測試程式只對 loopback 發送請求。每案以新 PostgreSQL 資料庫執行並清理，同一 Migration 套用兩次。資料來源為固定合成座標、事件時間和負載。

## 結果

| 驗證 | 結果 |
|---|---|
| 完整後端測試 | 505 通過、22 跳過、0 失敗，1 項既有 Starlette TestClient 棄用警告。跳過項目為需要另備 Redis／Docker 的既有測試。 |
| 新增 PostgreSQL E2E | 5 通過，含 50 組基準測試、關閉功能時的舊 Dashboard、Migration 與唯讀 smoke。 |
| Flutter Node | 113 通過，含 Gateway Test 模式和四個節點 ID。 |
| Dart BR | 5 通過，其中 4 個為 Flutter 測試，1 個以真實本機 Gateway／Mock Backend 驗證 Dart relay。雙 relay 測試涵蓋 4 個 ID、獨立目標及原始位元組。 |
| Android Debug APK | Node gatewayTest 和 BR 兩個套件均建置成功，target SDK 36。Node 在 D 槽建置時 Kotlin daemon 採用 fallback 完成。ADB 無連接裝置，未執行手機安裝或測試。 |

## PostgreSQL 與既有流程證據

- Gateway A 的 node_01 到達時，原有 event_groups 形成 single_node。加入 node_02 後，同一 group ID 產生 LineString。Gateway B 的 node_03 晚到且事件時間早於 node_02，仍在同一 group ID 形成三點 Polygon。原有 /event-groups 同時回傳 gateway-A 與 gateway-B。
- node_04 的例行回報與其餘 Node 共用 timestamp_ms，回報持久化且出現在節點來源。該組 PG events 只有三筆偵測。/event-groups/{group_id}/localization 回傳同一 group ID 的定位結果，target_track_points 中存在測量。WebSocket 實收 event_group、event_trigger、location_update、localization_result、track_update。
- 相同 Gateway 與批次內容重送回 200；相同 Node 經另一 Gateway 重送回 201 且新增回報數為 0，保存兩個來源。Gateway→舊 /events 與舊 /events→Gateway 均驗證只有一列事件。重複批次後事件、定位及軌跡點筆數維持一致。
- Gateway A 停止時，BR A 回 503，B 獨立取得雲端持久化 ACK。停止雲端後，A 的 SQLite 保留佇列並記錄重試。重啟 A 及 FastAPI 後，既有 outbox 內容逐字一致並送達，B 在雲端 ACK 前已落盤的回報也由同一 PostgreSQL 恢復處理。
- 透過測試用 PostgreSQL trigger 在背景處理最後寫入時故意失敗。事件、群組及定位寫入一併回滾，原始已 ACK 回報仍在。移除故障後由背景工作自動重試。較舊的三個節點事件能形成歷史 Polygon，同時無即時警報和新軌跡點。
- 驗證 Gateway Token 錯誤、身分不符、錯 schema、超 128 KiB、65 筆、33 節點均被拒絕。舊 /api/test-gateway 和 Gateway Test Preview 仍回應，且 PG 正式資料表筆數一致。

## 50 組合成事件延遲

兩套 BR 與 Gateway 並行送出共 200 筆 Node 回報。50 組間隔使用合成事件時鐘，不是等待真實聲源。50 組在 PostgreSQL 留下 150 筆事件、50 個 Polygon、150 筆定位結果和 98 個軌跡點。既有追蹤過濾與關聯仍套用。各階段統計使用最近秩百分位，單位毫秒。

| 階段 | N | P50 | P95 | 最大 |
|---|---:|---:|---:|---:|
| Gateway 接收到 HTTP 上傳開始，估計值 | 200 | 150 | 266 | 355 |
| Gateway 接收到雲端 ACK | 200 | 309 | 447 | 555 |
| 雲端原始批次入庫，含 PostgreSQL COMMIT | 22 | 135.63 | 228.65 | 306.17 |
| 既有事件表寫入，背景交易內 | 150 | 0.77 | 2.10 | 10.80 |
| Event Fusion | 150 | 7.76 | 16.61 | 50.25 |
| Localization | 150 | 3.81 | 6.64 | 11.88 |
| Tracking 呼叫 | 150 | 2.69 | 11.01 | 15.04 |
| 雲端接收至定位完成，含等待佇列 | 150 | 2526 | 2758 | 2862 |
| 雲端接收至背景處理完成旗標，提交前 | 150 | 2530 | 2761 | 2867 |

Gateway 上傳開始時間以 outbox 紀錄完成時刻減 HTTP round-trip 估算。含 COMMIT 的批次入庫時間由 FastAPI 的單調時鐘產生並帶回 ACK。背景階段由同一後端程序測量。此數據代表本機隔離回環測試，不涵蓋 Wi-Fi、實體 Wi-SUN、Render 網路或正式資料庫負載。

## 尚待環境驗證

程式已提交審查。自動化與本機隔離 PostgreSQL 驗證已完成。仍需驗證隔離 Render／Supabase 的 HTTPS 與部署重啟、四台 Android Node 與兩台 BR 的現場收音及網路斷線、實體 Wi-SUN BR、以及實地定位和軌跡品質。正式環境未部署。
