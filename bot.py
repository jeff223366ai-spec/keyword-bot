"""輿情機器人：讀 Notion 的任務，蒐集新內容，推到 Telegram 並寫進 Notion。

    python3 bot.py run        跑一輪（GitHub Actions 定時執行的就是這個）
    python3 bot.py check      測試每個來源抓不抓得到，不需要金鑰
    python3 bot.py chatid     請機器人把 Chat ID 回給傳過訊息的人
    python3 bot.py discover   盤點還有哪些台灣媒體可以訂閱，不需要金鑰

執行紀錄是公開的，所以只寫來源名稱和數量，不寫關鍵字、標題或網址。
"""
import datetime as dt
import hashlib
import hmac
import html
import json
import logging
import os
import re
import socket
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import commands
import sources
from sources import DAY, MAX_AGE, Rule, SourceError, norm, title_key

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(HERE, "state", "state.json"))
TELEGRAM = os.environ.get("TELEGRAM_API", "https://api.telegram.org")
NOTION = os.environ.get("NOTION_API", "https://api.notion.com")
NOTION_VERSION = "2026-03-11"

PREVIEW_COUNT = 3            # 新關鍵字第一次執行，只推最新幾則，其餘直接存進 Notion
FAIL_ROUNDS = 8              # 來源連續失敗幾輪才通知（約 40 分鐘）
MAX_PUSH = 30                # 每個關鍵字每輪最多推幾則，其餘直接存進 Notion
PER_MESSAGE = 8
GOOGLE_WAIT = 2 * 3600       # Google 轉址還原不了時，最多等幾秒再改存轉址
TITLE_DAYS = 7               # 幾天內的同標題視為重複
# 有免費額度的來源：每天最多幾次、兩次至少間隔幾秒
# 間隔比 15、45 分鐘略短，是因為排程每次開始的時間會差幾秒
QUOTA = {"youtube": (95, 885),           # YouTube 搜尋每天 100 次，約每 15 分鐘一次
         "web": (30, 47 * 60)}           # Tavily 每月 1,000 次，約每 48 分鐘一次，一個月最多約 930 次
TAVILY_BUDGET = 950          # Tavily 免費額度每月 1 日重置；當月用到這裡就暫停論壇搜尋，下個月自動恢復
# Notion「機器人設定」資料庫沒有這一列時用的預設值。在 Telegram 或 Notion 都能改
SETTINGS = {"暫停推播": "否", "靜音時段": "", "只推標題有關鍵字": "否", "不同媒體同標題全部保留": "是",
            "PTT 看板": "Gossiping, HatePolitics, TaichungBun, Lifeismoney"}
PLATFORM = {"rss": "新聞", "news": "新聞", "ptt": "PTT", "youtube": "YouTube", "web": "論壇"}
ICONS = {"新聞": "🗞", "PTT": "💬", "YouTube": "🎬", "論壇": "🌐"}
MUSE_ICONS = {"Threads": "🧵", "Instagram": "📷", "Facebook": "👥"}   # 由 Muse 寫進 Notion，機器人只負責推播

log = logging.getLogger("yuqing-bot")


class Stop(Exception):
    """設定有問題，這一輪不能繼續。訊息會出現在公開紀錄裡。"""


# ---------------------------------------------------------------- Notion 與 Telegram

class ApiError(Exception):
    def __init__(self, service, code, detail="", retry_after=0):
        super().__init__("%s 回應 %s %s" % (service, code or "連線失敗", detail))
        self.code, self.retry_after = code, retry_after


