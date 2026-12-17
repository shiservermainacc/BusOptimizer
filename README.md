# Bus Journey Optimizer

此專案上課報告製作

本機執行的台北市公車規劃器，使用 TDX 公車資料、本機 SQLite、Python CLI 與 Streamlit 地圖介面。`plan` 用來嚴格評估指定的公車走法；`live` 則比較靜態候選並以即時 ETA 預估抵達時間。

## 環境設定

需要 Python 3.11+。TDX 即時指令需要網路及 TDX Client ID／Client Secret；可將 `.env.example` 複製成 `.env` 後填入憑證，或設定環境變數。`.env` 已列入 `.gitignore`，不要提交憑證。

```powershell
Copy-Item .env.example .env
# 編輯 .env 填入 TDX_CLIENT_ID 和 TDX_CLIENT_SECRET
python -m backend check
```

先執行 `sync` 下載路線、站序與站牌座標：

```powershell
python -m backend sync
python -m backend summary
```

## 指令參考

所有站名參數建議加雙引號，特別是包含括號或空格的名稱。以下範例以 PowerShell 語法撰寫；每行是一個獨立指令。

### TDX 與本機資料

| 指令 | 用途 | 範例 |
|---|---|---|
| `check` | 呼叫 TDX，檢查路線、路線站序、站牌、Shape、ETA、即時車輛位置及班表端點，顯示 HTTP 狀態與回傳樣本。需要憑證及網路。 | `python -m backend check` |
| `sync` | 下載台北市靜態路線、去返程站序及站牌，更新本機 `data/bus_optimizer.sqlite3`。 | `python -m backend sync` |
| `summary` | 顯示本機資料庫的路線、方向、路線站序、站牌筆數與同步時間；不呼叫 TDX。 | `python -m backend summary` |
| `demo` | 執行內建的轉乘失敗示範，展示錯過班車後改搭下一班；不呼叫 TDX。 | `python -m backend demo` |

### 查詢站牌與路線

| 指令 | 用途 | 範例 |
|---|---|---|
| `stops <關鍵字>` | 搜尋本機站牌名稱，顯示 StopUID、站點編號及座標。括號要放在引號內。 | `python -m backend stops "台北車站(公園)"` |
| `route <路線>` | 顯示路線去程與返程的站序。 | `python -m backend route 234` |
| `candidates <起點> <終點>` | 依靜態站序列出可行候選；目前至多一次轉乘，尚未用 ETA 排抵達時間。 | `python -m backend candidates "松山車站(松山)" "臺灣科技大學"` |
| `eta <站牌> <路線...>` | 從一次台北市即時 ETA 批次中，列出指定站牌與路線的預估到站資料。可查多條路線；`--direction 0` 指去程，`--direction 1` 指返程，省略時查兩個方向。 | `python -m backend eta "消防局(松仁)" "基隆路幹線"` |

### 候車與行程規劃

| 指令 | 用途 | 範例 |
|---|---|---|
| `schedule <路線>` | 讀取或抓取該路線的 TDX 班表並快取到 SQLite；加 `--refresh` 強制重新抓取。 | `python -m backend schedule 284 --refresh` |
| `wait <路線> --at <本地時間>` | 依已快取班表的班距估計候車範圍與期望值。需先執行 `schedule`；這不是下一班車的精確 ETA。 | `python -m backend wait 284 --at 2026-12-14T08:10` |
| `plan <起點> <公車1> <轉乘站1> [<公車2> <轉乘站2> ...] <終點>` | 嚴格照輸入順序搭乘，不替換指定路線。以目前 ETA 計算候車；轉乘趕不上時，會沿完整公車方向循環查找上游 ETA。行駛時間仍以站點座標估算。 | `python -m backend plan "松壽路口" "284" "市政府(松壽)" "基隆路幹線" "臺灣科技大學"` |
| `live <起點> <終點>` | 產生靜態候選，再用單次台北市 ETA 快照評估並依預計抵達時間排序；最多一次轉乘。只顯示可完整估算方案可加 `--eta-only`。 | `python -m backend live "松山車站(松山)" "臺灣科技大學"` |

`live` 可用的篩選參數：

```powershell
python -m backend live "松山車站(松山)" "臺灣科技大學" --alternatives 10
python -m backend live "松山車站(松山)" "臺灣科技大學" --route 284 --route 基隆路幹線
python -m backend live "松山車站(松山)" "臺灣科技大學" --via "吳興街口"
python -m backend live "松山車站(松山)" "臺灣科技大學" --eta-only
```

- `--alternatives N`：最多顯示幾個候選，上限 50。
- `--route`：限制搭乘路線；多次指定時依序限制各段路線。
- `--via`：限制必須經過的轉乘站；可重複指定。
- `--eta-only`（別名 `--complete-only`）：隱藏 ETA／班距不足、無法完整估計抵達時間的候選。

`live` 會先以靜態移動時間排除明顯繞遠路線，再計算保留候選；目前靜態門檻為最快移動時間加 5 分鐘或 35%（取較大值）。所有即時 ETA 都是 TDX 快照，公車行駛時間則是座標估值，不保證實際抵達時間。

### 地圖前端

在專案根目錄安裝 UI 套件並啟動 Streamlit：

```powershell
python -m pip install -e ".[ui]"
python -m streamlit run frontend/app.py
```

起點與終點欄位會依本機站名即時篩選。按「開始導航」後，前端呼叫 `live` 並以卡片顯示候選；點選卡片會在地圖上高亮行程經過的站牌，不重載目前地圖視角。

## 路線線形資料現況

SQLite 有路線方向及站序，也有每筆站牌座標；目前本機快照中的 `stops` 與 `route_stops` 座標完整。但資料庫沒有儲存道路路徑的 Shape 幾何。直接把相鄰站牌用直線連起來會切過轉彎或街廓，不能當成公車實際路線，所以地圖目前只標站牌，不畫站點間連線。

若要畫出可信的公車路徑，需取得 TDX Shape 的座標序列，依 RouteUID、SubRouteUID 與方向快取到 SQLite，再依所選路段顯示對應線形。`check` 會驗證 Shape API 是否可用，但目前不會把 Shape 寫入資料庫。

## 其他

執行測試：

```powershell
python -m unittest discover -s tests -v
```

TDX 即時 ETA 缺漏觀察與後續調查記錄在 [ETA_OBSERVATION.md](ETA_OBSERVATION.md)。
