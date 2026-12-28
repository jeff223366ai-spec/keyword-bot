"""Telegram 指令。每一輪開始時處理一次，所以第一次回覆最多要等到下一輪（約 5 分鐘）。
有人正在操作時，這一輪蒐集完會再聽幾分鐘，接下來的步驟（例如輸入關鍵字）就能馬上回應。

設定都存在 Notion，所以在 Telegram 改、在 Notion 改、請 Duet 改，效果都一樣。
只接受 TELEGRAM_CHAT_ID 這個對話傳來的指令，其他人傳的一律不理。
"""
import html
import logging
import os
import re
import time
import traceback

import sources
from sources import Rule, SourceError, norm

log = logging.getLogger("yuqing-bot")

MAX_AGE = 30 * 60            # 超過 30 分鐘的舊訊息不處理，避免以前隨手傳的字被當成關鍵字
LINGER = 10 * 60            # 最後一次操作後 10 分鐘內都繼續聽（跨輪接力），下一步就能馬上回應
LINGER_MAX = 4 * 60         # 每輪最多多聽 4 分鐘，不耽誤下一輪蒐集；還在操作的話下一輪會接著聽
POLL = 25                   # 每次向 Telegram 等新訊息的秒數
ALLOWED = ["message", "callback_query"]
BOT_PLATFORMS = ["新聞", "PTT", "YouTube", "論壇"]
ALL_PLATFORMS = BOT_PLATFORMS + ["Threads", "Instagram", "Facebook"]
MENU = [("add", "新增關鍵字"), ("list", "關鍵字清單"), ("settings", "設定與運作狀況"), ("help", "使用說明")]

# 輸入框下方的固定按鈕，按下去等於傳出這段文字
KEYS = {"➕ 新增關鍵字": "/add", "📋 關鍵字清單": "/list", "⚙️ 設定": "/settings", "❓ 說明": "/help"}
KEYBOARD = {"keyboard": [[{"text": "➕ 新增關鍵字"}, {"text": "📋 關鍵字清單"}], [{"text": "⚙️ 設定"}, {"text": "❓ 說明"}]],
            "is_persistent": True, "resize_keyboard": True, "input_field_placeholder": "按下按鈕後約 5 分鐘內回覆"}
KEYBOARD_VERSION = 2

# 機器人請你輸入文字時用的開頭。回覆這則訊息的內容，就會照開頭交給對應的指令
ASK = {"✏️ 請輸入要新增的關鍵字": "add", "✏️ 請輸入靜音時段": "quiet",
       "✏️ 請輸入 PTT 看板的英文名稱": "boards add", "✏️ 請輸入媒體網站的網址": "feeds add"}

HELP = """<b>按鈕怎麼用</b>
輸入框下方的按鈕可以新增關鍵字、看清單和設定。清單和設定訊息裡的按鈕點一下就會生效。

按下後會在<b>下一輪執行時</b>處理，第一次回覆最多約 5 分鐘。回覆之後的 10 分鐘內，接下來的步驟（例如輸入關鍵字、再按其他按鈕）大多會馬上回應。可以一次連按好幾個，會依序處理。

<b>關鍵字寫法</b>
<code>台中 捷運</code>　兩個都要出現
<code>台中捷運|中捷</code>　任一個出現
<code>台中捷運 -徵才</code>　排除「徵才」

<b>也可以打指令</b>
/add 關鍵字、/list、/settings
/pause 2、/resume 2、/del 2、/platform 2 新聞 PTT
/mute、/unmute、/quiet 23-7、/title on、/same on
/boards add Stock、/feeds add 網址

也可以直接在 Notion「輿情工作流」裡改，或請 Duet 改。"""


def now():
    return time.time()


def handle(run):
    """處理還沒讀過的 Telegram 訊息和按鈕。有改到設定就回傳 True。"""
    setup(run)
    try:
        updates = run.tg.call("getUpdates", timeout=0, allowed_updates=ALLOWED)
    except Exception as e:                               # 讀不到指令不影響蒐集
        log.warning("讀取 Telegram 指令失敗：%s", type(e).__name__)
        return False
    if not updates:
        return False
    changed, count = process(run, updates)
    log.info("處理 Telegram 指令與按鈕：%d 則", count)
    return changed