def call(service, method, url, body, headers):
    request = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None,
                                     dict({"Content-Type": "application/json"}, **headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as e:
        try:
            info = json.loads(e.read().decode())
        except ValueError:
            info = {}
        wait = (info.get("parameters") or {}).get("retry_after") or (e.headers or {}).get("Retry-After") or 0
        # Notion 只留錯誤代碼：完整訊息可能帶有關鍵字或標題
        detail = info.get("code") if service == "Notion" else info.get("description")
        raise ApiError(service, e.code, detail or "", int(wait) if str(wait).isdigit() else 0) from None
    except (urllib.error.URLError, socket.timeout, OSError, ValueError):
        raise ApiError(service, 0) from None


class Telegram:
    def __init__(self, token, chat):
        self.base, self.chat, self.messages = "%s/bot%s/" % (TELEGRAM, token), chat, 0
        self.quiet = False                               # 靜音時段：照推，但不響鈴

    def call(self, method, **params):
        for attempt in range(4):
            try:
                return call("Telegram", "POST", self.base + method, params, {})["result"]
            except ApiError as e:
                # 連線中斷時不知道有沒有送出，只有明確被拒絕才重試，避免重複推播
                if e.code != 429 or attempt == 3:
                    raise
                time.sleep(min(e.retry_after + 1, 60))

    def send(self, text, preview=False, markup=None):
        params = {"chat_id": self.chat, "text": text, "parse_mode": "HTML", "disable_notification": self.quiet,
                  "link_preview_options": {"is_disabled": not preview}}
        if markup:
            params["reply_markup"] = markup
        try:
            self.call("sendMessage", **params)
        except ApiError as e:
            if e.code != 400:
                raise
            params.pop("parse_mode")                     # 格式被拒絕就改送純文字
            params["text"] = html.unescape(re.sub(r"</?(b|i|a)\b[^>]*>", "", text))
            self.call("sendMessage", **params)
        self.messages += 1


class Notion:
    GAP = 0.35                                           # 官方上限平均每秒 3 次

    def __init__(self, token, ids):
        self.headers = {"Authorization": "Bearer " + token, "Notion-Version": NOTION_VERSION}
        self.ids, self.last = ids, 0

    def call(self, method, path, body):
        for attempt in range(5):
            time.sleep(max(0, self.last + self.GAP - time.time()))
            try:
                return call("Notion", method, NOTION + "/v1/" + path, body, self.headers)
            except ApiError as e:
                # 建立頁面時如果是斷線，可能其實已經建好，所以不重試（下一輪會先比對再補寫）
                unsure = path == "pages" and e.code in (0, 500, 502, 504)
                if attempt == 4 or unsure or e.code not in (0, 409, 429, 500, 502, 503, 504, 529):
                    raise
                time.sleep(min(e.retry_after or 2 ** attempt, 60))
            finally:
                self.last = time.time()

    def query(self, source, filters=None):
        cursor = None
        while True:
            body = {"page_size": 100, "sorts": [{"timestamp": "created_time", "direction": "ascending"}]}
            if filters:
                body["filter"] = filters
            if cursor:
                body["start_cursor"] = cursor
            got = self.call("POST", "data_sources/%s/query" % self.ids[source], body)
            yield from got["results"]
            cursor = got.get("next_cursor")
            if not got.get("has_more") or not cursor:
                return

    def tasks(self, everything=False):
        """啟用中的任務。everything=True 時連暫停的也列出，順序固定（建立時間），給 /list 編號用。"""
        tasks = []
        for page in self.query("tasks", None if everything else {"property": "狀態", "select": {"equals": "啟用"}}):
            props = page["properties"]
            tasks.append({"page": page["id"], "text": plain(props["關鍵字"]).strip(),
                          "on": (props["狀態"]["select"] or {}).get("name") == "啟用",
                          "platforms": {o["name"] for o in props["平台"]["multi_select"]},
                          "new": not props["機器人最後執行"]["date"],
                          "muse": ((props.get("Muse最後執行") or {}).get("date") or {}).get("start")})
        return tasks

    def add_task(self, text, platforms):
        self.call("POST", "pages", {"parent": {"type": "data_source_id", "data_source_id": self.ids["tasks"]},
                                    "properties": {"關鍵字": {"title": rich(text)}, "狀態": {"select": {"name": "啟用"}},
                                                   "平台": {"multi_select": [{"name": p} for p in platforms]},
                                                   "備註": {"rich_text": rich("從 Telegram 新增")}}})

    def update(self, page, props):
        self.call("PATCH", "pages/" + page, {"properties": props})

    def trash(self, page):
        self.call("PATCH", "pages/" + page, {"in_trash": True})

    def settings(self):
        """回傳 ({設定名稱: 值}, {設定名稱: 頁面編號})。資料庫沒有的設定用預設值。"""
        values, pages = dict(SETTINGS), {}
        for page in self.query("settings"):
            props = page["properties"]
            name = plain(props["設定"]).strip()
            if name in SETTINGS:
                values[name], pages[name] = plain(props["值"]).strip(), page["id"]
        return values, pages

    def set_setting(self, pages, name, value):
        if name in pages:
            self.update(pages[name], {"值": {"rich_text": rich(value)}})
        else:
            self.call("POST", "pages", {"parent": {"type": "data_source_id", "data_source_id": self.ids["settings"]},
                                        "properties": {"設定": {"title": rich(name)}, "值": {"rich_text": rich(value)}}})

    def feeds(self):
        feeds = []
        for page in self.query("feeds"):
            props = page["properties"]
            feeds.append({"page": page["id"], "name": plain(props["名稱"]).strip(), "url": props["網址"]["url"] or "",
                          "on": (props["狀態"]["select"] or {}).get("name") == "啟用"})
        return [f for f in feeds if f["url"]]

    def add_feed(self, name, url):
        self.call("POST", "pages", {"parent": {"type": "data_source_id", "data_source_id": self.ids["feeds"]},
                                    "properties": {"名稱": {"title": rich(name)}, "網址": {"url": url},
                                                   "狀態": {"select": {"name": "啟用"}}}})

    def recent_posts(self):
        since = dt.datetime.fromtimestamp(time.time() - (TITLE_DAYS + 1) * DAY, dt.timezone.utc).isoformat()
        return [self.post(p) for p in self.query("posts", {"timestamp": "created_time",
                                                           "created_time": {"on_or_after": since}})]

    def posts_with(self, urls):
        """直接用網址查，不管多久以前。"""
        found = []
        for start in range(0, len(urls), 50):
            either = [{"property": "原文連結", "url": {"equals": u}} for u in urls[start:start + 50]]
            found += [self.post(p) for p in self.query("posts", {"or": either})]
        return found

    @staticmethod
    def post(page):
        props = page["properties"]
        return {"url": props["原文連結"]["url"] or "", "title": plain(props["標題"]),
                "platform": (props["平台"]["select"] or {}).get("name", ""), "media": plain(props["媒體或作者"]),
                "by": (props["由誰蒐集"]["select"] or {}).get("name", ""), "keyword": plain(props["關鍵字"]).strip(),
                "published": (props["發布時間"]["date"] or {}).get("start"),
                "likes": props["讚數"]["number"], "comments": props["留言數"]["number"]}

    def add_post(self, i):
        text = rich
        props = {"標題": {"title": text(i["title"])}, "原文連結": {"url": i["url"]},
                 "平台": {"select": {"name": i["platform"]}}, "媒體或作者": {"rich_text": text(i["author"])},
                 "蒐集時間": {"date": {"start": sources.iso(time.time())}},
                 "關鍵字": {"rich_text": text("、".join(i["keywords"]))}, "由誰蒐集": {"select": {"name": "機器人"}}}
        if i["published"]:                               # 查不到就不填，讚數與留言數同理
            props["發布時間"] = {"date": {"start": i["published"]}}
        self.call("POST", "pages", {"parent": {"type": "data_source_id", "data_source_id": self.ids["posts"]},
                                    "properties": props})

    def stamp(self, task):
        self.call("PATCH", "pages/" + task["page"],
                  {"properties": {"機器人最後執行": {"date": {"start": sources.iso(time.time())}}}})


def rich(value):
    return [{"text": {"content": value[:1900]}}]


def plain(prop):
    return "".join(t.get("plain_text", "") for t in prop[prop["type"]])


# ---------------------------------------------------------------- 狀態與去重

class State:
    """跨執行的小抄，存在 GitHub Actions 快取。內容全部用金鑰雜湊過，看不出網址和關鍵字。

    遺失也沒關係：去重以 Notion 為準，這裡只負責省查詢次數，以及記住「推播成功但還沒寫進 Notion」的項目。
    """

    def __init__(self, path, secret):
        self.path, self.secret = path, secret.encode()
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        for key in ("done", "pushed", "keywords", "turns", "fails", "seen", "hush"):
            self.data.setdefault(key, {})

    def code(self, text):
        return hmac.new(self.secret, text.encode(), hashlib.sha256).hexdigest()[:24]

    def has(self, table, text):
        return self.code(text) in self.data[table]

    def mark(self, table, text):
        self.data[table][self.code(text)] = int(time.time())

    def drop(self, table, text):
        self.data[table].pop(self.code(text), None)

    def save(self):
        for table in ("done", "pushed", "seen", "hush"):
            self.data[table] = {k: t for k, t in self.data[table].items() if t > time.time() - 10 * DAY}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.data, f)
        os.replace(self.path + ".tmp", self.path)


