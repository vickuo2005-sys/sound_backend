# Multi-Gateway Cloud Fusion V1 延遲診斷與優化

在 2 Gateway／4 Node 的 50 組壓力測試，模擬 Node 發送至完整區域畫面 P95 由 6,046.1 ms 降至 2,761.8 ms，減少 3,284.3 ms（54.3%）。同一比較中，雲端接收至每筆定位完成 P95 由 3,354.0 ms 降至 2,500.0 ms，減少 854.0 ms。全部融合成員正確，未產生重複或遺失事件。

1.5 秒定位與 500 ms 首次警報是負載相依的目標。2 Gateway／4 Node 壓力測試的定位 P95 為 2,500.0 ms，首次警報至畫面 P95 為 2,623.4 ms。每組發送間隔增加 250 ms 的測試，兩項 P95 分別為 189.0 ms 與 197.7 ms。各負載結果見下表。

## 原始基準與計時定義

前一版交付的 2.758 秒 P95 配有 150 筆定位樣本。開始時間是後端開始持久化批次的接收時間，結束時間是該回報的定位結果寫入背景交易之後、最終交易提交之前。定位用時包括持久化後等待背景取件。原版同一 pytest fixture 在這台 Windows 重跑，P95 為 1.802 秒。後面的前後比較另用同一控制端、相同負載和瀏覽器測量，反映開發主機不同時段的負載差異。

配對壓力測試的原版為 696d456，新版為 531ed74。50 組場景各自建立新的 PostgreSQL 17 資料庫，其餘條件維持相同。一般比較關閉高詳細度診斷，以相同的 200 ms 固定批次比較後端和 Dashboard。批次策略測試另行執行。每次的合成事件時間相對於測試開始，其組間差為 55 秒，各報告仍在短時間內集中送出。

- 手機 AI、Node SQLite、BR、Gateway、雲端、瀏覽器各程序內的區間使用 monotonic clock。診斷可以透過 event_id 和 device_id 關聯，例行回報另外帶原契約 timestamp_ms。手機 Android 的實際耗時需另外收集。
- Node→BR 量測為 Node 發出請求至取得端到端 ACK 的 RTT。BR→Gateway 由 BR 獨立量測 RTT。兩者都涵蓋下游處理。跨裝置未校正的時間戳不直接相減，保留原節點與事件時鐘。
- Gateway 批次等待以 SQLite 入列到 ACK 時刻，扣除同批 HTTP RTT 估算，包含等待 outbox 可傳送的時間。SQLite 接收診斷計至本機持久化回應，包含執行緒排程。FastAPI 驗證、SQL 呼叫、COMMIT 分別計時。
- Cloud 接收→取件使用同一後端程序的 monotonic 標記，COMMIT→取件有同程序資料時獨立量測。跨程序重啟的 wall-clock 間隔另有標記。Fusion 匹配窗在同一行程內用作條件，並無刻意阻塞。Advisory Lock 等待獨立統計。
- 首次警報採第一個該群組 event_trigger；首次有效區域為二個節點以上；完整區域為達到該組所有已知有效節點。完整定位使用最後一個觀測的定位結果完成時刻，現場無法預知之後是否還會晚到。
- 同一台 Windows 控制端發送 HTTP，Chromium 使用 WebSocket 及後續兩次 requestAnimationFrame 量測畫面更新機會。DOM 另行檢查事件 ID 和初步警報。這組數字涵蓋本機瀏覽器排程，光學顯示與麥克風事件起點待實測。P95 直接從各端點差值取樣。

## 同條件壓力測試 P95

| 負載，每案 50 組 | 雲端接收→每筆定位前→後 ms | 雲端接收→首次警報畫面前→後 ms | 模擬 Node 發送→完整區域畫面前→後 ms |
|---|---:|---:|---:|
| 1 Gateway／2 Node | 1,968.0 → 1,004.0 | 3,436.6 → 1,147.8 | 3,620.6 → 1,384.2 |
| 2 Gateway／4 Node | 3,354.0 → 2,500.0 | 5,710.1 → 2,623.4 | 6,046.1 → 2,761.8 |
| 4 Gateway／8 Node | 11,177.0 → 7,278.0 | 23,388.4 → 7,644.1 | 24,523.4 → 8,611.2 |
| 4 Gateway／8 Node 同時突發 | 10,784.0 → 7,111.0 | 21,693.9 → 7,968.4 | 25,049.9 → 10,670.0 |
| 2 Gateway／4 Node，組間節流 250 ms | 221.0 → 189.0 | 434.2 → 197.7 | 911.2 → 673.2 |