def linger(run):
    """有人正在操作時，蒐集完先別結束，繼續聽 Telegram，下一步就能馬上回應。"""
    data, start = run.state.data, now()
    if start - data.get("talk", 0) >= LINGER:
        return
    count, run.lingering = 0, True
    while True:
        left = min(data.get("talk", 0) + LINGER, start + LINGER_MAX) - now()
        if left < 1:
            break
        try:
            updates = run.tg.call("getUpdates", timeout=int(min(POLL, left)), allowed_updates=ALLOWED)
        except Exception as e:
            log.warning("等待 Telegram 操作時失敗：%s", type(e).__name__)
            break
        if updates:
            try:
                count += process(run, updates)[1]
            except Exception as e:                       # 出錯就結束等待，不影響這一輪已完成的蒐集
                log.warning("處理 Telegram 操作時失敗：%s", type(e).__name__)
                break
    log.info("等待後續操作 %d 秒，處理 %d 則", int(now() - start), count)


def process(run, updates):
    tg = run.tg
    # 先確認收到，就算處理到一半出錯，同一個指令也不會每輪重跑
    tg.call("getUpdates", offset=updates[-1]["update_id"] + 1, timeout=0, limit=1)
    changed, count = False, 0
    for update in updates:
        tap = update.get("callback_query")
        message = (tap or {}).get("message") or update.get("message") or {}
        if str((message.get("chat") or {}).get("id")) != str(tg.chat):
            continue
        if tap:
            try:
                tg.call("answerCallbackQuery", callback_query_id=tap["id"])
            except Exception:                            # 太久以前按的會答不了，不影響
                pass
            text = tap.get("data") or ""
        else:
            text = (message.get("text") or "").strip()
            if time.time() - message.get("date", 0) > MAX_AGE:
                continue
        if not text:
            continue
        count += 1
        try:
            command = Command(run)
            changed = (command.tap(text) if tap else command.do(text, message.get("reply_to_message"))) or changed
        except Exception as e:
            reason = failure(e)
            log.warning("指令 %s 執行失敗：%s（%s）", kind(text, tap, message), reason, where(e))
            try:
                tg.send("⚠️ 這個指令執行失敗（%s），請稍後再試，或直接到 Notion 修改。" % html.escape(short(e)))
            except Exception:
                pass
    if count:
        run.state.data["talk"] = int(now())
    return changed, count


def forum_status(run):
    meter = run.state.data.get("turns", {}).get("web_month") or {}
    if "budget" not in meter:
        return "已設定金鑰"
    used, budget = meter.get("used", 0), meter["budget"]
    return "本月已用 %d／%d 次%s" % (used, budget, "，暫停到下個月" if used >= budget else "")


def kind(text, tap, message):
    """指令的種類，給執行紀錄用。不含關鍵字、網址等內容。"""
    if tap:
        return ":".join(text.split(":")[:2])
    asked = ((message.get("reply_to_message") or {}).get("text") or "").split("\n")[0]
    if asked in ASK and not text.startswith("/"):
        return "回覆 " + ASK[asked]
    text = KEYS.get(text, text)
    return text.split()[0][:20] if text.startswith("/") else "文字"


def failure(e):
    """失敗原因。Notion 只有錯誤代碼；Telegram 的說明不含訊息內容。"""
    return str(e)[:150] if type(e).__name__ == "ApiError" else type(e).__name__


def short(e):
    return " ".join(str(e).split()[:3]) if type(e).__name__ == "ApiError" else "程式錯誤"


def where(e):
    frames = traceback.extract_tb(e.__traceback__)[-3:]
    return " > ".join("%s:%d" % (os.path.basename(f.filename), f.lineno) for f in frames)


def setup(run):
    """第一次執行時，設定左下角選單和輸入框下方的按鈕。"""
    data = run.state.data
    try:
        if data.get("menu") != 3:
            run.tg.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in MENU])
            data["menu"] = 3
        if data.get("keyboard") != KEYBOARD_VERSION:
            run.tg.send("⌨️ 輸入框下方有按鈕：新增關鍵字、關鍵字清單、設定、說明。如果沒看到，點輸入框右邊的方塊圖示。\n\n"
                        "按下後第一次回覆最多約 5 分鐘；回覆之後的 10 分鐘內，接下來的步驟大多會馬上回應。", markup=KEYBOARD)
            data["keyboard"] = KEYBOARD_VERSION
    except Exception:
        pass