def url_key(url):
    """比對用的網址：忽略 http/https、www、手機版、結尾斜線與來源標記。"""
    parts = urllib.parse.urlsplit(sources.clean_url(url))
    host = re.sub(r"^(www|m)\.", "", parts.netloc.lower())
    query = urllib.parse.parse_qsl(parts.query)
    story = re.search(r"/story/\d+/(\d+)/?$", parts.path)
    if host == "udn.com" and story:                      # 聯合的同一篇會放在好幾個專區，文章編號相同
        return "udn.com/story/" + story.group(1)
    if host.endswith("udn.com"):
        query = [(k, v) for k, v in query if k != "from"]
    if host.endswith("chinatimes.com"):
        query = []
    if host == "news.google.com":
        query = []
    return host + urllib.parse.unquote(parts.path).rstrip("/") + "?" + urllib.parse.urlencode(sorted(query))


def media_key(name):
    return re.sub(r"(新聞網|新聞|網|地方)$", "", re.sub(r"\s", "", norm(name)))


class Known:
    """已經收過的內容。"""

    def __init__(self, keep_same_title):
        self.keep, self.urls, self.titles = keep_same_title, set(), {}

    def add(self, url, title, platform, media):
        self.urls.add(url_key(url))
        self.titles.setdefault((platform, title_key(title)), []).append(self.owner(url, platform, media))

    @staticmethod
    def owner(url, platform, media):
        if platform != "新聞":
            return {url_key(url)}
        site = sources.site_key(url)
        return {media_key(media)} | ({site} if site != "news.google.com" else set())

    def has(self, i):
        if url_key(i["url"]) in self.urls:
            return True
        same = self.titles.get((i["platform"], title_key(i["title"])))
        if not same or not title_key(i["title"]):
            return False
        # 開關打開時，只有同一家媒體的同標題才算重複
        return not self.keep or any(self.owner(i["url"], i["platform"], i["author"]) & s for s in same)


