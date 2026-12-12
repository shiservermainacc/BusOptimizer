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
python -m bus_optimizer plan "捷運永春站(忠孝)" "臺灣科技大學"
python -m bus_optimizer schedule 284
python -m bus_optimizer wait 284 --at 2026-12-14T08:10
python -m bus_optimizer eta "捷運永春站(忠孝)" 284 611 --direction 0
python -m bus_optimizer live "捷運永春站(忠孝)" "臺灣科技大學"
python -m bus_optimizer demo
python -m unittest discover -s tests -v
```

`check` 會逐項檢查路線、路線站序、站牌、路線形狀、ETA、車輛動態與班表 API，輸出 HTTP 結果、筆數與欄位樣本。此檢查會向 TDX 發出請求；需先設定會員 API 憑證。憑證可放在未提交的本機 `.env` 或環境變數。

Python 3.13+ 的預設 TLS 嚴格模式可能拒絕缺少 Subject Key Identifier 的舊式 CA 憑證鏈。本專案只關閉 `VERIFY_X509_STRICT` 以相容這類憑證，仍保留 CA 信任鏈驗證與主機名稱驗證；不使用 `verify=False`。

`candidates <起點> <終點>` 依靜態站序列出直達與轉乘組合；`plan/live` 預設評估最多 50 條候選，以一次臺北市即時 ETA 快照估算等車，再按預計抵達時間排序，並沿用座標估算行駛時間。輸出會列出有效 ETA 覆蓋的候選上車站數。可用 `--alternatives N` 調整方案數；`plan --route 284 --route 611` 可指定路線順序；`--via <站名>` 可指定轉乘站。站名建議用雙引號包住。

## MVP 範圍與限制

- `plan/live` 只評分 `candidates` 生成的路線組合，依路線 UID、StopUID 與候選站序的方向配對 ETA，避免反向站牌。
- 行駛時間仍是座標距離估算，候車先用即時 ETA，錯過班車時只在有可用班距快取時推估下一班。
- 若站點沒有正常 ETA、也沒有適用班距，`plan/live` 會標出缺資料的路線及站點，不乱給總時間。
- TDX 即時 API 目前透過 `check` 驗證，尚未引入地理編碼、地圖或前端。