### 雙 Gateway 各階段

| 指標 | 樣本數，前／後 | P50 前／後 ms | P95 前／後 ms | P99 前／後 ms | Max 前／後 ms | Average 前／後 ms |
|---|---:|---:|---:|---:|---:|---:|
| Node 發送→BR 回端到端 Gateway ACK | 200／200 | 15.0／14.3 | 34.8／35.5 | 49.8／46.1 | 63.4／62.1 | 17.3／17.4 |
| Gateway 入列→Cloud ACK | 200／200 | 319.0／257.0 | 491.0／477.0 | 558.0／547.0 | 601.0／577.0 | 323.6／267.6 |
| Cloud 接收→首次警報 WebSocket | 50／50 | 3,393.7／2,352.3 | 5,517.6／2,587.8 | —／— | 5,656.2／2,669.4 | 3,414.2／2,119.1 |
| Cloud 接收→首次有效區域畫面 | 50／50 | 3,615.8／2,408.1 | 5,741.0／2,653.3 | —／— | 5,922.6／2,722.6 | 3,625.1／2,187.0 |
| Cloud 接收→完整融合定位 | 50／50 | 2,865.0／2,312.0 | 3,414.0／2,543.0 | —／— | 3,486.0／2,586.0 | 2,621.0／2,106.4 |
| Cloud 接收→軌跡更新畫面 | 50／50 | 3,615.8／2,408.1 | 5,741.0／2,653.3 | —／— | 5,922.6／2,722.6 | 3,634.3／2,187.0 |
| Cloud 接收→完整區域畫面 | 50／50 | 3,615.8／2,428.9 | 5,846.9／2,722.5 | —／— | 5,959.1／2,828.2 | 3,685.0／2,224.2 |
| 模擬 Node 發送→完整區域畫面 | 50／50 | 3,730.8／2,552.3 | 6,046.1／2,761.8 | —／— | 6,113.6／2,970.2 | 3,844.2／2,362.2 |
| 瀏覽器收到 WS→畫面更新機會 | 550／548 | 160.9／35.8 | 224.8／77.3 | 262.0／94.4 | 281.4／95.9 | 148.1／39.2 |

以前後一致的工作完成點計算，雙 Gateway 吞吐由 35.1 變為 37.2 筆／秒。FastAPI 子程序累計 CPU 為 3.27 → 2.72 CPU 秒，尖峰 Working Set 為 92.0 → 91.7 MiB。原始 JSON 另列所有 Gateway 和 BR 子程序，未將 PostgreSQL 或 Chromium 算入應用程式 CPU／RAM。

## 瓶頸排序與來源證據

| 觀察 | 雙 Gateway 診斷跑的 P95 ms | 解讀 |
|---|---:|---|
| PostgreSQL 提交到背景取件 | 4,288.7 | 集中入列時單一有序工作迴圈仍會累積隊列。 |
| Gateway 批次與 outbox 等待估計 | 274.0 | 受本機批次期限與目前上傳工作影響。 |
| Gateway→後端 HTTP RTT | 180.0 | 包含 HTTP 傳輸、驗證與提交。 |
| 雲端原始資料交易含 COMMIT | 170.7 | 採同一後端單調時鐘。 |
| Gateway SQLite 持久化回應 | 22.4 | 包含執行緒派送及 SQLite COMMIT。 |
| BR→Gateway RTT | 29.6 | BR 自己的單調時鐘。 |
| FastAPI 請求驗證 | 1.5 | 包含讀取本文和資料格式驗證。 |
| 入庫 SQL I/O | 39.4 | 包含呼叫 PostgreSQL 與等候回應。 |
| 入庫 COMMIT | 62.6 | 獨立於執行查詢時間。 |
| 瀏覽器畫面排程代理指標 | 77.6 | 由兩次瀏覽器幀回呼觀察。 |
| Fusion 全段 | 26.4 | 包含查詢、程式運算和鎖等待。 |
| Fusion Advisory Lock | 0.6 | 量測取得同一標籤的交易鎖。 |
| Fusion 真正刻意等待 | 0.0 | 按觀測時間建立候選，沒有計時阻塞。 |
| Localization 純計算與診斷 | 0.0 | 既有演算法不變。 |
| Tracking 全段 | 9.2 | 保留關聯、時序、速度與創新距離門檻。 |
| Tracking SQL I/O | 8.6 | 同一事件 Tracking 階段內的 SQL 呼叫。 |
| 有序 WebSocket 推播工作 | 2.7 | 服務端完成提交才進入有界推播工作。 |