# ---------------------------------------------------------------- 一輪執行

class Run:
    def __init__(self, telegram, notion, state, keys):
        self.tg, self.notion, self.state, self.keys = telegram, notion, state, keys
        self.settings, self.setting_pages, self.feeds, self.known = dict(SETTINGS), {}, [], Known(False)
        self.ok, self.failed, self.skipped = [], {}, []
        self.pushed = self.written = self.unwritten = self.undecoded = self.waiting = self.muse = 0

    def attempt(self, name, function, *args):
        """執行一個來源，失敗回傳 None。"""
        try:
            got = function(*args)
        except SourceError as e:
            self.failed[name] = str(e)
        except Exception as e:                           # 內容可能帶有關鍵字，只記類型
            self.failed[name] = "程式錯誤 " + type(e).__name__
        else:
            self.ok.append(name)
            return got

    # ---- 蒐集
    def collect(self, tasks):
        """回傳 {任務編號: [文章]}。直接來源排在前面，優先採用媒體的原始網址。"""
        found = {n: [] for n in range(len(tasks))}

        def add(n, items, first=False):
            for i in items or []:
                found[n].append(dict(i, platform=PLATFORM[i["kind"]], preview=first))

        wants = lambda platform: [(n, t) for n, t in enumerate(tasks) if platform in t["platforms"]]
        news = wants("新聞")
        if news:
            feeds = [(f["name"], f["url"]) for f in self.feeds if f["on"]]
            with ThreadPoolExecutor(sources.WORKERS) as pool:
                results = list(pool.map(lambda f: self.attempt("RSS " + f[0], sources.rss_feed, *f), feeds))
            entries = [i for got in results for i in got or []]
            for n, t in news:
                rule = t["rule"]
                add(n, [i for i in entries if rule.wants(i) or (
                    i.get("alert") and rule.matches(i["alert"]) and not rule.excluded(i["in_text"]))])
            for name, function in (("Bing 新聞", sources.bing_news), ("Google 新聞", sources.google_news)):
                for n, t in news:
                    # 搜尋引擎比對的是全文，所以標題沒有關鍵字也收，只排除不要的詞
                    add(n, [i for i in self.attempt(name, function, t["rule"]) or []
                            if not t["rule"].excluded(i["in_text"])])
        for board in boards(self.settings):
            for n, t in wants("PTT"):
                add(n, self.attempt("PTT " + board, sources.ptt_search, t["rule"], board))
                if "PTT " + board in self.failed:        # 這個板連不上，其他關鍵字就不用再試
                    break
        for source, name, function in (("youtube", "YouTube", sources.youtube_search),
                                       ("web", "論壇（Tavily）", sources.forum_search)):
            chosen = wants(PLATFORM[source])
            if chosen and not self.keys.get(source):
                self.skipped.append(name)
            elif chosen:
                if source == "web" and not self.web_budget():
                    continue
                turn = self.my_turn(source, [t for _, t in chosen])
                if turn:
                    task, first = turn
                    if source == "web":
                        self.state.data["turns"]["web_month"]["used"] += 1
                    got = self.attempt(name, function, task["rule"], self.keys[source])
                    add(tasks.index(task), got, first)
                    if got is not None:
                        self.state.mark("keywords", source + ":" + norm(task["text"]))
        return found

    def web_budget(self):
        """Tavily 這個月的額度還夠不夠。自己記每次搜尋，每天再跟 Tavily 對一次實際用量（含手動檢查用掉的）。"""
        meter = self.state.data["turns"].setdefault("web_month", {})
        now = dt.datetime.fromtimestamp(time.time(), dt.timezone.utc)
        month, today = now.strftime("%Y-%m"), now.strftime("%Y-%m-%d")
        if meter.get("month") != month:                  # 每月 1 日重置
            meter.clear()
            meter.update(month=month, used=0)
        meter["budget"] = TAVILY_BUDGET
        if meter.get("synced") != today and now.day > 1:  # 1 日 Tavily 可能還沒重置，先不對帳
            meter["synced"] = today
            used = sources.tavily_usage(self.keys["web"])
            if used is not None:
                meter["used"] = max(meter["used"], used)
            log.info("Tavily 本月用量對帳：%s", "查不到，先用自己的計數" if used is None else "已用 %d 次" % used)
        if meter["used"] < TAVILY_BUDGET:
            return True
        if not meter.get("told"):
            meter["told"] = True
            self.tg.send("⏸ 論壇搜尋這個月已用掉 %d 次 Tavily 免費額度，先暫停，避免超過上限。下個月 1 日會自動恢復。"
                         % meter["used"])
        log.info("論壇搜尋本月額度已用到 %d 次，暫停到下個月", meter["used"])
        return False

    def my_turn(self, source, tasks):
        """額度有限的來源每輪查一個關鍵字，最久沒查的優先。回傳 (任務, 是不是第一次查)。"""
        per_day, gap = QUOTA[source]
        today = dt.datetime.fromtimestamp(time.time(), dt.timezone.utc).strftime("%Y-%m-%d")
        turn = self.state.data["turns"].setdefault(source, {})
        if turn.get("day") != today:
            turn.update(day=today, count=0)
        if turn["count"] >= per_day or time.time() - turn.get("last", 0) < gap:
            return None
        turn.update(count=turn["count"] + 1, last=time.time())
        done = self.state.data["keywords"]
        when = lambda t: done.get(self.state.code(source + ":" + norm(t["text"])), 0)
        task = min(tasks, key=when)
        return task, not when(task)

    # ---- 去重
    def pick(self, tasks, found):
        """合併各關鍵字的結果，留下沒收過的。"""
        picked = {}
        for n, items in found.items():
            for i in items:
                if i["when"] and i["when"] < time.time() - MAX_AGE:
                    continue
                key = url_key(i["url"])
                if self.state.has("done", key):
                    continue
                if key in picked:
                    if tasks[n]["text"] not in picked[key]["keywords"]:
                        picked[key]["keywords"].append(tasks[n]["text"])
                    continue
                i.update(task=n, keywords=[tasks[n]["text"]], aliases=[key])
                picked[key] = i
        fresh = self.unique(picked.values())

        # Google 轉址一次還原太多會被限流。還原不了的先等下一輪，最多等 GOOGLE_WAIT 秒，之後才用轉址存
        redirects = sorted([i["url"] for i in fresh if sources.google_id(i["url"])],
                           key=lambda u: next(i["when"] or 0 for i in fresh if i["url"] == u), reverse=True)
        solved = sources.decode_google(redirects) if redirects else {}
        waiting, now = [], time.time()
        for i in fresh:
            google = "google:" + url_key(i["url"])
            # 新關鍵字補抓時等待的項目，之後還原了也不推播，避免第二輪才大量推播
            i["hush"] = self.state.has("hush", google)
            if i["url"] in solved:
                i["url"] = solved[i["url"]]
                i["aliases"].append(url_key(i["url"]))
            elif sources.google_id(i["url"]):
                seen = self.state.data["seen"].setdefault(self.state.code("google:" + url_key(i["url"])), int(now))
                if now - seen < GOOGLE_WAIT:
                    waiting.append(i)
                    if tasks[i["task"]]["new"] or i["preview"]:
                        self.state.mark("hush", google)
        self.undecoded, self.waiting = len(redirects) - len(solved) - len(waiting), len(waiting)
        fresh = [i for i in fresh if i not in waiting and not self.state.has("done", url_key(i["url"]))]
        for p in self.notion.posts_with([i["url"] for i in fresh]) if fresh else []:
            self.known.add(p["url"], p["title"], p["platform"], p["media"])
        return self.unique(fresh)

    def unique(self, items):
        """去掉收過的，以及這一輪裡彼此重複的。"""
        batch, kept = Known(self.known.keep), []
        for i in items:
            if self.known.has(i):
                self.finish(i)
                continue
            if batch.has(i):
                twin = next((k for k in kept if self.same(k, i)), None)
                if twin:                                 # 同一篇被兩個關鍵字找到，關鍵字合併
                    twin["keywords"] += [k for k in i["keywords"] if k not in twin["keywords"]]
                    twin["aliases"] += i["aliases"]
                continue
            batch.add(i["url"], i["title"], i["platform"], i["author"])
            kept.append(i)
        return kept

    @staticmethod
    def same(a, b):
        return url_key(a["url"]) == url_key(b["url"]) or (
            a["platform"] == b["platform"] and title_key(a["title"]) == title_key(b["title"]))

    def finish(self, i):
        for key in i["aliases"]:
            self.state.mark("done", key)
            self.state.drop("pushed", key)

    # ---- 推播與寫入
    def deliver(self, task, items):
        """先推播，成功後立刻寫進 Notion。推播失敗的不寫，下一輪會整批重來。"""
        items = sorted(items, key=lambda i: i["when"] or time.time(), reverse=True)
        already = [i for i in items if any(self.state.has("pushed", k) for k in i["aliases"])]
        items = [i for i in items if i not in already]
        quiet = [i for i in items if i.get("hush")]      # 只存 Notion、不推播的
        items = [i for i in items if not i.get("hush")]
        if yes(self.settings["暫停推播"]):
            items, quiet = [], items
        elif yes(self.settings["只推標題有關鍵字"]):
            quiet = [i for i in items if not task["rule"].wants(i, strict=True)]
            items = [i for i in items if i not in quiet]
        preview = [i for i in items if task["new"] or i["preview"]]
        normal = [i for i in items if i not in preview]
        groups = [(True, preview[:PREVIEW_COUNT], preview[PREVIEW_COUNT:]), (False, normal[:MAX_PUSH], normal[MAX_PUSH:])]
        for first, loud, silent in groups:
            for start in range(0, len(loud), PER_MESSAGE):
                part = loud[start:start + PER_MESSAGE]
                last = start + PER_MESSAGE >= len(loud)
                self.push(task, part, first, len(silent) if last else 0)
            for i in silent:
                self.write(i)
        for i in already + quiet:
            self.write(i)
        if task["new"] and not items and not already and not quiet and not yes(self.settings["暫停推播"]):
            self.tg.send("🔎 <b>%s</b>\n開始監測，目前 48 小時內沒有新內容，之後一出現就會通知。" % html.escape(task["text"]))

    def push(self, task, part, first, more):
        text = digest(task["text"], part, first, more)
        if len(text) > 4000 and len(part) > 1:           # Telegram 單則上限 4096 字
            half = len(part) // 2
            self.push(task, part[:half], first, 0)
            return self.push(task, part[half:], first, more)
        self.tg.send(text, preview=len(part) == 1)
        self.pushed += len(part)
        for i in part:
            for key in i["aliases"]:
                self.state.mark("pushed", key)
        self.state.save()
        for i in part:
            self.write(i)

    def relay(self, posts, fresh_state):
        """把 Muse 寫進 Notion 的新貼文推到 Telegram。已經在 Notion 了，所以不用再寫。"""
        groups, batch = {}, set()
        for p in posts:
            key = url_key(p["url"])
            if p["by"] != "Muse" or not p["url"] or not p["title"] or key in batch or self.state.has("done", key):
                continue
            batch.add(key)
            when = sources.timestamp(p["published"])
            item = {"url": p["url"], "title": p["title"], "platform": p["platform"], "author": p["media"], "when": when,
                    # 只有日期的照原樣，有時間的換成台北時間
                    "published": sources.iso(when) if when else p["published"],
                    "likes": p["likes"], "comments": p["comments"], "aliases": [key], "saved": True}
            rules = [Rule(k) for k in p["keyword"].split("、")]
            silent = (fresh_state or self.state.has("pushed", key)     # 小抄遺失時不知道推過哪些，寧可不重推
                      or yes(self.settings["暫停推播"])
                      or yes(self.settings["只推標題有關鍵字"]) and not any(r.matches(norm(p["title"])) for r in rules))
            if silent:
                self.finish(item)
            else:
                groups.setdefault(p["keyword"] or "Muse", []).append(item)
        for keyword, items in groups.items():
            items.sort(key=lambda i: i["when"] or time.time(), reverse=True)
            loud, rest = items[:MAX_PUSH], items[MAX_PUSH:]
            for start in range(0, len(loud), PER_MESSAGE):
                last = start + PER_MESSAGE >= len(loud)
                self.push({"text": keyword}, loud[start:start + PER_MESSAGE], False, len(rest) if last else 0)
            self.muse += len(loud)
            for i in rest:
                self.finish(i)

    def write(self, i):
        if i.get("saved"):
            return self.finish(i)
        try:
            self.notion.add_post(i)
        except ApiError as e:
            self.unwritten += 1
            for key in i["aliases"]:                     # 不管有沒有推過，下一輪都只補寫、不推播
                self.state.mark("pushed", key)
            log.warning("一則寫入 Notion 失敗，下一輪補寫：%s", e)
        else:
            self.written += 1
            self.finish(i)
        self.state.save()

    def health(self):
        """來源連續失敗 FAIL_ROUNDS 輪時通知一次，恢復時再通知一次。"""
        fails, notices = self.state.data["fails"], []
        for name, error in self.failed.items():
            fails[name] = fails.get(name, 0) + 1
            if fails[name] == FAIL_ROUNDS:
                notices.append("⚠️ %s：%s" % (name, error))
        for name in set(self.ok) - set(self.failed):
            if fails.pop(name, 0) >= FAIL_ROUNDS:
                notices.append("✅ %s 恢復正常" % name)
        if notices:
            self.tg.send(html.escape("來源狀態變化\n" + "\n".join(notices)))

    def load_settings(self):
        self.settings, self.setting_pages = self.notion.settings()
        self.feeds = self.notion.feeds()
        self.known = Known(yes(self.settings["不同媒體同標題全部保留"]))
        self.tg.quiet = is_quiet(self.settings["靜音時段"])

    def go(self):
        self.load_settings()
        if commands.handle(self):                        # 先處理 Telegram 指令，設定改了就重讀
            self.load_settings()
        fresh_state = "last_run" not in self.state.data
        self.state.data["last_run"] = int(time.time())
        posts = list(self.notion.recent_posts())
        self.relay(posts, fresh_state)                   # 就算只勾 Threads、IG、FB，或來源都抓不到，Muse 的也要推
        tasks = []
        for number, task in enumerate(self.notion.tasks(), 1):
            task["rule"] = Rule(task["text"])
            task["platforms"] = (task["platforms"] or set(ICONS)) & set(ICONS)
            if not task["rule"].groups:
                log.warning("第 %d 個任務的關鍵字是空的或只有排除詞，略過", number)
            elif task["platforms"]:                      # 只勾 Threads、IG、FB 的不歸機器人管
                # 改過關鍵字的舊任務也當成新任務，避免一次大量推播
                known = self.state.data["keywords"]
                task["new"] = task["new"] or bool(known) and not self.state.has("keywords", norm(task["text"]))
                tasks.append(task)
        log.info("啟用中的任務：%d 個", len(tasks))
        if not tasks:
            return
        for p in posts:
            self.known.add(p["url"], p["title"], p["platform"], p["media"])
        found = self.collect(tasks)
        if not self.ok:
            raise Stop("這一輪所有來源都抓取失敗：" + "；".join("%s %s" % f for f in self.failed.items()))
        fresh = self.pick(tasks, found)
        for n, task in enumerate(tasks):
            self.deliver(task, [i for i in fresh if i["task"] == n])
            self.notion.stamp(task)
            self.state.mark("keywords", norm(task["text"]))
        self.health()

    def report(self):
        lines = ["Telegram 推播：%d 則內容（%d 則訊息）" % (self.pushed, self.tg.messages),
                 "Notion 寫入：%d 則，失敗 %d 則" % (self.written, self.unwritten),
                 "其中由 Muse 蒐集：%d 則" % self.muse,
                 "Google 轉址還原不了、直接存轉址：%d 則" % self.undecoded,
                 "Google 轉址等下一輪再還原：%d 則" % self.waiting,
                 "成功的來源：%d 個" % len(set(self.ok) - set(self.failed)),
                 "失敗的來源：" + ("；".join("%s（%s）" % f for f in self.failed.items()) or "無"),
                 "沒有金鑰而略過：" + ("、".join(self.skipped) or "無")]
        summary(lines)


