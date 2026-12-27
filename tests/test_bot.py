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
        self.feed, self.google, self.ptt = [], [], []
        self.fail, self.decode_works = set(), True
        self.stale = False                               # Notion 還查不到剛寫入的資料
        self.telegram_down = self.notion_write_down = False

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
        if url.startswith(sources.PTT):
            if "/search" in url and not self.ptt:
                raise sources.SourceError("網站回應 HTTP 404", 404)
            blocks = "".join('<div class="r-ent"><div class="title">\n<a href="/bbs/G/M.%d.A.1.html">%s</a></div>'
                             '<div class="author">someone</div></div>' % (time.time() - age, t) for t, age in self.ptt)
            return ('<div class="r-list-container">%s</div>' % blocks).encode(), url
        return rss(self.feed), url

    def call(self, service, method, url, body, headers):
        if service == "Telegram":
            if url.endswith("getChat"):
                return {"result": {}}
            if url.endswith("getUpdates"):
                return {"result": self.updates}
            if self.telegram_down:
                raise bot.ApiError("Telegram", 502)
            self.messages.append(body["text"])
            return {"result": {}}
        if method == "PATCH":
            self.stamps += 1
            self.tasks[int(url.rsplit("/", 1)[1])]["last"] = body["properties"]["機器人最後執行"]["date"]
            return {}
        if url.endswith("/pages"):
            if self.notion_write_down:
                raise bot.ApiError("Notion", 400, "validation_error")
            self.rows.append(body["properties"])
            return {}
        if "/tasks/" in url:
            return {"has_more": False, "results": [{"id": str(n), "properties": {
                "關鍵字": {"type": "title", "title": [{"plain_text": t["text"]}]},
                "平台": {"multi_select": [{"name": p} for p in t["platforms"]]},
                "機器人最後執行": {"date": t["last"]}}} for n, t in enumerate(self.tasks)]}
        wanted = [f["url"]["equals"] for f in body["filter"].get("or", [])]
        text = lambda kind, value: {"type": kind, kind: [{"plain_text": x["text"]["content"]} for x in value[kind]]}
        return {"has_more": False, "results": [{"properties": {
            "原文連結": r["原文連結"], "標題": text("title", r["標題"]), "平台": r["平台"],
            "媒體或作者": text("rich_text", r["媒體或作者"])}} for r in self.rows
            if not self.stale and (not wanted or r["原文連結"]["url"] in wanted)]}

    def row_urls(self):
        return [r["原文連結"]["url"] for r in self.rows]


class BotTest(unittest.TestCase):
    def setUp(self):
        self.world, folder = World(), tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = os.path.join(folder.name, "s", "state.json")
        self.config = {"keep_same_title": False, "ptt_boards": ["Gossiping"], "notion": {"tasks": "tasks", "posts": "posts"},
                       "feeds": [["甲報", "https://a.tw/rss"]]}
        env = {"TELEGRAM_BOT_TOKEN": "TTOKEN", "TELEGRAM_CHAT_ID": "1", "NOTION_TOKEN": "NTOKEN"}
        for patch in (mock.patch.object(sources, "fetch", self.world.fetch), mock.patch.object(bot, "call", self.world.call),
                      mock.patch.object(bot, "STATE_FILE", self.state), mock.patch.object(bot.Notion, "GAP", 0),
                      mock.patch.object(bot, "load_config", lambda: self.config), mock.patch.dict(os.environ, env),
                      mock.patch.object(sys, "argv", ["bot.py", "run"])):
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

    def test_google_decode_failure_keeps_redirect_and_is_not_repeated(self):
        self.world.decode_works = False
        self.world.google = [(KEYWORD + " - 乙報", "https://news.google.com/rss/articles/A?oc=5", 60, "乙報")]
        self.run_bot()
        self.world.decode_works = True
        self.run_bot()
        self.assertEqual(len(self.world.rows), 1)
        self.assertIn("還原不了：0", self.log)

    def test_same_title_switch(self):
        same = [(KEYWORD, "https://a.tw/1", 60, ""), (KEYWORD, "https://a.tw/other", 70, "")]
        other = [(KEYWORD + " - 乙報", "https://news.google.com/rss/articles/A?oc=5", 60, "乙報")]
        for keep, expected in ((False, 1), (True, 2)):
            with self.subTest(keep=keep):
                self.world.rows.clear()
                if os.path.exists(self.state):
                    os.remove(self.state)
                self.config["keep_same_title"] = keep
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
        job = bot.Run(self.config, None, None, bot.State(self.state, "k"), {})
        start = 1800000000
        for source, window, limit in (("youtube", 1, 100), ("web", 31, 1000)):
            used = []
            for tick in range(40 * 288):
                now = start + tick * 300 + tick * 7 % 20         # 每次開始的時間差幾秒
                with mock.patch.object(bot.time, "time", lambda: now):
                    if job.my_turn(source, [{"text": "a"}]):
                        used.append(now)
            most = max(sum(t <= u < t + window * 86400 for u in used) for t in used[::7])
            self.assertLessEqual(most, limit)
            self.assertGreater(most, limit * 0.8)                # 也不能浪費太多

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
        self.world.updates = [{"message": {"chat": {"id": 987654}}}, {"message": {"chat": {"id": 987654}}}, {"edited": 1}]
        with mock.patch.object(sys, "argv", ["bot.py", "chatid"]):
            self.run_bot()
        self.assertEqual(len(self.world.messages), 1)
        self.assertIn("987654", self.world.messages[0])
        self.assertNotIn("987654", self.log)

    def test_crash_does_not_leak(self):
        with mock.patch.object(bot.Run, "pick", side_effect=ValueError(KEYWORD)):
            self.run_bot(code=1)
        self.assertIn("ValueError", self.log)

    def test_limited_source_takes_turns(self):
        state = bot.State(self.state, "k")
        job = bot.Run(self.config, None, None, state, {})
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
