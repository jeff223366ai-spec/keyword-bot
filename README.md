# 關鍵字輿情機器人

GitHub Actions 每 5 分鐘跑一輪（由 cron-job.org 定時啟動）：從 Notion「任務」讀啟用中的關鍵字，蒐集新聞、PTT、YouTube、論壇，新內容推到 Telegram，同時寫進 Notion「輿情」。只用免費服務，也不會在任何平台發文、留言或按讚。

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
- `discover`：盤點還有哪些台灣媒體可以加進 Notion「媒體來源」

## 設定
所有設定都存在 Notion「輿情工作流」頁面，三種方式改都可以，效果一樣：
- 在 Telegram 點按鈕：輸入框下方有「新增關鍵字」「關鍵字清單」「設定」「說明」，清單和設定訊息裡也有按鈕。也可以打指令，傳 /help 看說明
- 直接改 Notion 的「任務」「機器人設定」「媒體來源」三個資料庫
- 請 Duet 改

Telegram 的按鈕和指令在每一輪開始時處理，所以第一次回覆最多要等約 5 分鐘。最後一次操作後的 10 分鐘內，每輪蒐集完會再聽 Telegram（每輪最多 4 分鐘，下一輪接著聽），這段時間的下一步大多會馬上回應；沒人操作時不會多等。只接受 `TELEGRAM_CHAT_ID` 這個對話的指令，超過 30 分鐘的舊訊息不處理。

| 設定 | 預設 | Telegram |
|---|---|---|
| 關鍵字 | Notion 任務資料庫 | `/add 關鍵字` 新增；`/list`、`/pause 2`、`/resume 2`、`/del 2`、`/platform 2 新聞 PTT` |
| 暫停推播 | 否 | `/mute`、`/unmute`（暫停時仍會存進 Notion） |
| 靜音時段 | 無 | `/quiet 23-7`、`/quiet off` |
| 只推標題有關鍵字 | 否 | `/title on`、`/title off` |
| 不同媒體同標題全部保留 | 是 | `/same on`、`/same off` |
| PTT 看板 | Gossiping、HatePolitics、TaichungBun、Lifeismoney | `/boards add Stock`、`/boards del Stock` |
| 媒體來源 | 43 家 | `/feeds`、`/feeds add 網址`、`/feeds off 3`、`/feeds on 3` |

## Muse
機器人不會連到 Muse。Muse 依自己的排程把 Threads、Instagram 貼文寫進 Notion「輿情」（「由誰蒐集」填 Muse），機器人每輪讀出還沒推過的，推到 Telegram。沒有「原文連結」的不推。執行狀態遺失時，已在 Notion 的 Muse 貼文不會補推，避免重複。

## 規則
- 只收 48 小時內的內容。來源沒寫時間的也收，發布時間留空。
- 同一網址只留一列、只推一次，以 Notion 裡的「原文連結」為準。
- 「不同媒體同標題全部保留」打開時（預設），不同網址的同標題報導各自推播、各寫一列；同一網址仍只留一列。關掉時，同標題 7 天內只留第一家。
- 新關鍵字第一輪只推最新 3 則，其餘直接存進 Notion。之後每個關鍵字每輪最多推 30 則，超過的也直接存進 Notion。
- Google 新聞轉址會還原成媒體網址，還原不了的保留轉址。
- YouTube 和論壇有免費額度，每次查一個關鍵字，輪流進行：YouTube 約每 15 分鐘一次，論壇約每 48 分鐘一次。
- 論壇用 Tavily 基本搜尋（每次 1 個額度）。免費額度每月 1,000 次、每月 1 日重置；機器人自己記次數，每天再向 Tavily 對一次實際用量，當月用到 950 次就暫停論壇搜尋並在 Telegram 通知一次，下個月自動恢復。
- 某個來源連續失敗 8 輪（約 40 分鐘）會在 Telegram 通知一次，恢復時再通知一次。
- 前一輪還沒跑完時，下一輪會排隊等它結束，不會同時跑，所以不會重複推播。

## 公開 repo 會露出什麼
程式碼、媒體與看板清單、Notion 資料庫編號（沒有金鑰就打不開），以及每輪的數量和失敗來源。關鍵字、標題、網址和金鑰都不會寫進執行紀錄；跨執行的狀態只存雜湊值。

## 定時執行
GitHub 內建排程在這個 repo 一直沒有觸發，所以改由 [cron-job.org](https://cron-job.org) 每 5 分鐘呼叫一次：

- 網址：`POST https://api.github.com/repos/jeff223366ai-spec/keyword-bot/actions/workflows/bot.yml/dispatches`
- 標頭：`Authorization: Bearer <權杖>`、`Accept: application/vnd.github+json`、`Content-Type: application/json`
- 內容：`{"ref":"main"}`，成功回 204；回 400 通常是引號被換成彎引號。
- 權杖是 fine-grained，只開 keyword-bot 的 Actions 讀寫，只存在 cron-job.org。

`bot.yml` 仍留每小時一次的內建排程當備援。

## 防止排程被停用
公開 repo 連續 60 天沒有活動，GitHub 會停用內建排程（不影響 cron-job.org 的呼叫）。`keepalive.yml` 每週檢查，超過 30 天沒有 commit 就自動補一個。

## 測試
`python3 -m unittest discover tests`
