"""模擬測試：假的網站、Telegram 和 Notion，不會連到外面。執行：python3 -m unittest discover tests"""
import email.utils
import io
import json
import logging
import os
import sys
import tempfile
import time
import unittest
import urllib.parse
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot
import commands
import sources

KEYWORD = "立委補選"


def rss(entries):
    return ("<rss><channel><title>t</title>%s</channel></rss>" % "".join(
        "<item><title>%s</title><link>%s</link>%s%s</item>" % (
            t, u.replace("&", "&amp;"), "<pubDate>%s</pubDate>" % email.utils.formatdate(time.time() - age) if age is not None else "",
            "<source url='x'>%s</source>" % s if s else "") for t, u, age, s in entries)).encode()


class World:
    """假的外部世界。"""

    def __init__(self):
        self.tasks = [{"text": KEYWORD, "platforms": ["新聞", "PTT", "Threads"], "last": None}]
        self.rows, self.messages, self.stamps = [], [], 0
        self.settings = {"PTT 看板": "Gossiping"}
        self.feeds = [{"name": "甲報", "url": "https://a.tw/rss", "on": True}]
        self.updates, self.said, self.markups, self.keyboards = [], [], [], []
        self.later, self.waited, self.polls = [], 0, 0  # 機器人等待時才陸續送來的操作；假時鐘往前走的秒數
        self.feed, self.google, self.ptt = [], [], []
        self.fail, self.decode_works = set(), True
        self.stale = False                               # Notion 還查不到剛寫入的資料
        self.telegram_down = self.notion_write_down = False
        self.tavily_used, self.tavily_calls = None, 0

    def fetch(self, url, data=None, headers=None, timeout=25):
        for name in self.fail:
            if name in url:
                raise sources.SourceError("網站回應 HTTP 403", 403)
        if url.startswith(sources.GOOGLE_DECODE):
            calls = json.loads(urllib.parse.parse_qs(data.decode())["f.req"][0])[0]
            rows = [["wrb.fr", "Fbv4je", json.dumps(["garturlres", "https://real.tw/" + json.loads(c[1])[2], 1]),
                     None, None, None, c[3]] for c in calls]
            return (")]}'\n\n" + json.dumps(rows)).encode(), url
        if url.startswith(sources.GOOGLE_ARTICLE):
            if not self.decode_works:
                raise sources.SourceError("網站回應 HTTP 429", 429)
            return b'<c-wiz><div jscontroller="a" data-n-a-sg="sig" data-n-a-ts="123">', url
        if url.startswith(sources.GOOGLE):
            return rss(self.google), url
        if url.startswith(sources.BING):
            return rss([]), url
        if url.startswith(sources.TAVILY_USAGE):
            if self.tavily_used is None:
                raise sources.SourceError("網站回應 HTTP 500", 500)
            return json.dumps({"account": {"plan_usage": self.tavily_used}, "key": {"usage": 1}}).encode(), url
        if url.startswith(sources.TAVILY):
            self.tavily_calls += 1
            return json.dumps({"results": []}).encode(), url
        if url.startswith(sources.PTT):
            if "/search" in url and not self.ptt:
                raise sources.SourceError("網站回應 HTTP 404", 404)
            blocks = "".join('<div class="r-ent"><div class="title">\n<a href="/bbs/G/M.%d.A.1.html">%s</a></div>'
                             '<div class="author">someone</div></div>' % (time.time() - age, t) for t, age in self.ptt)
            return ('<div class="r-list-container">%s</div>' % blocks).encode(), url
        return rss(self.feed), url

    def tap(self, data, chat=1):
        self.updates.append({"update_id": len(self.said) + 100, "callback_query": {
            "id": "q", "data": data, "message": {"chat": {"id": chat}, "date": 0, "text": "舊訊息"}}})
        self.said.append(data)

    def reply_to(self, asked, text):
        self.say(text)
        self.updates[-1]["message"]["reply_to_message"] = {"text": asked}

    def buttons(self, n):
        return {b["text"]: b["callback_data"] for row in self.markups[n]["inline_keyboard"] for b in row}

    def say(self, text, age=0, chat=1):
        self.updates.append({"update_id": len(self.said) + 100, "message": {
            "chat": {"id": chat}, "date": int(time.time() - age), "text": text}})
        self.said.append(text)

    def call(self, service, method, url, body, headers):
        if service == "Telegram":
            name = url.rsplit("/", 1)[1]
            if name in ("getChat", "setMyCommands", "answerCallbackQuery"):
                return {"result": True}
            if name == "getUpdates":
                if "offset" in body:                     # 確認收到，之後不再回傳
                    self.updates = [u for u in self.updates if u.get("update_id", 0) >= body["offset"]]
                    return {"result": []}
                if body.get("timeout"):                  # 長時間等待：有人操作就馬上回，沒有就讓時間過去
                    self.polls += 1
                    if not self.updates and self.later:
                        self.later.pop(0)()
                    if not self.updates:
                        self.waited += body["timeout"]
                return {"result": list(self.updates)}
            if self.telegram_down:
                raise bot.ApiError("Telegram", 502)
            if "keyboard" in body.get("reply_markup", {}):  # 輸入框下方的按鈕，另外記
                self.keyboards.append(body["reply_markup"])
                return {"result": {}}
            self.messages.append(body["text"])
            self.markups.append(body.get("reply_markup"))
            return {"result": {}}
        text = lambda kind, value: {"type": kind, kind: [{"plain_text": x["text"]["content"]} for x in value[kind]]}
        if method == "PATCH":
            page, props = url.rsplit("/", 1)[1], body.get("properties", {})
            kind, key = page[0], page[1:]
            if kind == "t":
                task = self.tasks[int(key)]
                if body.get("in_trash"):
                    task["gone"] = True
                if "機器人最後執行" in props:
                    self.stamps += 1
                    task["last"] = props["機器人最後執行"]["date"]
                if "狀態" in props:
                    task["on"] = props["狀態"]["select"]["name"] == "啟用"
                if "平台" in props:
                    task["platforms"] = [o["name"] for o in props["平台"]["multi_select"]]
            elif kind == "s":
                self.settings[key] = props["值"]["rich_text"][0]["text"]["content"] if props["值"]["rich_text"] else ""
            else:
                self.feeds[int(key)]["on"] = props["狀態"]["select"]["name"] == "啟用"
            return {}
        if url.endswith("/pages"):
            where, props = body["parent"]["data_source_id"], body["properties"]
            first = lambda name, kind: props[name][kind][0]["text"]["content"]
            if where == "tasks":
                self.tasks.append({"text": first("關鍵字", "title"), "last": None,
                                   "platforms": [o["name"] for o in props["平台"]["multi_select"]]})
            elif where == "settings":
                self.settings[first("設定", "title")] = first("值", "rich_text")
            elif where == "feeds":
                self.feeds.append({"name": first("名稱", "title"), "url": props["網址"]["url"], "on": True})
            elif self.notion_write_down:
                raise bot.ApiError("Notion", 400, "validation_error")
            else:
                self.rows.append(props)
            return {}
        title = lambda value: {"type": "title", "title": [{"plain_text": value}]}
        words = lambda value: {"type": "rich_text", "rich_text": [{"plain_text": value}]}
        select = lambda on: {"select": {"name": "啟用" if on else "暫停"}}
        if "/tasks/" in url:
            only_on = bool(body.get("filter"))
            return {"has_more": False, "results": [{"id": "t%d" % n, "properties": {
                "關鍵字": title(t["text"]), "狀態": select(t.get("on", True)),
                "平台": {"multi_select": [{"name": p} for p in t["platforms"]]},
                "機器人最後執行": {"date": t["last"]}}} for n, t in enumerate(self.tasks)
                if not t.get("gone") and (t.get("on", True) or not only_on)]}
        if "/settings/" in url:
            return {"has_more": False, "results": [{"id": "s" + k, "properties": {"設定": title(k), "值": words(v)}}
                                                   for k, v in self.settings.items()]}
        if "/feeds/" in url:
            return {"has_more": False, "results": [{"id": "f%d" % n, "properties": {
                "名稱": title(f["name"]), "網址": {"url": f["url"]}, "狀態": select(f["on"])}}
                for n, f in enumerate(self.feeds)]}
        wanted = [f["url"]["equals"] for f in body["filter"].get("or", [])]
        return {"has_more": False, "results": [{"properties": {
            "原文連結": r["原文連結"], "標題": text("title", r["標題"]), "平台": r["平台"],
            "媒體或作者": text("rich_text", r["媒體或作者"]), "關鍵字": text("rich_text", r["關鍵字"]),
            "由誰蒐集": r["由誰蒐集"], "發布時間": r.get("發布時間", {"date": None}),
            "讚數": r.get("讚數", {"number": None}), "留言數": r.get("留言數", {"number": None})}} for r in self.rows
            if not self.stale and (not wanted or r["原文連結"]["url"] in wanted)]}

    def muse(self, n, title=None, **extra):
        """Muse 直接寫進 Notion 的一列。"""
        rich = lambda value: [{"text": {"content": value}}]
        self.rows.append(dict({
            "標題": {"title": rich(title or "%s貼文%d" % (KEYWORD, n))}, "平台": {"select": {"name": "Threads"}},
            "原文連結": {"url": "https://www.threads.com/@a/post/%d" % n}, "媒體或作者": {"rich_text": rich("@a")},
            "關鍵字": {"rich_text": rich(KEYWORD)}, "由誰蒐集": {"select": {"name": "Muse"}}}, **extra))

    def row_urls(self):
        return [r["原文連結"]["url"] for r in self.rows]


