# Android BR Simulator

Flutter 前景 HTTP Relay。`POST /relay` 接收 `node_01` 或 `node_02` 的單筆 JSON，保留原始位元組並轉送 Windows Gateway。收到 Gateway 的持久化 ACK 後才回覆 Node 成功。

```powershell
flutter pub get
flutter build apk --debug --no-pub
flutter test --no-pub
```

完整三機流程見 [第二階段驗收](../local_gateway/ANDROID_PHASE2.md)。
