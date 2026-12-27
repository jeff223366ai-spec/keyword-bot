# 關鍵字輿情機器人

GitHub Actions 每 5 分鐘跑一輪：從 Notion「任務」讀啟用中的關鍵字，蒐集新聞、PTT、YouTube、論壇，新內容推到 Telegram，同時寫進 Notion「輿情」。只用免費服務，也不會在任何平台發文、留言或按讚。

## 金鑰
全部放在 Settings → Secrets and variables → Actions，不要寫進任何檔案。

| 名稱 | 用途 | 必要 |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | 推播 | 是 |
| `TELEGRAM_CHAT_ID` | 推播對象 | 是 |
| `NOTION_TOKEN` | 讀任務、寫輿情 | 是 |
| `YOUTUBE_API_KEY` | YouTube 搜尋，沒有就略過 | 否 |
| `TAVILY_API_KEY` | Dcard、Mobile01、巴哈姆特、Reddit，沒有就略過 | 否 |

## 手動執行
Actions →「輿情機器人」→ Run workflow：
- `run`：立刻跑一輪
- `chatid`：先對機器人傳一句話再執行，機器人會把你的 Chat ID 回給你
- `check`：測試每個來源抓不抓得到
- `discover`：盤點還有哪些台灣媒體可以加進 `config.json`

## 規則
- 只收 48 小時內的內容。來源沒寫時間的也收，發布時間留空。
- 同一網址只留一列、只推一次，以 Notion 裡的「原文連結」為準。
- 同標題 7 天內只留第一家。把 `config.json` 的 `keep_same_title` 改成 `true`，不同媒體的同標題就會全部保留。
- 新關鍵字第一輪只推最新 3 則，其餘直接存進 Notion。之後每個關鍵字每輪最多推 30 則，超過的也直接存進 Notion。
- Google 新聞轉址會還原成媒體網址，還原不了的保留轉址。
- YouTube 和論壇有免費額度，每次查一個關鍵字，輪流進行：YouTube 約每 15 分鐘一次，論壇約每 45 分鐘一次。
- 某個來源連續失敗 8 輪（約 40 分鐘）會在 Telegram 通知一次，恢復時再通知一次。
- 前一輪還沒跑完時，下一輪會排隊等它結束，不會同時跑，所以不會重複推播。

## 公開 repo 會露出什麼
程式碼、媒體與看板清單、Notion 資料庫編號（沒有金鑰就打不開），以及每輪的數量和失敗來源。關鍵字、標題、網址和金鑰都不會寫進執行紀錄；跨執行的狀態只存雜湊值。

## 防止排程被停用
公開 repo 連續 60 天沒有活動，GitHub 會停用排程。`keepalive.yml` 每週檢查，超過 30 天沒有 commit 就自動補一個。

## 測試
`python3 -m unittest discover tests`
