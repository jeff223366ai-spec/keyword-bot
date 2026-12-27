"""Telegram 指令。每一輪開始時處理一次，所以回覆最多要等到下一輪（約 5 分鐘）。

設定都存在 Notion，所以在 Telegram 改、在 Notion 改、請 Duet 改，效果都一樣。
只接受 TELEGRAM_CHAT_ID 這個對話傳來的指令，其他人傳的一律不理。
"""
import html
import logging
import re
import time

import sources
from sources import Rule, SourceError, norm

log = logging.getLogger("yuqing-bot")

MAX_AGE = 30 * 60            # 超過 30 分鐘的舊訊息不處理，避免以前隨手傳的字被當成關鍵字
BOT_PLATFORMS = ["新聞", "PTT", "YouTube", "論壇"]
ALL_PLATFORMS = BOT_PLATFORMS + ["Threads", "Instagram", "Facebook"]
MENU = [("add", "新增關鍵字"), ("list", "關鍵字清單"), ("settings", "目前設定與運作狀況"), ("mute", "暫停所有推播"), ("unmute", "恢復推播"),
        ("quiet", "靜音時段"), ("title", "只推標題有關鍵字的"), ("same", "不同媒體同標題全部保留"),
        ("boards", "PTT 看板"), ("feeds", "媒體來源"), ("help", "使用說明")]

HELP = """<b>新增關鍵字</b>
<code>/add 台中 捷運</code>　兩個都要出現
<code>/add 台中捷運|中捷</code>　任一個出現
<code>/add 台中捷運 -徵才</code>　排除「徵才」

<b>關鍵字</b>
/list　清單與編號
/pause 2、/resume 2　暫停、恢復第 2 個
/del 2　刪除第 2 個
/platform 2 新聞 PTT　第 2 個只查這些平台（可選：新聞 PTT YouTube 論壇）

<b>推播</b>
/mute、/unmute　暫停、恢復所有推播（仍會存進 Notion）
/quiet 23-7　這段時間推播不響鈴（/quiet off 取消）
/title on　標題沒有關鍵字的只存 Notion、不推播（off 恢復）
/same on　不同媒體的同標題全部保留（off 只留第一家）

<b>來源</b>
/boards　PTT 看板（/boards add Stock、/boards del Stock）
/feeds　媒體來源（/feeds add 網址、/feeds off 3、/feeds on 3）

/settings　目前設定與運作狀況

指令在下一輪執行時處理，最多約 5 分鐘。
也可以直接在 Notion「輿情工作流」裡改，或請 Duet 改。"""


def handle(run):
    """處理還沒讀過的 Telegram 訊息。有改到設定就回傳 True。"""
    tg = run.tg
    try:
        updates = tg.call("getUpdates", timeout=0, allowed_updates=["message"])
    except Exception as e:                               # 讀不到指令不影響蒐集
        log.warning("讀取 Telegram 指令失敗：%s", type(e).__name__)
        return False
    if not updates:
        return False
    # 先確認收到，就算處理到一半出錯，同一個指令也不會每輪重跑
    tg.call("getUpdates", offset=updates[-1]["update_id"] + 1, timeout=0, limit=1)
    if run.state.data.get("menu") != 2:
        try:
            tg.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in MENU])
            run.state.data["menu"] = 2
        except Exception:
            pass
    changed, count = False, 0
    for update in updates:
        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        if str((message.get("chat") or {}).get("id")) != str(tg.chat) or not text:
            continue
        if time.time() - message.get("date", 0) > MAX_AGE:
            continue
        count += 1
        try:
            changed = Command(run).do(text) or changed
        except Exception as e:
            log.warning("一個指令執行失敗：%s", type(e).__name__)
            tg.send("⚠️ 這個指令執行失敗，請稍後再試，或直接到 Notion 修改。")
    log.info("處理 Telegram 指令：%d 則", count)
    return changed


