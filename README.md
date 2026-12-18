# OddlotRecorder 實單紀錄器（Windows 免安裝）

你照常用自己的下單介面（APP、網頁、其他下單軟體）做台股零股／整股交易，本程式在旁邊同時記錄：

- 你**庫存裡每一檔股票**的「整股＋盤中零股」五檔與成交（盤中有新成交的股票會自動加入；也可以另外指定代號）；
- 你自己的委託與成交（新單、刪單、改價、成交）與庫存變化；
- 收盤後的當日已實現損益。

13:40 自動結束（或輸入 `q` 提早結束），產生一個「回報包」zip（固定存到 `%USERPROFILE%\OddlotRecorder\回報包`，報告內建依交易日分開的下單模式分析），方便事後分析下單模式（成交當下的零整價差、
先零股還是先整股、補另一腳的時間、掛價或吃價、實際損益）。

## 下載

**[下載最新版 OddlotRecorder-win64.zip](https://github.com/kf182698/oddlot-recorder/releases/latest/download/OddlotRecorder-win64.zip)**
（不需要 GitHub 帳號；所有版本見 [Releases](https://github.com/kf182698/oddlot-recorder/releases)）

解壓縮後雙擊 `OddlotRecorder.exe`，操作方式見資料夾裡的 `使用說明-錄製.txt`（[線上版](docs/使用說明-錄製.txt)）。

需要：永豐金證券帳戶、你自己的 Shioaji API Key／Secret Key（正式環境權限）、憑證 .pfx 檔與密碼（查庫存與委託成交紀錄用）。

## 安全

- **只看不下單**：Shioaji 連線包在白名單（`safe_client.WatchOnlyClient`）裡，程式中沒有任何送單、刪單、改單的路徑。
- 金鑰、Secret、憑證密碼只在執行中使用，不存檔、不上傳；程式不會連到永豐以外的任何地方。
- 回報包（v1.0.3 起）zip 內只有 1 個資料檔 `data_日期.jsonl`：當天委託成交、庫存張數、前後 2 分鐘行情、每分鐘價差；不含身分證字號、帳號、姓名、金鑰、IP、成本價、損益、前一交易日紀錄；委託書號只留英文字母代碼、時間只寫時分秒；打包前自我檢查像個資的格式。報告留在本機不用寄。
- 回報包只存在你的電腦（`%LOCALAPPDATA%\OddlotRecorder\`），要不要寄給誰由你決定。
- 執行檔由 GitHub Actions 從本 repo 原始碼建置，Release 附 SHA256 檔可核對。

## 注意

- 每分鐘價差統計裡的「兩平 tick」以手續費 0.1425% × 2.8 折、每筆最低 1 元、ETF 證交稅 0.1%／個股 0.3% 估算，
  實際以你的券商費率為準（`src/oddlot_recorder/costs.py`）。
- 用 APP／網頁下的單，API 的委託回報是否收得到依券商系統而定；報告會列出各資料來源收到的筆數，
  收不到時以庫存變化為準，並建議另外附上下單介面的成交明細。
- 本工具僅供記錄與研究，不構成任何投資建議。

## 開發

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

建置：`.github/workflows/build.yml`（Windows runner：測試 → PyInstaller 資料夾版 → `--selftest` → zip＋SHA256；推 `v*` tag 建立 Release）。
