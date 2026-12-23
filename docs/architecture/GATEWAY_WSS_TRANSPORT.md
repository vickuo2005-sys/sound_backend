# Gateway WSS 與 HTTPS 傳輸契約

## 架構

```
Wi-SUN Node UDP ────────────────┐
Android BR HTTP /v1/reports ────┤
                                ↓
Windows Gateway → SQLite inbox/outbox → GatewayBatch
                                          ↓
                ┌─────────────────────────┴─────────────────────────┐
                │ WSS /api/gateway/v1/ws（預設）                      │
                │ HTTPS POST /api/gateway/v1/batches（相容及回退）    │
                └─────────────────────────┬─────────────────────────┘
                                          ↓
                    共用 GatewayCloud admission / PostgreSQL
                                          ↓
                         事件處理 Worker、融合、定位、Dashboard
```

兩種通道共用現有 gateway.telemetry.batch.v1（最多 32 個不同節點、64 筆回報、128 KiB），
相同 Gateway + 正規化批次 digest 去重，及跨 Gateway 的 device_id + event_id（偵測）
或週期回報 digest 去重。只有 PostgreSQL 提交後才產生成功 ACK。無新增雲端資料表。

## 正式端點及認證

- 既有 HTTPS POST：https://sound-backend.onrender.com/api/gateway/v1/batches
- 新增 WSS：wss://sound-backend.onrender.com/api/gateway/v1/ws
- 兩者均使用 x-upload-token Header，Token 與 gateway_id 綁定，使用 TLS。
- HTTPS URL、GatewayBatch body、200/201 HTTP status 與原有 ACK JSON 維持相容。現有硬體端交付包可繼續使用 HTTPS。
- WSS 升級前檢查 Token，拒絕失敗的連線。每個批次驗證同一 Token 對應的 gateway_id。
- 本機 HTTP 收件端點及 UDP 7892 的原始韌體格式維持相同。

## WSS 訊息與 ACK

建立長連線後，每一個 WebSocket text message 送出一個完整 **既有 GatewayBatch JSON**：
```json
{"schema_version":"gateway.telemetry.batch.v1","gateway_id":"gateway-01","reports":[]}
```
實際 reports 必須至少一筆。伺服器 response text JSON 為現有 ACK，另增加 type 與 http_status：
```json
{"type":"ack","http_status":201,"status":"ok","message":"gateway batch persisted","gateway_id":"gateway-01","digest":"<SHA-256>","report_count":1,"accepted_reports":1,"duplicate":false,"received_at_ms":1797972000000,"storage_ms":5.4}
```
已提交的同一 Gateway 批次再送，回 http_status=200、duplicate=true、accepted_reports=0。
無效資料或暫時性伺服器問題收到：
```json
{"type":"error","http_status":422,"detail":"Invalid Gateway batch"}
```
過大訊息關閉 WSS（1009），未通過 Gateway identity 的連線或訊息拒絕（1008）。
ACK 的 gateway_id、digest、report_count、accepted_reports、重複旗標與 status 皆核對後才能標為 delivered。

## 連線、心跳及回退

Windows Gateway 持有單一 WSS 連線、每次最多一批等待 ACK。協定層 Ping 每 20 秒，10 秒未收到 Pong
則偵測失聯；空閒時持續監看及重連，重連採既有 retry_base / retry_max 退避。
斷線、ACK 逾時、ACK 格式不符時，保留原 SQLite outbox payload；下一次送出的就是同一批次，
即使第一次已入庫但 ACK 遺失，跨協定重送也不會新增相同事件或重複融合。明確的永續 4xx 錯誤保留 failed 供診斷。

預設啟用 HTTPS 回退。若 WSS 不可用，Gateway 以同一 GatewayBatch、同一 Token 和 digest 經原 POST API 重送，
之後仍按退避持續嘗試建立 WSS。未取得任一有效 ACK 時資料保持待送。Windows 程式可在 config.json 設定：
```json
{
  "cloud_transport": "wss",
  "wss_http_fallback": true
}
```
將 cloud_transport 改為 http 選用原 HTTPS；wss_http_fallback=false 可測試單獨 WSS。
舊 config.json 缺少這兩欄時新 Windows 啟動器使用 WSS + HTTPS fallback。
原工具以 GATEWAY_CLOUD_TRANSPORT=http 為相容預設。SQLite queue identity 仍採相同 HTTPS origin，
只切換傳輸模式不需換資料庫。stats 會顯示 preferred_transport、last_upload.transport 和 wss 連線／回退統計。