def yes(value):
    return (value or "").strip().lower() in ("是", "yes", "on", "true", "1", "開")


def boards(settings):
    return [b for b in re.split(r"[\s,，、]+", settings["PTT 看板"]) if b]


def is_quiet(text, now=None):
    """靜音時段，例如 23-7。格式不對就當成沒設定。"""
    match = re.fullmatch(r"\s*(\d{1,2})\s*[-~～－]\s*(\d{1,2})\s*", text or "")
    if not match:
        return False
    start, end = int(match.group(1)) % 24, int(match.group(2)) % 24
    hour = (now or dt.datetime.now(sources.TW)).hour
    return start <= hour < end if start < end else (start != end and (hour >= start or hour < end))


def digest(keyword, items, first, more):
    lines = [("🔎 <b>%s</b>｜目前最新內容，之後有新的才通知" if first else "🔔 <b>%s</b>") % html.escape(keyword)]
    for i in items:
        published = i["published"] or ""
        when = "・%s/%s %s" % (published[5:7], published[8:10], published[11:16]) if published else ""
        url = html.escape(i["url"])
        # 短網址直接列出方便複製轉貼；很長的做成連結
        link = url if len(i["url"]) <= 160 else '<a href="%s">🔗 開啟原文</a>' % url
        if len(i["url"]) > 1500:
            link = "（網址過長，請到 Notion 開啟）"
        counts = "".join("・%s %d" % (name, i[k]) for name, k in (("讚", "likes"), ("留言", "comments")) if i.get(k))
        lines.append("%s <b>%s</b>\n<i>%s%s%s</i>\n%s" % (
            ICONS.get(i["platform"]) or MUSE_ICONS.get(i["platform"], "📌"), html.escape(i["title"][:150]),
            html.escape(i["author"][:40]), when.rstrip(), counts, link))
    if more:
        lines.append("另有 %d 則已直接存進 Notion，不逐則通知。" % more)
    return "\n\n".join(lines)


