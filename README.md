# Bus Journey Optimizer (MVP)

本地終端機版台北公車規劃器。第一階段先驗證 TDX 資料可用性，並以可重現的測試資料驗證「轉乘趕不上就改搭下一班」的時間相依搜尋。

## 執行

需要 Python 3.11+，不需安裝第三方套件。

```powershell
Copy-Item .env.example .env
$env:TDX_CLIENT_ID = "你的 Client ID"
$env:TDX_CLIENT_SECRET = "你的 Client Secret"
python -m bus_optimizer check
python -m bus_optimizer sync
python -m bus_optimizer summary
python -m bus_optimizer stops "台北車站(公園)"
python -m bus_optimizer route 234
python -m bus_optimizer candidates "台北車站(公園)" "市政府"
python -m bus_optimizer plan "捷運永春站(忠孝)" "284" "吳興街口" "基隆路幹線" "臺灣科技大學"
python -m bus_optimizer schedule 284
python -m bus_optimizer wait 284 --at 2026-12-14T08:10
python -m bus_optimizer eta "捷運永春站(忠孝)" 284 611 --direction 0
python -m bus_optimizer live "捷運永春站(忠孝)" "臺灣科技大學"
python -m bus_optimizer demo
python -m unittest discover -s tests -v
```

`check` 會逐項檢查路線、路線站序、站牌、路線形狀、ETA、車輛動態與班表 API，輸出 HTTP 結果、筆數與欄位樣本。此檢查會向 TDX 發出請求；需先設定會員 API 憑證。憑證可放在未提交的本機 `.env` 或環境變數。

Python 3.13+ 的預設 TLS 嚴格模式可能拒絕缺少 Subject Key Identifier 的舊式 CA 憑證鏈。本專案只關閉 `VERIFY_X509_STRICT` 以相容這類憑證，仍保留 CA 信任鏈驗證與主機名稱驗證；不使用 `verify=False`。

`candidates <起點> <終點>` 只負責列出靜態候選，不作即時排序。`live <起點> <終點>` 保留候選路線搜尋，以一份台北市 ETA 快照評估最多 50 個方案，再依預計抵達時間排序；可用 `--alternatives N`、`--route`、`--via` 篩選。

`plan` 接受固定的站點／路線序列：`plan <起點> <公車1> <轉乘站1> [<公車2> <轉乘站2> ...] <終點>`。例如 `plan "捷運永春站(忠孝)" 284 "吳興街口" "基隆路幹線" "臺灣科技大學"` 會嚴格依序搭 284 到吳興街口，再搭基隆路幹線到終點，不會替換路線。方向由該路線的站序決定。計算候車時會比對指定路線、StopUID、方向，並保留 TDX 回傳的多筆車輛 ETA；抵達轉乘站晚於某些 ETA 時，會改等之後仍趕得上的車。站名建議用雙引號包住。

## MVP 範圍與限制

- `live` 只評分 `candidates` 生成的路線組合；`plan` 只計算使用者指定的固定路線序列。
- 行駛時間仍是座標距離估算，候車先用即時 ETA，錯過班車時只在有可用班距快取時推估下一班。
- 若站點沒有正常 ETA、也沒有適用班距，`plan/live` 會標出缺資料的路線及站點，不會虛構總時間。
- TDX 即時 API 目前透過 `check` 驗證，尚未引入地理編碼、地圖或前端。