class Command:
    def __init__(self, run):
        self.run, self.tg, self.notion = run, run.tg, run.notion

    def reply(self, text):
        self.tg.send(text)

    def do(self, text):
        if not text.startswith("/"):                    # 隨手打的字不直接加，避免誤加
            words = re.sub(r"\s+", " ", text)[:100]
            self.reply("要新增這個關鍵字，請傳：\n<code>/add %s</code>\n（點一下就能複製）\n其他指令請看 /help。"
                       % html.escape(words))
            return False
        head, _, args = text.partition(" ")
        name = head[1:].split("@")[0].lower()
        function = getattr(self, "do_" + name, None)
        if not function:
            self.reply("沒有這個指令，輸入 /help 看說明。")
            return False
        return function(args.strip())

    # ---- 關鍵字
    def do_add(self, text):
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            self.reply("請在 /add 後面加上關鍵字，例如 /add 台中捷運|中捷")
            return False
        if len(text) > 100 or not Rule(text).groups:
            self.reply("關鍵字太長，或只有排除的詞。輸入 /help 看寫法。")
            return False
        tasks = self.notion.tasks(everything=True)
        for n, t in enumerate(tasks, 1):
            if norm(t["text"]) == norm(text):
                hint = "" if t["on"] else "目前是暫停的，傳 /resume %d 恢復。" % n
                self.reply("「%s」已經是第 %d 個關鍵字了。%s" % (html.escape(text), n, hint))
                return False
        self.notion.add_task(text, BOT_PLATFORMS)
        self.reply("✅ 已加入第 %d 個關鍵字「<b>%s</b>」，查新聞、PTT、YouTube、論壇。這一輪就會開始找。\n"
                   "要刪除就傳 /del %d。" % (len(tasks) + 1, html.escape(text), len(tasks) + 1))
        return True

    def pick(self, args):
        """依 /list 的編號找任務。"""
        tasks = self.notion.tasks(everything=True)
        number = re.match(r"\d+", args or "")
        if not number or not 1 <= int(number.group()) <= len(tasks):
            self.reply("請在指令後面加上 /list 裡的編號，例如 /del 2。")
            return None, None
        n = int(number.group())
        return n, tasks[n - 1]

    def do_list(self, args):
        tasks = self.notion.tasks(everything=True)
        if not tasks:
            self.reply("還沒有關鍵字，直接傳文字就能新增。")
            return False
        lines = ["<b>關鍵字（%d 個）</b>" % len(tasks)]
        for n, t in enumerate(tasks, 1):
            platforms = "、".join(p for p in ALL_PLATFORMS if p in t["platforms"]) or "未選平台"
            lines.append("%d. %s<b>%s</b>\n　%s" % (n, "" if t["on"] else "⏸ ", html.escape(t["text"]), platforms))
        lines.append("\n/pause 編號、/resume 編號、/del 編號、/platform 編號 平台")
        self.send_long(lines)
        return False

    def do_del(self, args):
        n, task = self.pick(args)
        if task:
            self.notion.trash(task["page"])
            self.reply("🗑 已刪除「%s」，在 Notion 垃圾桶可以還原。其他關鍵字的編號會往前移。" % html.escape(task["text"]))
        return bool(task)

    def set_on(self, args, on):
        n, task = self.pick(args)
        if task:
            self.notion.update(task["page"], {"狀態": {"select": {"name": "啟用" if on else "暫停"}}})
            self.reply("%s「%s」" % ("▶️ 已恢復" if on else "⏸ 已暫停", html.escape(task["text"])))
        return bool(task)

    def do_pause(self, args):
        return self.set_on(args, False)

    def do_resume(self, args):
        return self.set_on(args, True)

    def do_platform(self, args):
        n, task = self.pick(args)
        if not task:
            return False
        names = {p.lower(): p for p in ALL_PLATFORMS}
        names.update({"yt": "YouTube", "ig": "Instagram", "fb": "Facebook", "news": "新聞"})
        wanted = re.split(r"[\s,，、]+", re.sub(r"^\d+", "", args).strip())
        chosen = [names.get(w.lower()) for w in wanted if w]
        if not chosen or None in chosen:
            self.reply("平台請從這些選：%s。例如 /platform %d 新聞 PTT" % ("、".join(ALL_PLATFORMS), n))
            return False
        self.notion.update(task["page"], {"平台": {"multi_select": [{"name": p} for p in dict.fromkeys(chosen)]}})
        self.reply("✅「%s」改查：%s" % (html.escape(task["text"]), "、".join(dict.fromkeys(chosen))))
        return True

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
        self.reply("<b>PTT 看板</b>\n%s\n\n新增：/boards add Stock\n移除：/boards del Stock" % (", ".join(current) or "沒有"))
        return False

    def do_feeds(self, args):
        feeds = self.run.feeds
        action, _, rest = args.partition(" ")
        rest = rest.strip()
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
            feed = feeds[int(rest) - 1]
            self.notion.update(feed["page"], {"狀態": {"select": {"name": "啟用" if action == "on" else "停用"}}})
            feed["on"] = action == "on"
            self.reply("%s「%s」" % ("▶️ 已恢復" if action == "on" else "⏸ 已停用", html.escape(feed["name"])))
            return True
        lines = ["<b>媒體來源（%d 個）</b>" % len(feeds)]
        lines += ["%d. %s%s" % (n, "" if f["on"] else "⏸ ", html.escape(f["name"])) for n, f in enumerate(feeds, 1)]
        lines.append("\n新增：/feeds add 網站網址\n停用：/feeds off 編號　恢復：/feeds on 編號\n"
                     "Google 和 Bing 新聞不在清單裡，一律會查。")
        self.send_long(lines)
        return False

    # ---- 其他
    def do_settings(self, args):
        run, s = self.run, self.run.settings
        last = run.state.data.get("last_run")
        fails = sorted(n for n, c in run.state.data.get("fails", {}).items() if c >= 2)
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
                 "連續失敗的來源：%s" % (html.escape("、".join(fails)) or "無"),
                 "YouTube：%s" % ("已設定金鑰" if run.keys.get("youtube") else "沒有金鑰，未啟用"),
                 "論壇：%s" % ("已設定金鑰" if run.keys.get("web") else "沒有金鑰，未啟用")]
        self.reply("\n".join(lines))
        return False

    do_status = do_settings

    def do_help(self, args):
        self.reply(HELP)
        return False

    do_start = do_help

    def send_long(self, lines):
        while lines:
            size = len(lines)
            while size > 1 and len("\n".join(lines[:size])) > 3800:
                size -= 1
            self.reply("\n".join(lines[:size]))
            lines = lines[size:]