def summary(lines):
    for line in lines:
        log.info(line)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("\n".join("- " + line for line in lines) + "\n")


# ---------------------------------------------------------------- 指令

def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def connect(need_telegram=True):
    names = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "NOTION_TOKEN") if need_telegram else ("NOTION_TOKEN",)
    secrets = {name: os.environ.get(name, "").strip() for name in names}
    missing = [name for name, value in secrets.items() if not value]
    if missing:
        raise Stop("GitHub Secrets 還沒設定：" + "、".join(missing))
    telegram = None
    if need_telegram:
        telegram = Telegram(secrets["TELEGRAM_BOT_TOKEN"], secrets["TELEGRAM_CHAT_ID"])
        try:
            telegram.call("getChat", chat_id=telegram.chat)
        except ApiError as e:
            hint = {401: "TELEGRAM_BOT_TOKEN 不正確", 404: "TELEGRAM_BOT_TOKEN 不正確",
                    400: "TELEGRAM_CHAT_ID 不正確，或還沒在 Telegram 對機器人按「開始」"}.get(e.code)
            raise Stop(hint or str(e))
    return telegram, Notion(secrets["NOTION_TOKEN"], load_config()["notion"]), secrets["NOTION_TOKEN"]


def notion_hint(e):
    hint = {("Notion", 401): "NOTION_TOKEN 不正確",
            ("Notion", 404): "Notion 整合還沒有「輿情工作流」頁面的權限"}.get((str(e).split()[0], e.code))
    return Stop(hint or str(e))


