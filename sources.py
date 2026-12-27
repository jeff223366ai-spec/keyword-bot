"""蒐集來源：關鍵字規則、新聞、PTT、YouTube、論壇。只負責抓資料，不碰 Telegram 和 Notion。

只用 Python 標準函式庫，不必安裝任何套件。
這個 repo 是公開的，所以錯誤訊息只寫網站狀態，不寫查詢內容（裡面有監測關鍵字）。
"""
import calendar
import datetime as dt
import email.utils
import html
import http.client
import itertools
import json
import logging
import re
import socket
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor

GOOGLE = "https://news.google.com/rss/search"
GOOGLE_ARTICLE = "https://news.google.com/rss/articles/"
GOOGLE_DECODE = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
BING = "https://www.bing.com/news/search"
PTT = "https://www.ptt.cc"
TAVILY = "https://api.tavily.com/search"
TAVILY_USAGE = "https://api.tavily.com/usage"
YOUTUBE = "https://www.googleapis.com/youtube/v3/search"

TW = dt.timezone(dt.timedelta(hours=8))
HOUR, DAY = 3600, 86400
MAX_AGE = 2 * DAY            # 補抓 48 小時內的內容，更舊的不收
WORKERS = 8                  # 同時抓幾個網站（同一網站不會同時抓）
HOST_GAP = 1.5               # 對同一網站兩次請求至少間隔幾秒
USER_AGENT = "Mozilla/5.0 (compatible; KeywordWatchBot/1.0; personal feed reader)"
FORUMS = {"dcard.tw": "Dcard", "mobile01.com": "Mobile01",
          "forum.gamer.com.tw": "巴哈姆特", "reddit.com": "Reddit"}

# discover 會逐一造訪，找出 RSS 或新聞 sitemap；找不到或已停站的會略過並列出
MEDIA = """三立 www.setn.com|風傳媒 www.storm.mg|鏡週刊 www.mirrormedia.mg|鏡新聞 www.mnews.tw|民視 www.ftvnews.com.tw
壹蘋 tw.nextapple.com|中央社 www.cna.com.tw|上報 www.upmedia.mg|中天 www.ctinews.com|華視 news.cts.com.tw
台視 news.ttv.com.tw|公視 news.pts.org.tw|東森 news.ebc.net.tw|央廣 www.rti.org.tw|工商時報 ctee.com.tw
經濟日報 money.udn.com|鉅亨 news.cnyes.com|CTWANT www.ctwant.com|知新聞 www.knews.com.tw|FTNN www.ftnn.com.tw
太報 www.taisounds.com|菱傳媒 rwnews.tw|信傳媒 www.cmmedia.com.tw|放言 www.fountmedia.io|品觀點 www.pinview.com.tw
美麗島 www.my-formosa.com|優傳媒 www.umedia.world|民報 www.peoplenews.tw|關鍵評論網 www.thenewslens.com
報導者 www.twreporter.org|天下 www.cw.com.tw|獨立評論 opinion.cw.com.tw|商周 www.businessweekly.com.tw
今周刊 www.businesstoday.com.tw|財訊 www.wealth.com.tw|遠見 www.gvm.com.tw|科技新報 technews.tw|iThome www.ithome.com.tw
INSIDE www.inside.com.tw|數位時代 www.bnext.com.tw|Taiwan News www.taiwannews.com.tw|Taipei Times www.taipeitimes.com
Focus Taiwan focustaiwan.tw|大紀元 www.epochtimes.com.tw|PeoPo www.peopo.org|苦勞網 www.coolloud.org.tw
環境資訊中心 e-info.org.tw|公民行動影音 www.civilmedia.tw|Mata Taiwan www.matataiwan.com|台灣教會公報 tcnn.org.tw
沃草 watchout.tw|台灣好新聞 www.taiwanhot.net|中華日報 www.cdns.com.tw|台灣時報 www.twtimes.com.tw
民眾新聞網 www.mypeople.tw|台灣新生報 www.tssdnews.com.tw|更生日報 www.ksnews.com.tw|金門日報 www.kmdn.gov.tw
馬祖日報 www.matsu-news.gov.tw|澎湖時報 www.penghutimes.com|勁報 www.twpowernews.com|大成報 www.greatnews.com.tw
奧丁丁新聞 news.owlting.com|蕃新聞 n.yam.com|民生電子報 www.lifenews.com.tw|觀傳媒 www.watchmedia01.com
火報 www.firenews.com.tw|PChome 新聞 news.pchome.com.tw|HiNet 生活誌 times.hinet.net"""
MEDIA = [entry.rsplit(" ", 1) for line in MEDIA.splitlines() for entry in line.split("|")]