class BotTest(unittest.TestCase):
    def setUp(self):
        self.world, folder = World(), tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = os.path.join(folder.name, "s", "state.json")
        self.config = {"notion": {k: k for k in ("tasks", "posts", "settings", "feeds")}}
        env = {"TELEGRAM_BOT_TOKEN": "TTOKEN", "TELEGRAM_CHAT_ID": "1", "NOTION_TOKEN": "NTOKEN"}
        for patch in (mock.patch.object(sources, "fetch", self.world.fetch), mock.patch.object(bot, "call", self.world.call),
                      mock.patch.object(bot, "STATE_FILE", self.state), mock.patch.object(bot.Notion, "GAP", 0),
                      mock.patch.object(bot, "load_config", lambda: self.config), mock.patch.dict(os.environ, env),
                      mock.patch.object(sys, "argv", ["bot.py", "run"]),
                      mock.patch.object(commands, "now", lambda: time.time() + self.world.waited)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_bot(self, code=0):
        out, root = io.StringIO(), logging.getLogger()
        root.handlers.clear()
        with redirect_stdout(out):
            try:
                bot.main()
                got = 0
            except SystemExit as e:
                got = e.code
        self.assertEqual(got, code, out.getvalue())
        self.log = out.getvalue()
        for secret in (KEYWORD, "TTOKEN", "NTOKEN", "a.tw/", "real.tw"):
            self.assertNotIn(secret, self.log)           # 公開紀錄不能有關鍵字、金鑰、網址
        if os.path.exists(self.state):
            with open(self.state) as f:
                saved = f.read()
            for secret in (KEYWORD, json.dumps(KEYWORD)[1:-1], "a.tw", "TOKEN"):
                self.assertNotIn(secret, saved)

    def news(self, count, start=0, age=60):
        return [("%s第%d則" % (KEYWORD, n), "https://a.tw/%d" % n, age + n, "") for n in range(start, start + count)]

    def warm(self):
        """先跑過一輪，之後就不是首次啟用。"""
        self.run_bot()
        self.world.messages.clear()

    def test_first_run_pushes_three_and_saves_all(self):
        self.world.feed = self.news(20)
        self.run_bot()
        self.assertEqual(len(self.world.rows), 20)
        self.assertEqual(len(self.world.messages), 1)
        self.assertEqual(self.world.messages[0].count("https://a.tw/"), 3)
        self.assertIn("另有 17 則", self.world.messages[0])
        self.run_bot()
        self.assertEqual((len(self.world.rows), len(self.world.messages)), (20, 1))
        self.assertEqual(self.world.stamps, 2)           # 沒有新項目也要回填

    def test_new_items_pushed_once(self):
        self.warm()
        self.world.feed = self.news(12)
        self.run_bot()
        self.run_bot()
        self.assertEqual("".join(self.world.messages).count("https://a.tw/"), 12)
        self.assertEqual(len(self.world.rows), 12)

    def test_flood_is_capped(self):
        self.warm()
        self.world.feed = self.news(50)
        self.run_bot()
        self.assertEqual("".join(self.world.messages).count("https://a.tw/"), 30)
        self.assertEqual(len(self.world.rows), 50)

    def test_row_contents(self):
        self.world.feed = [("%s A" % KEYWORD, "https://a.tw/1?utm_source=x", 60, ""), ("%s B" % KEYWORD, "https://a.tw/2", None, "")]
        self.world.ptt = [("[新聞] %s" % KEYWORD, 100)]
        self.run_bot()
        rows = {r["標題"]["title"][0]["text"]["content"]: r for r in self.world.rows}
        dated, undated, ptt = rows[KEYWORD + " A"], rows[KEYWORD + " B"], rows["[新聞] " + KEYWORD]
        self.assertEqual(dated["原文連結"]["url"], "https://a.tw/1")
        self.assertTrue(dated["發布時間"]["date"]["start"].endswith("+08:00"))
        self.assertNotIn("發布時間", undated)
        self.assertEqual(ptt["平台"]["select"]["name"], "PTT")
        self.assertIn("someone", ptt["媒體或作者"]["rich_text"][0]["text"]["content"])
        for row in self.world.rows:
            self.assertFalse({"讚數", "留言數", "事件", "立場", "判斷依據"} & set(row))
            self.assertEqual(row["由誰蒐集"]["select"]["name"], "機器人")

    def test_old_items_ignored(self):
        self.world.feed = self.news(2, age=49 * 3600)
        self.run_bot()
        self.assertEqual(self.world.rows, [])

    def test_google_links_restored(self):
        link = "https://news.google.com/rss/articles/%s?oc=5"
        self.world.google = [("%s %s - 乙報" % (KEYWORD, x), link % x, 60, "乙報") for x in "AB"]
        self.run_bot()
        self.assertEqual(sorted(self.world.row_urls()), ["https://real.tw/A", "https://real.tw/B"])
        self.world.decode_works = False                  # 已經處理過的不用再還原，也不會重推
        self.run_bot()
        self.assertEqual(len(self.world.rows), 2)

    def test_google_decode_failure_waits_then_keeps_redirect(self):
        self.world.decode_works = False
        self.world.google = [(KEYWORD + " - 乙報", "https://news.google.com/rss/articles/A?oc=5", 60, "乙報")]
        self.run_bot()
        self.assertEqual(self.world.rows, [])           # 先等下一輪
        self.assertIn("等下一輪再還原：1", self.log)
        with mock.patch.object(bot, "GOOGLE_WAIT", 0):
            self.run_bot()
        self.assertEqual(self.world.row_urls(), ["https://news.google.com/rss/articles/A?oc=5"])
        self.world.decode_works = True
        self.run_bot()                                   # 存過了就不再處理
        self.assertEqual(len(self.world.rows), 1)

    def test_new_keyword_backlog_is_not_pushed_later(self):
        self.world.decode_works = False
        self.world.google = [(KEYWORD + "%d - 乙報" % n, "https://news.google.com/rss/articles/A%d?oc=5" % n, 60, "乙報")
                             for n in range(10)]
        self.run_bot()
        self.world.decode_works = True
        self.run_bot()
        self.assertEqual(len(self.world.rows), 10)
        self.assertEqual("".join(self.world.messages).count("real.tw"), 0)

    def test_google_decode_recovers_next_run(self):
        self.world.decode_works = False
        self.world.google = [(KEYWORD + " - 乙報", "https://news.google.com/rss/articles/A?oc=5", 60, "乙報")]
        self.run_bot()
        self.world.decode_works = True
        self.run_bot()
        self.assertEqual(self.world.row_urls(), ["https://real.tw/A"])

    def test_same_title_switch(self):
        same = [(KEYWORD, "https://a.tw/1", 60, ""), (KEYWORD, "https://a.tw/other", 70, "")]
        other = [(KEYWORD + " - 乙報", "https://news.google.com/rss/articles/A?oc=5", 60, "乙報")]
        for keep, expected in ((False, 1), (True, 2)):
            with self.subTest(keep=keep):
                self.world.rows.clear()
                if os.path.exists(self.state):
                    os.remove(self.state)
                self.world.settings["不同媒體同標題全部保留"] = "是" if keep else "否"
                self.world.feed, self.world.google = same, other
                self.run_bot()
                self.assertEqual(len(self.world.rows), expected)
                self.run_bot()
                self.assertEqual(len(self.world.rows), expected)

    def test_dedupes_against_notion_without_state(self):
        self.world.feed = self.news(3)
        self.run_bot()
        os.remove(self.state)
        self.world.messages.clear()
        self.run_bot()
        self.assertEqual((len(self.world.rows), self.world.messages), (3, []))

    def test_next_run_does_not_repeat_even_if_notion_lags(self):
        self.warm()
        self.world.feed, self.world.stale = self.news(5), True
        for _ in range(3):
            self.run_bot()
        self.assertEqual((len(self.world.rows), len(self.world.messages)), (5, 1))

    def test_free_quota_with_five_minute_schedule(self):
        job = bot.Run(None, None, bot.State(self.state, "k"), {})
        start = 1800000000
        for source, window, limit in (("youtube", 1, 100), ("web", 31, bot.TAVILY_BUDGET)):
            used = []
            for tick in range(40 * 288):
                now = start + tick * 300 + tick * 7 % 20         # 每次開始的時間差幾秒
                with mock.patch.object(bot.time, "time", lambda: now):
                    if job.my_turn(source, [{"text": "a"}]):
                        used.append(now)
            most = max(sum(t <= u < t + window * 86400 for u in used) for t in used[::7])
            self.assertLessEqual(most, limit)
            self.assertGreater(most, limit * 0.8)                # 也不能浪費太多

    def test_forum_pauses_near_monthly_limit(self):
        now = bot.dt.datetime.now(bot.dt.timezone.utc)
        os.makedirs(os.path.dirname(self.state))
        with open(self.state, "w") as f:                 # 這個月已經用了 949 次，今天也對過帳
            json.dump({"turns": {"web_month": {"month": now.strftime("%Y-%m"), "used": 949,
                                               "synced": now.strftime("%Y-%m-%d")}}}, f)
        self.world.tasks[0]["platforms"].append("論壇")
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": "VKEY"}):
            for _ in range(3):
                self.run_bot()
                with open(self.state) as f:              # 讓間隔限制不擋住下一輪
                    data = json.load(f)
                data["turns"]["web"]["last"] = 0
                with open(self.state, "w") as f:
                    json.dump(data, f)
        self.assertEqual(self.world.tavily_calls, 1)     # 用到 950 次就停
        notices = [m for m in self.world.messages if "⏸ 論壇搜尋" in m]
        self.assertEqual(len(notices), 1)                # 只通知一次
        self.assertIn("950", notices[0])
        self.world.say("/settings")
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": "VKEY"}):
            self.run_bot()
        self.assertIn("論壇：本月已用 950／950 次，暫停到下個月", self.world.messages[-1])

    def test_forum_budget_follows_tavily_and_resets_monthly(self):
        tg = mock.Mock()
        job = bot.Run(tg, None, bot.State(self.state, "k"), {"web": "VKEY"})
        at = lambda *d: bot.dt.datetime(*d, tzinfo=bot.dt.timezone.utc).timestamp()
        with mock.patch.object(sources, "tavily_usage", return_value=960) as usage:
            with mock.patch.object(bot.time, "time", lambda: at(2027, 1, 15, 12)):
                self.assertFalse(job.web_budget())       # Tavily 說已經用了 960 次（含手動檢查）
                self.assertFalse(job.web_budget())
            self.assertEqual((tg.send.call_count, usage.call_count), (1, 1))  # 通知一次，一天只對帳一次
            with mock.patch.object(bot.time, "time", lambda: at(2027, 2, 1, 0, 30)):
                self.assertTrue(job.web_budget())        # 新的月份重新計算；1 日 Tavily 可能還沒重置，先不對帳
            self.assertEqual(usage.call_count, 1)
            usage.return_value = 3
            with mock.patch.object(bot.time, "time", lambda: at(2027, 2, 2, 0, 30)):
                self.assertTrue(job.web_budget())
        usage_meter = job.state.data["turns"]["web_month"]
        self.assertEqual((usage_meter["month"], usage_meter["used"]), ("2027-02", 3))

    def test_deleted_row_does_not_come_back(self):
        self.world.feed = self.news(3)
        self.run_bot()
        self.world.rows.pop()
        self.run_bot()
        self.assertEqual(len(self.world.rows), 2)

    def test_telegram_down_retries_next_run(self):
        self.warm()
        self.world.feed, self.world.telegram_down = self.news(3), True
        self.run_bot(code=1)
        self.assertEqual(self.world.rows, [])
        self.world.telegram_down = False
        self.run_bot()
        self.assertEqual((len(self.world.rows), len(self.world.messages)), (3, 1))

    def test_notion_down_is_written_later_without_pushing_again(self):
        self.warm()
        self.world.feed, self.world.notion_write_down = self.news(3), True
        self.run_bot(code=1)
        self.world.notion_write_down = False
        self.run_bot()
        self.assertEqual((len(self.world.rows), len(self.world.messages)), (3, 1))

    def test_two_keywords_share_one_row(self):
        self.world.tasks.append({"text": "補選|選舉 -徵才", "platforms": [], "last": None})
        self.world.feed = self.news(1) + [("補選徵才", "https://a.tw/x", 60, "")]
        self.run_bot()
        self.assertEqual(len(self.world.rows), 1)
        self.assertEqual(self.world.rows[0]["關鍵字"]["rich_text"][0]["text"]["content"], KEYWORD + "、補選|選舉 -徵才")

    def test_changed_keyword_counts_as_new(self):
        self.warm()
        self.world.tasks[0]["text"], self.world.feed = "第", self.news(20)
        self.run_bot()
        self.assertEqual("".join(self.world.messages).count("https://a.tw/"), 3)

    def test_other_platforms_not_touched(self):
        self.world.tasks[0]["platforms"] = ["Threads", "Instagram"]
        self.run_bot()
        self.assertEqual((self.world.stamps, self.world.messages), (0, []))

    def test_failed_source_reported_once(self):
        self.world.fail = {"ptt.cc"}
        for _ in range(bot.FAIL_ROUNDS + 1):
            self.run_bot()
        self.assertIn("PTT Gossiping（網站回應 HTTP 403）", self.log)
        self.assertEqual(sum("PTT Gossiping" in m for m in self.world.messages), 1)
        self.world.fail = set()
        self.run_bot()
        self.assertIn("恢復正常", self.world.messages[-1])

    def test_all_sources_down_fails_and_does_not_stamp(self):
        self.world.fail = {"http"}
        self.run_bot(code=1)
        self.assertEqual(self.world.stamps, 0)

    def test_missing_secret(self):
        with mock.patch.dict(os.environ, {"NOTION_TOKEN": ""}):
            self.run_bot(code=1)
        self.assertIn("NOTION_TOKEN", self.log)

    def test_chatid_is_sent_privately(self):
        self.world.say("hi", chat=987654)
        self.world.say("hi", chat=987654)
        with mock.patch.object(sys, "argv", ["bot.py", "chatid"]):
            self.run_bot()
        self.assertEqual(len(self.world.messages), 1)
        self.assertIn("987654", self.world.messages[0])
        self.assertNotIn("987654", self.log)

    def test_add_keyword_from_telegram_and_scan_same_run(self):
        self.warm()
        self.world.feed = [("台中捷運延伸", "https://a.tw/9", 60, "")]
        self.world.say("/add 台中捷運|中捷")
        self.run_bot()
        self.assertEqual([t["text"] for t in self.world.tasks], [KEYWORD, "台中捷運|中捷"])
        self.assertIn("已加入「<b>台中捷運|中捷</b>」", self.world.messages[0])
        self.assertTrue({"新聞", "Threads", "Instagram", "Facebook"} <= set(self.world.tasks[1]["platforms"]))
        self.assertIn("https://a.tw/9", self.world.messages[1])
        self.assertNotIn("台中捷運", self.log)
        self.world.messages.clear()
        self.run_bot()                                   # 同一則指令不會處理兩次
        self.assertEqual((len(self.world.tasks), self.world.messages), (2, []))

    def test_ignores_strangers_and_old_messages(self):
        self.world.say("陌生人的字", chat=999)
        self.world.say("很久以前的字", age=3600)
        self.run_bot()
        self.assertEqual(len(self.world.tasks), 1)

    def test_keyword_commands(self):
        self.world.tasks.append({"text": "乙", "platforms": ["新聞"], "last": None})
        for text in ("/list", "/pause 2", "/platform 1 新聞 ptt", "/del 9", "/del 2", "/add 立委補選", "/nope", "完成"):
            self.world.say(text)
        self.run_bot()
        listing, paused, platform, bad, deleted, dup, unknown, hint = self.world.messages[:8]
        self.assertIn("2. <b>乙</b>", listing)
        self.assertIn("已暫停", paused)
        self.assertEqual(self.world.tasks[0]["platforms"], ["新聞", "PTT"])
        self.assertIn("編號", bad)
        self.assertTrue(self.world.tasks[1]["gone"])
        self.assertIn("已經是第 1 個", dup)
        self.assertIn("沒有這個指令", unknown)
        self.assertIn("/add 完成", hint)
        self.assertEqual(len(self.world.tasks), 2)          # 隨手打的字不會被加進去

    def test_settings_commands(self):
        for text in ("/mute", "/quiet 23-7", "/title on", "/same on", "/boards add Stock", "/boards del Gossiping",
                     "/feeds add https://b.tw", "/feeds off 1", "/settings", "/help"):
            self.world.say(text)
        self.run_bot()
        self.assertEqual(self.world.settings, {"PTT 看板": "Stock", "暫停推播": "是", "靜音時段": "23-7",
                                               "只推標題有關鍵字": "是", "不同媒體同標題全部保留": "是"})
        self.assertEqual([(f["url"], f["on"]) for f in self.world.feeds], [("https://a.tw/rss", False), ("https://b.tw", True)])
        self.assertIn("暫停中", self.world.messages[8])

    def test_keyboard_is_set_once(self):
        self.run_bot()
        self.run_bot()
        self.assertEqual(len(self.world.keyboards), 1)
        self.assertIn("➕ 新增關鍵字", json.dumps(self.world.keyboards[0], ensure_ascii=False))

    def test_buttons_for_keywords(self):
        self.world.tasks.append({"text": "乙", "platforms": ["新聞"], "last": None})
        self.world.say("📋 關鍵字清單")
        self.run_bot()
        keys = self.world.buttons(0)
        self.assertEqual(sorted(keys), ["1 ⏸ 暫停", "1 🗑 刪除", "1 🧭 平台", "2 ⏸ 暫停", "2 🗑 刪除", "2 🧭 平台"])
        self.world.messages.clear(), self.world.markups.clear()
        for _ in range(2):                               # 連按兩次也只會暫停，不會變回去
            self.world.tap(keys["2 ⏸ 暫停"])
        self.world.tap(keys["1 🧭 平台"])
        self.world.tap(keys["1 🗑 刪除"])
        self.run_bot()
        self.assertFalse(self.world.tasks[1]["on"])
        self.assertTrue(self.world.tasks[0]["gone"])
        platforms = self.world.buttons(2)
        self.assertIn("✅ PTT", platforms)
        self.assertIn("⬜ YouTube", platforms)
        self.world.tap(platforms["⬜ YouTube"])
        self.world.tap(platforms["✅ PTT"])
        self.world.tasks[0]["gone"] = False
        self.run_bot()
        self.assertEqual(self.world.tasks[0]["platforms"], ["新聞", "YouTube", "Threads"])

    def test_buttons_for_settings_and_prompts(self):
        self.world.say("⚙️ 設定")
        self.run_bot()
        keys = self.world.buttons(0)
        self.world.markups.clear()
        for name in ("🔕 暫停推播", "🎯 只推標題符合：關", "📰 同標題全保留：開", "🌙 靜音時段：無", "💬 PTT 看板", "🗞 媒體來源"):
            self.world.tap(keys[name])
        self.run_bot()
        self.assertEqual((self.world.settings["暫停推播"], self.world.settings["只推標題有關鍵字"],
                          self.world.settings["不同媒體同標題全部保留"]), ("是", "是", "否"))
        prompts = [m for m in self.world.markups if m and "force_reply" in m]
        self.assertEqual(len(prompts), 1)
        boards = self.world.buttons(-2)
        feeds = self.world.buttons(-1)
        self.assertEqual(set(boards), {"🗑 Gossiping", "➕ 新增看板"})
        self.world.tap(feeds["✅ 甲報"])
        self.world.tap(boards["➕ 新增看板"])
        self.world.reply_to("✏️ 請輸入靜音時段", "23-7")
        self.world.say("➕ 新增關鍵字")
        self.world.reply_to("✏️ 請輸入要新增的關鍵字", "台中捷運")
        self.run_bot()
        self.assertFalse(self.world.feeds[0]["on"])
        self.assertEqual(self.world.settings["靜音時段"], "23-7")
        self.assertEqual(self.world.tasks[-1]["text"], "台中捷運")
        self.assertNotIn("台中捷運", self.log)

    def test_answers_next_steps_right_away(self):
        self.world.say("➕ 新增關鍵字")
        self.world.later = [lambda: self.world.reply_to("✏️ 請輸入要新增的關鍵字", "台中捷運"),
                            lambda: self.world.say("📋 關鍵字清單")]
        self.run_bot()
        self.assertEqual(self.world.tasks[-1]["text"], "台中捷運")
        self.assertIn("✏️ 請輸入要新增的關鍵字", self.world.messages[0])
        added, listing = self.world.messages[-2:]        # 蒐集完之後才送來的兩個操作，都馬上回應
        self.assertIn("已加入", added)
        self.assertIn("下一輪", added)
        self.assertIn("2. <b>台中捷運</b>", listing)
        self.assertTrue(150 <= self.world.waited <= commands.LINGER_MAX, self.world.waited)  # 每輪最多多聽 4 分鐘
        self.assertIn("等待後續操作", self.log)
        self.assertNotIn("台中捷運", self.log)
        polls = self.world.polls
        self.run_bot()                                   # 剛操作過，下一輪接著聽
        self.assertGreater(self.world.polls, polls)
        self.world.waited += commands.LINGER
        polls = self.world.polls
        self.run_bot()                                   # 10 分鐘沒人操作就不等
        self.assertEqual(self.world.polls, polls)

    def test_does_not_wait_without_commands(self):
        self.run_bot()
        self.assertEqual(self.world.polls, 0)

    def test_waits_at_most_a_few_minutes(self):
        def busy():                                      # 每 20 秒按一次
            self.world.waited += 20
            self.world.say("/list")
        self.world.say("/list")
        self.world.later = [busy] * 100
        self.run_bot()
        self.assertLessEqual(self.world.waited, commands.LINGER_MAX)
        self.assertTrue(self.world.later)                # 還在操作也會先結束，交給下一輪接著聽

    def test_failed_command_says_why_without_content(self):
        self.world.say("/add 台中捷運")
        with mock.patch.object(bot.Notion, "add_task", side_effect=bot.ApiError("Notion", 400, "validation_error")):
            self.run_bot()
        self.assertIn("指令 /add 執行失敗：Notion 回應 400 validation_error", self.log)
        self.assertNotIn("台中捷運", self.log)
        self.assertIn("⚠️ 這個指令執行失敗（Notion 回應 400）", self.world.messages[0])

    def test_strangers_cannot_tap(self):
        self.world.tap("t:del:t0", chat=999)
        self.run_bot()
        self.assertFalse(self.world.tasks[0].get("gone"))

    def test_muse_posts_pushed_once(self):
        self.warm()
        self.world.muse(1, **{"讚數": {"number": 98}, "留言數": {"number": 0},
                              "發布時間": {"date": {"start": "2026-12-27T08:53:00.000Z"}}})
        self.world.muse(1)                               # Muse 重複寫了同一篇
        self.world.muse(2, **{"原文連結": {"url": None}})   # 沒有連結的不推
        self.world.muse(3, **{"由誰蒐集": {"select": {"name": "Duet 補查"}}})
        self.run_bot()
        self.run_bot()
        self.assertEqual(len(self.world.messages), 1)
        self.assertEqual(self.world.messages[0].count("threads.com"), 1)
        self.assertIn("12/27 16:53・讚 98</i>", self.world.messages[0])
        self.assertNotIn("留言", self.world.messages[0])
        self.assertEqual(len(self.world.rows), 4)        # 不會再寫一次
        self.assertNotIn("threads.com", self.log)

    def test_muse_not_repushed_when_state_is_lost(self):
        self.world.muse(1)
        self.run_bot()
        self.assertNotIn("threads.com", "".join(self.world.messages))

    def test_muse_works_without_bot_platforms_or_sources(self):
        self.warm()
        self.world.fail = {"http"}                       # 所有來源都抓不到
        self.world.muse(1)
        self.run_bot(1)
        self.assertIn("threads.com", self.world.messages[0])
        self.world.tasks[0]["platforms"] = ["Threads"]
        self.world.muse(2)
        self.run_bot()
        self.assertIn("post/2", self.world.messages[-1])

    def test_muse_retried_when_telegram_down(self):
        self.warm()
        self.world.muse(1)
        self.world.telegram_down = True
        self.run_bot(1)
        self.world.telegram_down = False
        self.run_bot()
        self.assertEqual(len(self.world.messages), 1)

    def test_muse_follows_push_settings(self):
        self.warm()
        self.world.settings["暫停推播"] = "是"
        self.world.muse(1)
        self.run_bot()
        self.world.settings.update({"暫停推播": "否", "只推標題有關鍵字": "是"})
        self.world.muse(2, "沒有提到的摘要")
        self.world.muse(3)
        self.run_bot()
        self.assertEqual(len(self.world.messages), 1)
        self.assertIn("post/3", self.world.messages[0])
        self.assertNotIn("post/2", self.world.messages[0])

    def test_mute_saves_without_pushing(self):
        self.warm()
        self.world.settings["暫停推播"] = "是"
        self.world.feed = self.news(3)
        self.run_bot()
        self.assertEqual((len(self.world.rows), self.world.messages), (3, []))

    def test_title_only(self):
        self.warm()
        self.world.settings["只推標題有關鍵字"] = "是"
        self.world.google = [("內文才提到 - 乙報", "https://news.google.com/rss/articles/A?oc=5", 60, "乙報")]
        self.world.feed = self.news(1)
        self.run_bot()
        self.assertEqual(len(self.world.rows), 2)
        self.assertEqual("".join(self.world.messages).count("<b>%s第0則</b>" % KEYWORD), 1)
        self.assertNotIn("內文才提到", "".join(self.world.messages))

    def test_quiet_hours(self):
        self.assertTrue(bot.is_quiet("23-7", bot.dt.datetime(2026, 1, 1, 2)))
        self.assertFalse(bot.is_quiet("23-7", bot.dt.datetime(2026, 1, 1, 12)))
        self.assertTrue(bot.is_quiet("1-5", bot.dt.datetime(2026, 1, 1, 3)))
        self.assertFalse(bot.is_quiet("亂寫", bot.dt.datetime(2026, 1, 1, 3)))

    def test_crash_does_not_leak(self):
        with mock.patch.object(bot.Run, "pick", side_effect=ValueError(KEYWORD)):
            self.run_bot(code=1)
        self.assertIn("ValueError", self.log)

    def test_limited_source_takes_turns(self):
        state = bot.State(self.state, "k")
        job = bot.Run(None, None, state, {})
        a, b = {"text": "a"}, {"text": "b"}
        task, first = job.my_turn("web", [a, b])
        self.assertTrue(first)
        state.mark("keywords", "web:" + task["text"])
        self.assertIsNone(job.my_turn("web", [a, b]))    # 間隔還沒到
        state.data["turns"]["web"]["last"] = 0
        self.assertIsNot(job.my_turn("web", [a, b])[0], task)


class ParseTest(unittest.TestCase):
    def test_times(self):
        self.assertEqual(sources.notion_date("2026-01-02"), "2026-01-02")
        self.assertEqual(sources.notion_date("2026-01-02T03:04:05"), "2026-01-02T03:04:05+08:00")
        self.assertEqual(sources.notion_date("Fri, 02 Jan 2026 03:04:05 GMT"), "2026-01-02T11:04:05+08:00")
        self.assertEqual(sources.notion_date("Fri, 02 Jan 2026 03:04:05 +0800"), "2026-01-02T03:04:05+08:00")
        self.assertIsNone(sources.notion_date(""))

    def test_url_key(self):
        same = ["https://udn.com/news/story/1/2?from=udn-ch1", "http://www.udn.com/news/story/1/2/", "https://udn.com/news/story/1/2",
                "https://udn.com/vote2026/story/9/2", "https://udn.com/news/amp/story/1/2"]
        self.assertEqual(len({bot.url_key(u) for u in same}), 1)
        self.assertNotEqual(bot.url_key("https://a.tw/?id=1"), bot.url_key("https://a.tw/?id=2"))

    def test_forum(self):
        answer = {"results": [
            {"title": "貼文 立委補選", "url": "https://www.dcard.tw/f/trending/p/1", "content": "", "published_date": "Wed, 23 Dec 2026 00:00:00 GMT"},
            {"title": "立委補選", "url": "https://notdcard.tw/1", "content": ""}]}
        with mock.patch.object(sources, "fetch", lambda *a: (json.dumps(answer).encode(), "")):
            got = sources.forum_search(sources.Rule(KEYWORD), "k")
        self.assertEqual([(i["author"], i["published"]) for i in got], [("Dcard", "2026-12-23")])


if __name__ == "__main__":
    unittest.main()