def buttons(items, per_row=2):
    """[(文字, 按下後的代號)] 排成每列 per_row 個的按鈕。"""
    rows = [[{"text": t, "callback_data": d} for t, d in items[i:i + per_row]] for i in range(0, len(items), per_row)]
    return {"inline_keyboard": rows}


class Command:
    def __init__(self, run):
        self.run, self.tg, self.notion = run, run.tg, run.notion

    def reply(self, text, markup=None):
        self.tg.send(text, markup=markup)

    def ask(self, prompt, example):
        """請使用者回覆一段文字。"""
        self.reply("%s\n%s" % (prompt, example), markup={"force_reply": True, "input_field_placeholder": example[:60]})
        return False

    def do(self, text, replied=None):
        asked = ((replied or {}).get("text") or "").split("\n")[0]
        if asked in ASK and not text.startswith("/"):    # 回覆機器人的提問
            text = "/%s %s" % (ASK[asked], text)
        text = KEYS.get(text, text)
        if not text.startswith("/"):                    # 隨手打的字不直接加，避免誤加
            words = re.sub(r"\s+", " ", text)[:100]
            self.reply("要新增這個關鍵字，請按下方的「➕ 新增關鍵字」，或傳：\n<code>/add %s</code>（點一下就能複製）"
                       % html.escape(words))
            return False
        head, _, args = text.partition(" ")
        name = head[1:].split("@")[0].lower()
        function = getattr(self, "do_" + name, None)
        if not function:
            self.reply("沒有這個指令，按「❓ 說明」看怎麼用。")
            return False
        return function(args.strip())

    def tap(self, data):
        """按鈕。代號都是「要變成什麼狀態」，連按兩次也不會變回去。"""
        kind, _, rest = data.partition(":")
        if kind == "go":                                 # 開啟另一個畫面或提問
            return self.do("/" + rest)
        if kind == "t":                                  # 關鍵字：t:pause:頁面、t:resume:頁面、t:del:頁面
            action, _, page = rest.partition(":")
            task = self.task(page)
            if not task:
                return False
            if action == "del":
                return self.delete(task)
            if action == "plat":
                return self.platform_menu(task)
            return self.set_on(task, action == "resume")
        if kind == "p":                                  # 平台：p:add:PTT:頁面、p:del:PTT:頁面
            action, platform, page = (rest.split(":", 2) + ["", ""])[:3]
            task = self.task(page)
            if not task or platform not in ALL_PLATFORMS:
                return False
            chosen = set(task["platforms"]) | {platform} if action == "add" else set(task["platforms"]) - {platform}
            return self.set_platforms(task, [p for p in ALL_PLATFORMS if p in chosen])
        if kind == "s":                                  # 設定：s:mute、s:unmute、s:title:on ...
            action, _, value = rest.partition(":")
            return self.do("/%s %s" % (action, value))
        if kind == "b":                                  # PTT 看板：b:del:看板
            return self.do("/boards " + rest.replace(":", " ", 1))
        if kind == "f":                                  # 媒體：f:on:頁面、f:off:頁面
            action, _, page = rest.partition(":")
            feed = next((f for f in self.run.feeds if f["page"] == page), None)
            if not feed:
                self.reply("找不到這個媒體，可能已經在 Notion 刪除了。")
                return False
            return self.set_feed(feed, action == "on")
        return False

    # ---- 關鍵字
    def task(self, page):
        task = next((t for t in self.notion.tasks(everything=True) if t["page"] == page), None)
        if not task:
            self.reply("找不到這個關鍵字，可能已經刪除了。按「📋 關鍵字清單」看最新的。")
        return task

    def do_add(self, text):
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            return self.ask("✏️ 請輸入要新增的關鍵字", "例如：台中捷運|中捷 -徵才")
        if len(text) > 100 or not Rule(text).groups:
            self.reply("關鍵字太長，或只有排除的詞。按「❓ 說明」看寫法。")
            return False
        tasks = self.notion.tasks(everything=True)
        for n, t in enumerate(tasks, 1):
            if norm(t["text"]) == norm(text):
                hint = "" if t["on"] else "目前是暫停的，可以在清單裡按「▶️ 恢復」。"
                self.reply("「%s」已經是第 %d 個關鍵字了。%s" % (html.escape(text), n, hint))
                return False
        self.notion.add_task(text, ALL_PLATFORMS)
        when = "下一輪（約 5 分鐘內）會開始找" if getattr(self.run, "lingering", False) else "這一輪就會開始找"
        self.reply("✅ 已加入「<b>%s</b>」，查%s。%s。" % (html.escape(text), "、".join(ALL_PLATFORMS), when))
        return True

    def pick(self, args):
        """依 /list 的編號找任務。"""
        tasks = self.notion.tasks(everything=True)
        number = re.match(r"\d+", args or "")
        if not number or not 1 <= int(number.group()) <= len(tasks):
            self.reply("請在指令後面加上清單裡的編號，例如 /del 2。")
            return None, None
        n = int(number.group())
        return n, tasks[n - 1]

    def do_list(self, args):
        tasks = self.notion.tasks(everything=True)
        if not tasks:
            self.reply("還沒有關鍵字，按下方的「➕ 新增關鍵字」開始。")
            return False
        for start in range(0, len(tasks), 10):           # 一則訊息放 10 個，按鈕才不會太擠
            lines, keys = [], []
            if start == 0:
                lines.append("<b>關鍵字（%d 個）</b>" % len(tasks))
            for n, t in enumerate(tasks[start:start + 10], start + 1):
                platforms = "、".join(p for p in ALL_PLATFORMS if p in t["platforms"]) or "未選平台"
                lines.append("%d. %s<b>%s</b>\n　%s" % (n, "" if t["on"] else "⏸ ", html.escape(t["text"]), platforms))
                keys += [("%d ▶️ 恢復" % n if not t["on"] else "%d ⏸ 暫停" % n,
                          "t:%s:%s" % ("resume" if not t["on"] else "pause", t["page"])),
                         ("%d 🧭 平台" % n, "t:plat:" + t["page"]), ("%d 🗑 刪除" % n, "t:del:" + t["page"])]
            self.reply("\n".join(lines), buttons(keys, 3))
        return False

    def delete(self, task):
        self.notion.trash(task["page"])
        self.reply("🗑 已刪除「%s」，在 Notion 垃圾桶可以還原。" % html.escape(task["text"]))
        return True

    def do_del(self, args):
        n, task = self.pick(args)
        return self.delete(task) if task else False

    def set_on(self, task, on):
        self.notion.update(task["page"], {"狀態": {"select": {"name": "啟用" if on else "暫停"}}})
        self.reply("%s「%s」" % ("▶️ 已恢復" if on else "⏸ 已暫停", html.escape(task["text"])))
        return True

    def do_pause(self, args):
        n, task = self.pick(args)
        return self.set_on(task, False) if task else False

    def do_resume(self, args):
        n, task = self.pick(args)
        return self.set_on(task, True) if task else False

    def platform_menu(self, task):
        keys = [("%s %s" % ("✅" if p in task["platforms"] else "⬜", p),
                 "p:%s:%s:%s" % ("del" if p in task["platforms"] else "add", p, task["page"])) for p in ALL_PLATFORMS]
        self.reply("「<b>%s</b>」要查哪些平台？點一下切換，可以連按好幾個。\n"
                   "機器人負責新聞、PTT、YouTube、論壇；Threads、Instagram、Facebook 是給 Muse 的。"
                   % html.escape(task["text"]), buttons(keys, 2))
        return False

    def set_platforms(self, task, chosen):
        self.notion.update(task["page"], {"平台": {"multi_select": [{"name": p} for p in chosen]}})
        self.reply("✅「%s」現在查：%s" % (html.escape(task["text"]), "、".join(chosen) or "沒有平台"))
        return True

    def do_platform(self, args):
        n, task = self.pick(args)
        if not task:
            return False
        names = {p.lower(): p for p in ALL_PLATFORMS}
        names.update({"yt": "YouTube", "ig": "Instagram", "fb": "Facebook", "news": "新聞"})
        wanted = re.split(r"[\s,，、]+", re.sub(r"^\d+", "", args).strip())
        chosen = [names.get(w.lower()) for w in wanted if w]
        if not chosen:
            return self.platform_menu(task)
        if None in chosen:
            self.reply("平台請從這些選：%s。例如 /platform %d 新聞 PTT" % ("、".join(ALL_PLATFORMS), n))
            return False
        return self.set_platforms(task, list(dict.fromkeys(chosen)))

    # ---- 推播設定
    def setting(self, name, value, message):
        self.notion.set_setting(self.run.setting_pages, name, value)
        self.run.settings[name] = value                  # 同一輪後面的指令要看到新值
        if name not in self.run.setting_pages:
            self.run.settings, self.run.setting_pages = self.notion.settings()
        self.reply(message)
        return True

    def switch(self, args, name, on_text, off_text):
        choice = args.lower()
        if choice not in ("on", "off", "開", "關"):
            now = "開" if self.run_yes(name) else "關"
            self.reply("目前：%s。用 on 或 off 切換。" % now)
            return False
        on = choice in ("on", "開")
        return self.setting(name, "是" if on else "否", on_text if on else off_text)

    def run_yes(self, name):
        return self.run.settings[name].strip().lower() in ("是", "yes", "on", "true", "1", "開")

    def do_mute(self, args):
        return self.setting("暫停推播", "是", "🔕 已暫停所有推播。仍會蒐集並存進 Notion，傳 /unmute 恢復。")

    def do_unmute(self, args):
        return self.setting("暫停推播", "否", "🔔 已恢復推播。暫停期間的內容已存在 Notion，不會補推。")

    def do_quiet(self, args):
        if not args:
            return self.ask("✏️ 請輸入靜音時段", "例如 23-7，代表晚上 11 點到早上 7 點不響鈴。輸入 off 取消。")
        if args.lower() in ("off", "關", "取消"):
            return self.setting("靜音時段", "", "🔔 已取消靜音時段。")
        match = re.fullmatch(r"(\d{1,2})\s*[-~～－]\s*(\d{1,2})", args)
        if not match or int(match.group(1)) > 23 or int(match.group(2)) > 24:
            now = self.run.settings["靜音時段"] or "沒有設定"
            self.reply("目前：%s。例如 /quiet 23-7 代表晚上 11 點到早上 7 點推播不響鈴。" % html.escape(now))
            return False
        value = "%d-%d" % (int(match.group(1)), int(match.group(2)))
        return self.setting("靜音時段", value, "🌙 %s 點之間的推播不會響鈴，內容照常送到。" % value)

    def do_title(self, args):
        return self.switch(args, "只推標題有關鍵字", "✅ 之後只推標題有關鍵字的，其餘只存進 Notion。",
                           "✅ 之後內文提到關鍵字的也會推播。")

    def do_same(self, args):
        return self.switch(args, "不同媒體同標題全部保留", "✅ 之後不同媒體的同標題會全部保留並推播。",
                           "✅ 之後同標題 7 天內只留第一家。")

    # ---- 來源
    def do_boards(self, args):
        current = [b for b in re.split(r"[\s,，、]+", self.run.settings["PTT 看板"]) if b]
        action, _, board = args.partition(" ")
        board = board.strip()
        if action == "add" and not board:
            return self.ask("✏️ 請輸入 PTT 看板的英文名稱", "例如 Stock，大小寫要和 PTT 一樣。")
        if action in ("add", "del") and re.fullmatch(r"[A-Za-z0-9_-]{2,20}", board):
            lower = [b.lower() for b in current]
            if action == "del":
                if board.lower() not in lower:
                    self.reply("清單裡沒有 %s。" % board)
                    return False
                current = [b for b in current if b.lower() != board.lower()]
            else:
                if board.lower() in lower:
                    self.reply("%s 已經在清單裡了。" % board)
                    return False
                try:
                    sources.ptt_page("/bbs/%s/index.html" % board, board)
                except SourceError:
                    self.reply("找不到 PTT 的 %s 板，請確認英文板名，大小寫要一樣。" % board)
                    return False
                current.append(board)
            return self.setting("PTT 看板", ", ".join(current), "✅ PTT 看板：%s" % ", ".join(current))
        keys = [("🗑 " + b, "b:del:" + b) for b in current] + [("➕ 新增看板", "go:boards add")]
        self.reply("<b>PTT 看板</b>\n%s\n\n點看板名稱就會移除。" % (", ".join(current) or "沒有"), buttons(keys, 2))
        return False

    def do_feeds(self, args):
        feeds = self.run.feeds
        action, _, rest = args.partition(" ")
        rest = rest.strip()
        if action == "add" and not rest:
            return self.ask("✏️ 請輸入媒體網站的網址", "例如 https://www.example.com.tw，首頁就可以。")
        if action == "add" and rest:
            try:
                name, url, count = sources.find_feed(rest)
            except SourceError as e:
                self.reply("❌ 這個網站找不到可用的 RSS 或新聞 sitemap（%s）。" % html.escape(str(e)))
                return False
            if any(f["url"] == url for f in feeds):
                self.reply("這個來源已經在清單裡了。")
                return False
            name = (name or sources.site_key(url))[:40]
            self.notion.add_feed(name, url)
            self.run.feeds = self.notion.feeds()
            self.reply("✅ 已加入「%s」，目前有 %d 則。" % (html.escape(name), count))
            return True
        if action in ("on", "off") and re.fullmatch(r"\d+", rest) and 1 <= int(rest) <= len(feeds):
            return self.set_feed(feeds[int(rest) - 1], action == "on")
        keys = [("%s %s" % ("✅" if f["on"] else "⏸", f["name"][:20]), "f:%s:%s" % ("off" if f["on"] else "on", f["page"]))
                for f in feeds] + [("➕ 新增媒體", "go:feeds add")]
        self.reply("<b>媒體來源（%d 個，啟用 %d 個）</b>\n✅ 是正在抓的，點一下停用；⏸ 是停用的，點一下恢復。\n"
                   "Google 和 Bing 新聞不在清單裡，一律會查。" % (len(feeds), sum(f["on"] for f in feeds)), buttons(keys, 2))
        return False

    def set_feed(self, feed, on):
        self.notion.update(feed["page"], {"狀態": {"select": {"name": "啟用" if on else "停用"}}})
        feed["on"] = on
        self.reply("%s「%s」" % ("▶️ 已恢復" if on else "⏸ 已停用", html.escape(feed["name"])))
        return True

    # ---- 其他
    def do_settings(self, args):
        run, s = self.run, self.run.settings
        last = run.state.data.get("last_run")
        fails = sorted(n for n, c in run.state.data.get("fails", {}).items() if c >= 2)
        muse = max((t["muse"] for t in self.notion.tasks(everything=True) if t["muse"]), default=None,
                   key=lambda x: sources.timestamp(x) or 0)
        lines = ["<b>目前設定</b>",
                 "推播：%s" % ("暫停中" if self.run_yes("暫停推播") else "開啟"),
                 "靜音時段：%s" % html.escape(s["靜音時段"] or "沒有"),
                 "只推標題有關鍵字：%s" % ("是" if self.run_yes("只推標題有關鍵字") else "否"),
                 "不同媒體同標題全部保留：%s" % ("是" if self.run_yes("不同媒體同標題全部保留") else "否"),
                 "PTT 看板：%s" % html.escape(s["PTT 看板"]),
                 "媒體來源：%d 個啟用" % sum(f["on"] for f in run.feeds),
                 "",
                 "<b>運作狀況</b>",
                 "上一輪：%s" % (sources.iso(last)[5:16].replace("T", " ") if last else "還沒有紀錄"),
                 "Muse 上次回報：%s" % (sources.iso(sources.timestamp(muse))[5:16].replace("T", " ") if sources.timestamp(muse) else "還沒有紀錄"),
                 "連續失敗的來源：%s" % (html.escape("、".join(fails)) or "無"),
                 "YouTube：%s" % ("已設定金鑰" if run.keys.get("youtube") else "沒有金鑰，未啟用"),
                 "論壇：%s" % (forum_status(run) if run.keys.get("web") else "沒有金鑰，未啟用")]
        mute, title, same = (self.run_yes(n) for n in ("暫停推播", "只推標題有關鍵字", "不同媒體同標題全部保留"))
        keys = [("🔔 恢復推播" if mute else "🔕 暫停推播", "s:unmute" if mute else "s:mute"),
                ("🌙 靜音時段：%s" % (s["靜音時段"] or "無"), "go:quiet"),
                ("🎯 只推標題符合：%s" % ("開" if title else "關"), "s:title:%s" % ("off" if title else "on")),
                ("📰 同標題全保留：%s" % ("開" if same else "關"), "s:same:%s" % ("off" if same else "on")),
                ("💬 PTT 看板", "go:boards"), ("🗞 媒體來源", "go:feeds")]
        self.reply("\n".join(lines) + "\n\n點按鈕切換，下一輪生效。", buttons(keys, 2))
        return False

    do_status = do_settings

    def do_help(self, args):
        self.reply(HELP)
        return False

    do_start = do_help