log = logging.getLogger("yuqing-bot")


# ---------------------------------------------------------------- 文字與規則

def norm(text):
    text = unicodedata.normalize("NFKC", text or "").lower().replace("臺", "台")
    return re.sub(r"\s+", " ", text).strip()


def strip_html(text):
    text = re.sub(r"</?[a-zA-Z!][^>]*>", "", html.unescape(text or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


class Rule:
    """空格＝都要有、|＝任一、-＝排除、引號＝含空格的詞組。"""
    WORD = r'(?:"[^"]*"|[^\s"|]+)'
    TOKEN = re.compile(r'-?' + WORD + r'(?:\|' + WORD + r')*')

    def __init__(self, text):
        text = text.replace("｜", "|").replace("\u3000", " ")
        text = re.sub("[“”„「」『』＂]", '"', text)
        text = re.sub(r"\s*\|\s*", "|", text)
        self.groups, self.exclude = [], []
        for token in self.TOKEN.findall(text):
            negative = token.startswith("-") and len(token) > 1
            words = re.findall(self.WORD, token[1:] if negative else token)
            words = [w.strip('"').strip() for w in words]
            words = [w for w in words if norm(w)]
            if not words:
                continue
            if negative:
                self.exclude.extend(words)
            else:
                self.groups.append(words)
        self.require = [[self.tester(w) for w in g] for g in self.groups]
        self.reject = [self.tester(w) for w in self.exclude]

    @staticmethod
    def tester(word):
        word = norm(word)
        if re.fullmatch(r"[a-z0-9 ]+", word):     # 英數字要整個字，避免 AI 對到 said
            return re.compile(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])").search
        return lambda text: word in text

    def excluded(self, text):
        """text 要先經過 norm()。"""
        return any(test(text) for test in self.reject)

    def matches(self, text):
        """text 要先經過 norm()。"""
        return (bool(self.require) and all(any(test(text) for test in g) for g in self.require)
                and not self.excluded(text))

    def wants(self, found, strict=False):
        return self.matches(found["in_title" if strict else "in_text"])

    def query(self):
        parts = []
        for g in self.groups:
            quoted = ['"%s"' % w for w in g]
            parts.append(quoted[0] if len(g) == 1 else "(" + " OR ".join(quoted) + ")")
        return " ".join(parts + ['-"%s"' % w for w in self.exclude])


def title_key(title):
    title = re.sub(r"^((re|fw|fwd)\s*:\s*)+", "", norm(title))
    return re.sub(r"[\W_]+", "", title)


def clean_url(url):
    """拿掉追蹤參數，並把 Bing、Google 快訊的轉址還原成原始網址。"""
    url = (url or "").strip()
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if (host.endswith("bing.com") and "apiclick" in parts.path) or \
            (re.match(r"(www\.)?google\.", host) and parts.path == "/url"):
        target = urllib.parse.parse_qs(parts.query).get("url", [""])[0]
        if target.startswith("http"):
            return clean_url(target)
    if parts.scheme not in ("http", "https") or not host:
        return ""
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if not re.match(r"(utm_|fbclid$|gclid$|igshid$)", k)]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                    urllib.parse.urlencode(query), ""))