def run():
    telegram, notion, secret = connect()
    state = State(STATE_FILE, secret)
    keys = {"youtube": os.environ.get("YOUTUBE_API_KEY", "").strip(), "web": os.environ.get("TAVILY_API_KEY", "").strip()}
    job = Run(telegram, notion, state, keys)
    try:
        job.go()
        commands.linger(job)                             # 有人正在操作 Telegram 時，多聽幾分鐘再結束
    except ApiError as e:
        raise notion_hint(e)
    finally:
        state.save()
        job.report()
    if job.unwritten:
        raise Stop("有 %d 則沒有寫進 Notion，下一輪會補寫" % job.unwritten)


def check():
    _, notion, _ = connect(need_telegram=False)
    try:
        settings, feeds = notion.settings()[0], notion.feeds()
    except ApiError as e:
        raise notion_hint(e)
    rule = Rule("台灣")
    jobs = [("Bing 新聞", sources.bing_news, rule), ("Google 新聞", sources.google_news, rule)]
    jobs += [("PTT " + b, sources.ptt_search, rule, b) for b in boards(settings)]
    jobs += [("RSS " + f["name"], sources.rss_feed, f["name"], f["url"]) for f in feeds if f["on"]]
    for name, function, key in (("YouTube", sources.youtube_search, "YOUTUBE_API_KEY"),
                                ("論壇（Tavily）", sources.forum_search, "TAVILY_API_KEY")):
        if os.environ.get(key, "").strip():
            jobs.append((name, function, rule, os.environ[key].strip()))

    def test(job):
        try:
            got = job[1](*job[2:])
        except SourceError as e:
            return "失敗 %s：%s" % (job[0], e)
        except Exception as e:
            return "失敗 %s：程式錯誤 %s" % (job[0], type(e).__name__)
        extra = ""
        if job[0] == "Google 新聞" and got:
            sample = [i["url"] for i in got[:3]]
            extra = "，轉址還原 %d/%d" % (len(sources.decode_google(sample)), len(sample))
        return "OK   %s：%d 則%s" % (job[0], len(got), extra)
    with ThreadPoolExecutor(sources.WORKERS) as pool:
        lines = list(pool.map(test, jobs))
    if os.environ.get("TAVILY_API_KEY", "").strip():
        used = sources.tavily_usage(os.environ["TAVILY_API_KEY"].strip())
        lines.append("Tavily 本月已用：%s 次（上限 %d 次後暫停論壇搜尋）" % ("查不到" if used is None else used, TAVILY_BUDGET))
    summary(lines)