隔離 PostgreSQL 17 query plan 使用 50,000 筆 ledger、200 筆 pending，取得 4 筆的 EXPLAIN ANALYZE 執行 0.046 ms，索引為 gateway_cloud_pending_idx。同一連線 100 次 SELECT 1 的本機 P95 為 0.111 ms。入庫批次以 set-based SQL 取代逐筆查詢，新的非重複批次由 3 個固定操作加上每筆約 4 個操作，降到最多 7 個操作。合併同一交易內相同事件和 Group 的查詢，也移除推播前重開 PostgreSQL 查詢來源的成本。

## 批次策略

| 策略，2 Gateway／50 組 | 批次 | Gateway 等待估計 P95 ms | Gateway 至 Cloud ACK P95 ms |
|---|---:|---:|---:|
| 固定 1 秒 | 4 | 913.0 | 1,016.0 |
| 固定 200 ms | 16 | 231.0 | 407.0 |
| 事件立即 Flush | 149 | 7,393.0 | 7,554.0 |
| 事件 50 ms，自適應合併 | 28 | 212.0 | 350.0 |

雲端模式預設選擇 50 ms 事件合併。有活躍上傳時，新回報會在 SQLite inbox 合併至前一批結束、例行截止或達到批次容量，並用 HTTP client 的既有 keep-alive。一般心跳維持 1 秒批次。立即 Flush 在集中送出時產生更多小批次，造成串行 outbox 雍塞。所有模式沿用同一份 SQLite 持久化、重送內容和嚴格 ACK 驗證。

## 融合與 Tracking 正確性

所有壓力測試的 PG 群組成員符合預期，四種拓撲各 50 組。1 Gateway 建立 LineString，2 與 4 Gateway 建立 Polygon。首次 Node 偵測保留初步提示，後續 Node 以同一群組更新地圖。Fresh DOM 測試檢查初步提示、第二個節點加入後仍顯示同一首次事件、第三個節點形成 Polygon。原有 10 秒等自適應匹配條件和晚到合併窗口照常運作。

150 筆定位結果與 98 個軌跡點的雙 Gateway 重播中，50 筆為單節點，98 筆通過門檻並留下軌跡點，2 筆因創新距離門檻被拒絕。50 個同一事件群組依序接收三筆觀測，共 50 筆首次定位與 100 筆群組更新。初步單節點未達區域追蹤條件。正式區域追蹤使用原有門檻，拒絕量測不再查詢舊點或推送同一個舊狀態。依目前資料集，沒有觀察到時間倒序拒絕、重複量測、fallback 設定拒絕或遺失。重送測試另外確認去重和寫入唯一性。

壓力測試瀏覽器觀察時間有界。4 Gateway 原版觀察到 43/50 個完整區域幀，優化後 50/50；資料庫兩版均為 50/50。初步警報和區域效果仍取決於連線客戶端的排程。瀏覽器另通過 65 秒 idle WebSocket 檢查及閒置後更新。

## 回歸驗證與變更

- Python 全套件 507 通過、22 跳過、1 項既有 Starlette 棄用警告。跳過項目需要獨立的 Redis 或 Docker。涵蓋原有 API、ACK 後重啟、Gateway 離線補送、慢資料庫鎖無提前 ACK，以及同一 PostgreSQL 交易內回滾後重試。
- Flutter Node 114 項通過。Dart BR 單元及 UI 4 項通過，另有 Dart BR→真實 Gateway→Mock 端到端 1 項通過。
- 程式變更涵蓋 Gateway config/store/app、模擬 BR、Android Node queue 與兩側時鐘、Gateway Cloud 工作／追蹤診斷、既有 Fusion/Localization 查詢、Dashboard 與測試。新增 tools/multi_gateway_latency_lab.py 及 services/gateway_latency.py。此版無資料庫 migration。