def not_future(stamp):
    """有些媒體把台北時間誤標成 GMT，會變成未來時間，扣回 8 小時。"""
    return stamp - 8 * HOUR if stamp > time.time() + 600 else stamp


def notion_date(text, zone=TW):
    """給 Notion 用的發布時間。來源只寫日期就只填日期，不自己補時間。"""
    text = (text or "").strip()
    if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
        return text
    return iso(parse_time(text, zone))


def iso(stamp):
    return dt.datetime.fromtimestamp(stamp, TW).isoformat(timespec="seconds") if stamp else None


def timestamp(text):
    """Notion 的時間轉成秒數。沒有時間或只有日期就回傳 None。"""
    if not text or "T" not in text:
        return None
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_time(text, zone=TW):
    """回傳時間戳記。沒寫時區的當成台北時間（來源幾乎都是台灣媒體）。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        stamp = email.utils.parsedate_tz(re.sub(r"^(\w{3}),(?=\S)", r"\1, ", text))
        if stamp:
            offset = zone.utcoffset(None).total_seconds() if stamp[9] is None else stamp[9]
            return not_future(calendar.timegm(stamp[:6] + (0, 0, 0)) - offset)
    except (ValueError, OverflowError, TypeError):
        pass
    try:
        iso = re.sub(r"\.\d+", "", text).replace("Z", "+00:00")
        value = dt.datetime.fromisoformat(iso)
        return not_future((value if value.tzinfo else value.replace(tzinfo=zone)).timestamp())
    except ValueError:
        return None


# ---------------------------------------------------------------- 網路

class SourceError(Exception):
    def __init__(self, message, code=0):
        super().__init__(message)
        self.code = code


_last_hit, _host_locks, _locks_guard = {}, {}, threading.Lock()


def fetch(url, data=None, headers=None, timeout=25):
    """抓一個網址，回傳 (內容, 最後網址)。同一網站一次只抓一個，並保持間隔。"""
    host = urllib.parse.urlsplit(url).netloc
    with _locks_guard:
        lock = _host_locks.setdefault(host, threading.Lock())
    url = urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]|")
    headers = dict({"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}, **(headers or {}))
    with lock:
        wait = _last_hit.get(host, 0) + HOST_GAP - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            request = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body, final = response.read(12 * 1024 * 1024), response.geturl()
        except urllib.error.HTTPError as e:
            raise SourceError("網站回應 HTTP %d" % e.code, e.code)
        except (urllib.error.URLError, socket.timeout, OSError, ValueError, http.client.HTTPException) as e:
            raise SourceError("連線失敗：%s" % type(getattr(e, "reason", e)).__name__)
        finally:
            _last_hit[host] = time.time()
    for _ in range(2):                       # 有些 .xml.gz 會壓縮兩層
        if body[:2] == b"\x1f\x8b":
            try:
                body = zlib.decompressobj(31).decompress(body, 40 * 1024 * 1024)
            except zlib.error:
                raise SourceError("壓縮內容損壞")
    return body, final


def item(kind, source, title, url, when=None, summary="", published=None, author=None):
    """when 用來判斷新舊；published 是確定的發布時間，沒有就是 None。"""
    title = title.strip()
    return {"kind": kind, "source": source, "title": title, "url": clean_url(url), "when": when,
            "published": published, "author": author or source,
            "in_title": norm(title), "in_text": norm(title + " " + summary)}    # 先整理好，比對時才快


def local(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def parse_feed(body, kind, name):
    """讀 RSS／Atom，回傳 (頻道標題, 文章清單)。"""
    if b"<!ENTITY" in body:
        raise SourceError("RSS 內容格式異常")
    try:
        root = ET.fromstring(body.strip())
    except (ET.ParseError, ValueError, LookupError):
        raise SourceError("回傳的不是 RSS")
    if local(root.tag) not in ("rss", "feed", "rdf"):
        raise SourceError("回傳的不是 RSS")
    channel_title, items, entries = "", [], 0
    for node in root.iter():
        if local(node.tag) in ("rss", "feed", "rdf", "channel") and not channel_title:
            for child in node:
                if local(child.tag) == "title":
                    channel_title = strip_html("".join(child.itertext()))
                    break
        if local(node.tag) not in ("item", "entry"):
            continue
        entries += 1
        data = {}
        for child in node:
            tag = local(child.tag)
            if tag == "link" and child.get("href"):
                if child.get("rel", "alternate") == "alternate":
                    data.setdefault("link", child.get("href"))
            else:
                data.setdefault(tag, "".join(child.itertext()))
        title = strip_html(data.get("title"))
        source = strip_html(data.get("source")) or name
        if kind == "news" and title.endswith(" - " + source):
            title = title[:-len(source) - 3]
        when = published = None
        for tag in ("pubdate", "published", "date", "updated"):
            if not when:
                when = parse_time(data.get(tag))
                published = notion_date(data.get(tag)) if tag != "updated" else None
        found = item(kind, source, title, data.get("link") or data.get("guid"), when,
                     strip_html(data.get("description") or data.get("summary") or data.get("content"))[:1500], published)
        if found["title"] and found["url"]:
            items.append(found)
    if entries and not items:
        raise SourceError("RSS 裡的文章都是空的")
    return channel_title, items


def parse_sitemap(body, name, depth=0):
    """讀新聞 sitemap（媒體提供給搜尋引擎的近兩日文章清單）。"""
    if b"<!ENTITY" in body:
        raise SourceError("sitemap 內容格式異常")
    try:
        root = ET.fromstring(body.strip())
    except (ET.ParseError, ValueError, LookupError):
        raise SourceError("回傳的不是 sitemap")
    entries = []
    for node in root:
        data = {}
        for child in node.iter():
            if child is not node and child.text and child.text.strip():
                data.setdefault(local(child.tag), child.text.strip())
        if data.get("loc"):
            entries.append(data)
    if local(root.tag) == "sitemapindex" and depth == 0:
        entries.sort(key=lambda d: parse_time(d.get("lastmod")) or 0, reverse=True)
        items, error = [], None
        for data in entries[:4]:
            try:
                items += parse_sitemap(fetch(data["loc"])[0], name, 1)
            except SourceError as e:
                error = e
        if not items:
            raise error or SourceError("sitemap 是空的")
        return items
    if local(root.tag) != "urlset":
        raise SourceError("回傳的不是 sitemap")
    items = []
    for data in entries:
        if data.get("title"):
            items.append(item("rss", name, strip_html(data["title"]), data["loc"],
                              parse_time(data.get("publication_date") or data.get("lastmod")),
                              data.get("keywords", ""), notion_date(data.get("publication_date"))))
    items = [i for i in items if i["title"] and i["url"]]
    if not items:
        raise SourceError("sitemap 裡沒有新聞標題")
    return items


def google_news(rule):
    params = {"q": rule.query() + " when:2d", "hl": "zh-TW", "gl": "TW", "ceid": "TW:zh-Hant"}
    return parse_feed(fetch(GOOGLE + "?" + urllib.parse.urlencode(params))[0], "news", "Google 新聞")[1]


def bing_news(rule):
    params = {"q": rule.query(), "format": "rss", "setlang": "zh-tw", "cc": "tw",
              "qft": 'sortbydate="1"'}
    return parse_feed(fetch(BING + "?" + urllib.parse.urlencode(params))[0], "news", "Bing 新聞")[1]


def read_feed(body, name):
    """RSS 或 sitemap 都能讀，回傳 (頻道標題, 文章清單)。"""
    if re.search(rb"<(\w+:)?(urlset|sitemapindex)\b", body[:3000]):
        return "", parse_sitemap(body, name)
    return parse_feed(body, "rss", name)


def rss_feed(name, url):
    channel, items = read_feed(fetch(url)[0], name)
    if "google." in url and "/alerts/feeds/" in url:     # Google 快訊：標題就是你設的關鍵字
        phrase = re.split(r"\s[-–—]\s", channel, maxsplit=1)[-1]
        for i in items:
            i["alert"] = norm(phrase)
            i["author"] = urllib.parse.urlsplit(i["url"]).netloc
    for i in items:
        i["author"] = re.sub(r" 地方$", "", i["author"])     # 「自由時報 地方」還是自由時報
    return items


def is_fresh(items):
    dated = [i["when"] for i in items if i["when"]]
    return not dated or max(dated) > time.time() - 30 * DAY


def find_feed(url):
    """只要給網站首頁，就自動找出新聞 sitemap 或 RSS。回傳 (名稱, 網址, 目前則數)。"""
    if not re.match(r"https?://", url):
        url = "https://" + url
    error, page, final = None, "", url
    try:
        body, final = fetch(url)
        try:
            name, items = read_feed(body, "")
            return name, final, len(items)
        except SourceError:
            page = body.decode("utf-8", "replace")
    except SourceError as e:
        error = e
    base = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(final))
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    title = re.split(r"\s*[|｜–—]\s*|\s-\s", strip_html(title.group(1)))[0] if title else ""

    sitemaps, feeds = [], []
    try:
        robots = fetch(base + "/robots.txt")[0].decode("utf-8", "replace")
        sitemaps = [urllib.parse.urljoin(base, u) for u in re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots)]
    except SourceError:
        pass
    skip = r"video|image|photo|reporter|author|tag|categor|topic|amp|page|forum|gallery"
    sitemaps = [u for u in sitemaps if not re.search(skip, urllib.parse.urlsplit(u).path, re.I)]
    wanted = [u for u in sitemaps if re.search(r"news|today|daily|latest|recent|realtime", urllib.parse.urlsplit(u).path, re.I)]
    sitemaps = wanted + [u for u in sitemaps if u not in wanted]
    for tag in re.findall(r"<link\b[^>]*>", page, re.I):
        if re.search(r"application/(rss|atom)\+xml", tag, re.I) and "comments" not in tag.lower():
            href = re.search(r"""href\s*=\s*["']?([^"'\s>]+)""", tag, re.I)
            if href:
                feeds.append(urllib.parse.urljoin(final, html.unescape(href.group(1))))
    guesses = [base + p for p in ("/feed/", "/rss", "/rss.xml", "/news-sitemap.xml")]
    for candidate in list(dict.fromkeys(sitemaps[:4] + feeds[:3] + guesses)):
        try:
            name, items = read_feed(fetch(candidate)[0], "")
        except SourceError as e:
            error = error or e
            continue
        if items and is_fresh(items):
            return name or title, candidate, len(items)
    raise SourceError("找不到可用的 RSS 或新聞 sitemap" + ("（%s）" % error if error else ""))


def site_key(url):
    host = urllib.parse.urlsplit(url if "//" in url else "//" + url).netloc.lower()
    return re.sub(r"^www\.", "", host)


def discover(feeds, report=lambda text: None):
    """盤點內建的台灣媒體清單，回傳還沒訂閱但抓得到的 [名稱, 網址]。"""
    have = {site_key(url) for _, url in feeds}
    known = {url for _, url in feeds}

    def look(entry):
        name, site = entry
        try:
            _, url, count = find_feed(site)
            report("OK   %s：%d 則" % (name, count))
            return [name, url]
        except SourceError as e:
            report("失敗 %s：%s" % (name, e))
        except Exception as e:
            report("失敗 %s：%s" % (name, type(e).__name__))
    with ThreadPoolExecutor(WORKERS) as pool:
        found = list(pool.map(look, [m for m in MEDIA if site_key(m[1]) not in have]))
    return [f for f in found if f and f[1] not in known]


def ptt_page(path, board):
    page = fetch(PTT + path, headers={"Cookie": "over18=1"})[0].decode("utf-8", "replace")
    if "r-list-container" not in page:
        raise SourceError("PTT %s 板的頁面格式不符" % board)
    posts = []
    for block in page.split('<div class="r-list-sep">')[0].split('<div class="r-ent">')[1:]:
        link = re.search(r'<div class="title">\s*<a href="(/bbs/[^"]+/M\.(\d+)\.[^"]+)">(.*?)</a>', block, re.S)
        author = re.search(r'<div class="author">([\w-]+)</div>', block)
        if link:
            posts.append(item("ptt", "PTT " + board, strip_html(link.group(3)),
                              PTT + link.group(1), float(link.group(2)), published=iso(float(link.group(2))),
                              author="%s（%s 板）" % (author.group(1), board) if author else None))
    previous = re.search(r'href="(/bbs/[^"]+/index\d+\.html)">[^<]*上頁', page)
    return posts, previous.group(1) if previous else None


def ptt_search(rule, board):
    """用看板的搜尋功能找標題。回傳 48 小時內的文章（搜尋結果由新到舊）。"""
    found = {}
    for words in itertools.islice(itertools.product(*rule.groups), 6):       # 「任一」要分開搜尋
        path = "/bbs/%s/search?%s" % (board, urllib.parse.urlencode({"q": " ".join(words)}))
        for _ in range(5):
            try:
                posts, path = ptt_page(path, board)
            except SourceError as e:
                if e.code != 404:
                    raise
                ptt_page("/bbs/%s/index.html" % board, board)        # 看板正常，表示只是沒有搜尋結果
                break
            found.update((p["url"], p) for p in posts)
            if not path or not posts or min(p["when"] for p in posts) < time.time() - MAX_AGE:
                break
    return [p for p in found.values() if rule.wants(p)]


def tavily_usage(key):
    """Tavily 帳號這個月已用的次數。查不到就回傳 None。"""
    try:
        raw = fetch(TAVILY_USAGE, headers={"Authorization": "Bearer " + key})[0]
        info = json.loads(raw.decode("utf-8"))
    except (SourceError, ValueError):
        return None
    counts = [(info.get("account") or {}).get("plan_usage"), (info.get("key") or {}).get("usage")]
    counts = [c for c in counts if isinstance(c, (int, float))]
    return int(max(counts)) if counts else None


def forum_search(rule, key):
    """透過 Tavily 找論壇的公開貼文，只找得到已被收錄的。基本搜尋每次用 1 個額度（進階要 2 個）。"""
    body = {"query": rule.query(), "search_depth": "basic", "topic": "general", "max_results": 20,
            "time_range": "week", "include_published_date": True, "include_domains": list(FORUMS)}
    raw = fetch(TAVILY, json.dumps(body).encode(), {"Content-Type": "application/json",
                                                    "Authorization": "Bearer " + key})[0]
    try:
        results = json.loads(raw.decode("utf-8")).get("results") or []
    except ValueError:
        raise SourceError("Tavily 回傳格式異常")
    found = []
    for r in results:
        host = urllib.parse.urlsplit(r.get("url") or "").netloc.lower()
        name = next((n for d, n in FORUMS.items() if host == d or host.endswith("." + d)), None)
        if not name:
            continue
        date = r.get("published_date") or ""
        when = parse_time(date, dt.timezone.utc)
        published = notion_date(date, dt.timezone.utc)
        if when and "00:00:00" in date:                  # 其實只有日期
            published = dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime("%Y-%m-%d")
        found.append(item("web", name, strip_html(r.get("title")) or name, r.get("url"), when,
                          strip_html(r.get("content")), published))
    return [f for f in found if f["url"] and rule.wants(f)]


def youtube_search(rule, key):
    query = " ".join(["|".join('"%s"' % w for w in g) for g in rule.groups] + ['-"%s"' % w for w in rule.exclude])
    after = dt.datetime.fromtimestamp(time.time() - MAX_AGE, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {"part": "snippet", "type": "video", "order": "date", "maxResults": 50, "q": query,
              "publishedAfter": after, "regionCode": "TW", "relevanceLanguage": "zh-Hant"}
    raw = fetch(YOUTUBE + "?" + urllib.parse.urlencode(params), headers={"X-goog-api-key": key})[0]
    try:
        results = json.loads(raw.decode("utf-8")).get("items") or []
    except ValueError:
        raise SourceError("YouTube 回傳格式異常")
    found = []
    for r in results:
        info, video = r.get("snippet") or {}, (r.get("id") or {}).get("videoId")
        if video:
            found.append(item("youtube", "YouTube " + strip_html(info.get("channelTitle")), strip_html(info.get("title")),
                              "https://www.youtube.com/watch?v=" + video, parse_time(info.get("publishedAt")),
                              strip_html(info.get("description")), notion_date(info.get("publishedAt")),
                              strip_html(info.get("channelTitle"))))
    return [f for f in found if rule.wants(f)]


# ---------------------------------------------------------------- Google 新聞轉址還原

def google_id(url):
    parts = urllib.parse.urlsplit(url)
    match = re.search(r"/(?:articles|read)/([^/?]+)$", parts.path)
    return match.group(1) if parts.hostname == "news.google.com" and match else None


def decode_google(urls, budget=240):
    """把 Google 新聞轉址還原成媒體網址。回傳 {轉址: 原始網址}，還原不了的不會出現在裡面。"""
    stop, solved = time.time() + budget, decode_once(urls, time.time() + budget)
    left = [u for u in urls if u not in solved]
    if left and time.time() < stop:
        solved.update(decode_once(left, stop))
    return solved


def decode_once(urls, stop):
    signed, solved, errors = [], {}, []
    for url in urls:
        if time.time() > stop:
            break
        try:
            page = fetch(GOOGLE_ARTICLE + google_id(url) + "?hl=zh-TW&gl=TW&ceid=TW:zh-Hant")[0].decode("utf-8", "replace")
        except SourceError as e:
            errors.append(str(e))
            if e.code in (403, 429):                 # 被限流就停手，剩下的先用轉址
                break
            continue
        sign, stamp = re.search(r'data-n-a-sg="([^"]+)"', page), re.search(r'data-n-a-ts="(\d+)"', page)
        if sign and stamp:
            signed.append((url, int(stamp.group(1)), html.unescape(sign.group(1))))
    context = [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
               "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0]
    for start in range(0, len(signed), 20):
        part = signed[start:start + 20]
        calls = [["Fbv4je", json.dumps(["garturlreq", context, google_id(url), stamp, sign]), None, str(n)]
                 for n, (url, stamp, sign) in enumerate(part)]
        try:
            text = fetch(GOOGLE_DECODE, urllib.parse.urlencode({"f.req": json.dumps([calls])}).encode(),
                         {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})[0].decode("utf-8", "replace")
            rows = json.loads(text[text.index("[["):])
            for row in rows:
                if row and row[0] == "wrb.fr" and isinstance(row[2], str):
                    answer = json.loads(row[2])
                    target = clean_url(answer[1]) if answer[0] == "garturlres" else ""
                    if target and "google." not in urllib.parse.urlsplit(target).netloc:
                        solved[part[int(row[-1])][0]] = target
        except (SourceError, ValueError, IndexError, TypeError) as e:
            errors.append(str(e) if isinstance(e, SourceError) else type(e).__name__)
    if len(solved) < len(urls):
        log.info("Google 轉址：共 %d 則，拿到簽章 %d 則，還原 %d 則。%s",
                 len(urls), len(signed), len(solved), "、".join(sorted(set(errors))))
    return solved