def discover():
    _, notion, _ = connect(need_telegram=False)
    try:
        feeds = [[f["name"], f["url"]] for f in notion.feeds()]
    except ApiError as e:
        raise notion_hint(e)
    found = sources.discover(feeds, log.info)
    summary(["可以加進 Notion「媒體來源」的媒體：%d 家" % len(found)] + [json.dumps(f, ensure_ascii=False) for f in found])


def chatid():
    """請機器人把 Chat ID 直接回給傳過訊息的人。編號只出現在 Telegram，不會出現在公開紀錄。"""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise Stop("GitHub Secrets 還沒設定：TELEGRAM_BOT_TOKEN")
    try:
        updates = Telegram(token, "").call("getUpdates", allowed_updates=["message"])
        chats = {u["message"]["chat"]["id"] for u in updates if "message" in u}
        for chat in chats:
            Telegram(token, chat).send("這個對話的 Chat ID：<code>%d</code>\n請存進 GitHub Secrets 的 TELEGRAM_CHAT_ID。" % chat)
    except ApiError as e:
        raise Stop(str(e))
    current = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    summary(["已把 Chat ID 回給 %d 個對話" % len(chats),
             "目前的 TELEGRAM_CHAT_ID：" + ("相符" if current in map(str, chats) else "不相符"),
             "填成機器人自己的編號：" + ("是" if current and current == token.split(":")[0] else "不是"),
             "格式是純數字：" + ("是" if re.fullmatch(r"-?\d+", current) else "不是")])


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    commands = {"run": run, "check": check, "discover": discover, "chatid": chatid}
    name = sys.argv[1] if len(sys.argv) > 1 else "run"
    if name not in commands:
        sys.exit(__doc__)
    try:
        commands[name]()
    except Stop as e:
        print("::error::%s" % e)
        sys.exit(1)
    except Exception as e:                               # 不印出錯誤內容，裡面可能有關鍵字
        frames = " > ".join("%s:%d" % (os.path.basename(f.filename), f.lineno) for f in traceback.extract_tb(e.__traceback__))
        print("::error::未預期的錯誤 %s（%s）" % (type(e).__name__, frames))
        sys.exit(1)


if __name__ == "__main__":
    main()