| 變數 | 用途 |
|---|---|
| GATEWAY_LATENCY_DIAGNOSTICS | 預設 false。FastAPI、Gateway、Python BR 由環境開啟。Flutter Node 與 Dart BR 以 --dart-define=GATEWAY_LATENCY_DIAGNOSTICS=true 建置。 |
| GATEWAY_EVENT_COALESCE_MS | render-ingest 預設 50。0 立即 Flush，off 固定原批次間隔。Mock 與 Render Test 預設保持固定批次。 |
| GATEWAY_CLOUD_WORK_CHUNK | 預設 4，每個交易至多 1–8 筆，約 25 ms 後在報告邊界結束。保留逐筆 savepoint、排序及 advisory lock。 |

## 重跑與隔離 staging 實測

本機資料庫必須為 loopback 專用 PostgreSQL，並允許建立與移除測試暫用資料庫。建議在沒有其他基準測試或建置作業的時段循序執行。

```powershell
$env:MULTI_GATEWAY_TEST_PG_DSN = 'postgresql://gateway_lab@127.0.0.1:55432/postgres?sslmode=disable'
$browser = 'C:/Program Files/Google/Chrome/Application/chrome.exe'
python tools/multi_gateway_latency_lab.py --checkout $beforeWorktree --work $scratch --output $beforeJson --browser $browser --suite topology
python tools/multi_gateway_latency_lab.py --checkout $afterWorktree --work $scratch --output $afterJson --browser $browser --suite topology
python tools/multi_gateway_latency_lab.py --checkout $afterWorktree --work $scratch --output $profileJson --browser $browser --suite quick --diagnostics
python -m pytest -q tests/
```

若日後要量測 Render，先從 Render 與 Supabase 控制台確認目標服務、分支、PostgreSQL 專案及專用 Token 都與正式環境隔離。僅在已確認的測試服務啟用 GATEWAY_LATENCY_DIAGNOSTICS，在 Windows Gateway 指向該服務的 /api/gateway/v1/batches，並開啟相同診斷。以專用 Node／BR 和測試憑證執行，使用唯讀 smoke 驗證狀態，透過 adb、Render 日誌與瀏覽器診斷關聯事件。

```powershell
python tools/multi_gateway_release.py smoke $verifiedIsolatedRenderOrigin --expect-enabled
adb logcat -s flutter | Select-String 'GATEWAY_LATENCY|GATEWAY_BR'
# 已開啟該隔離服務 Dashboard 時，在 DevTools 查看 window.gatewayBrowserLatency。
```

若要量測真正的聲音起點，另需可靠的共同控制端或經驗證同步的裝置時鐘。音訊視窗與推論本身、實體 Wi-Fi／Wi-SUN 傳輸、遠端 PostgreSQL RTT、必須等候的晚到觀測和瀏覽器幀率仍影響端到端結果。Render、Supabase 及 Android 實機此次未操作，也未推送或部署正式服務。

## 修改檔案

後端與 BR

- `.env.staging.example`
- `android_br_simulator/lib/relay_server.dart`
- `local_gateway/.env.example`
- `local_gateway/app.py`
- `local_gateway/config.py`
- `local_gateway/simulators.py`
- `local_gateway/store.py`
- `main.py`
- `services/event_fusion.py`
- `services/gateway_cloud.py`
- `services/gateway_latency.py`
- `templates/dashboard_v2_4.html`
- `tests/test_local_gateway.py`
- `tests/test_multi_gateway_e2e.py`
- `tools/multi_gateway_latency_lab.py`

Flutter Node

- `lib/gateway_test/gateway_node_transport.dart`
- `lib/main.dart`
- `test/gateway_node_transport_test.dart`

量測與測試報告存於 docs/performance/MULTI_GATEWAY_LATENCY_OPTIMIZATION.md。兩個開發分支均為 perf/multi-gateway-end-to-end-latency。
