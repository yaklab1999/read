#!/usr/bin/env python3
"""READ: GitHub Actions用RSS取得スクリプト。Python標準ライブラリのみ。"""
import json
import re
import os
import argparse
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import xml.etree.ElementTree as ET

MAX_BYTES = 8 * 1024 * 1024
MAX_PER_FEED = 80
DATA_FILE = Path(__file__).resolve().with_name("data.json")
SCHEMA_VERSION = 1

# (媒体名, RSS URL, 任意のタイトル/要約フィルター)
# カテゴリを追加したり、ソースを変更する場合はここを編集。
CATEGORIES = {
    "ai": ("AI", False, [
        ("ITmedia AI＋", "https://rss.itmedia.co.jp/rss/2.0/aiplus.xml"),
        ("OpenAI News", "https://openai.com/news/rss.xml"),
    ]),
    "economy": ("経済", False, [
        ("NHK 経済", "https://news.web.nhk/n-data/conf/na/rss/cat5.xml"),
        ("BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml"),
    ]),
    "auto-industry": ("自動車業界ニュース", False, [
        ("レスポンス", "https://response.jp/rss/index.rdf",
         r"業界|企業|経営|業績|決算|販売台数|生産|工場|投資|提携|協業|買収|事業|市場|供給|政策|規制|関税|自動車メーカー|部品|サプライ"),
        ("Motor1 Industry", "https://www.motor1.com/rss/category/industry/"),
    ]),
    "car-design": ("カーデザイン業界ニュース", True, [
        ("Auto & Design", "https://autodesignmagazine.com/en/feed/"),
        ("Motor1 Design", "https://www.motor1.com/rss/category/design/"),
    ]),
    "new-cars": ("新車情報", False, [
        ("Car Watch", "https://car.watch.impress.co.jp/data/rss/1.0/car/feed.rdf",
         r"新型|新車|新モデル|発表|発売|初公開|改良|マイナーチェンジ|受注|コンセプト|モデルチェンジ|世界初|予約"),
        ("Motor1 Official", "https://www.motor1.com/rss/category/official/"),
    ]),
    "auto-tech": ("自動車新技術情報", False, [
        ("MONOist オートモーティブ", "https://rss.itmedia.co.jp/rss/2.0/mn_carele.xml"),
        ("Motor1 Technology", "https://www.motor1.com/rss/category/technology/"),
    ]),
    "creative": ("デザイン・クリエイティブ情報", True, [
        ("JDN", "https://www.japandesign.ne.jp/feed/"),
        ("AXIS", "https://www.axismag.jp/feed/"),
        ("designboom", "https://www.designboom.com/feed/"),
    ]),
    "crypto": ("仮想通貨", False, [
        ("CoinPost", "https://coinpost.jp/?feed=rss2"),
        ("Cointelegraph Japan", "https://jp.cointelegraph.com/rss"),
    ]),
    "geopolitics": ("地政学", False, [
        ("NHK 国際", "https://news.web.nhk/n-data/conf/na/rss/cat6.xml",
         r"外交|安全保障|戦争|紛争|軍|停戦|制裁|関税|国際|首脳|外交|選挙|政権|原油|領土|資源|関係|中東|ウクライナ|ロシア|中国|台湾|米国|アメリカ|イラン|イスラエル|北朝鮮"),
        ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml",
         r"war|military|diploma|sanction|tariff|trade|president|government|election|minister|ceasefire|attack|conflict|israel|gaza|iran|ukraine|russia|china|taiwan|korea|nato|border|security|oil"),
    ]),
    "games": ("ゲームおよびゲーム業界", False, [
        ("AUTOMATON", "https://automaton-media.com/feed/"),
        ("gamebiz", "https://gamebiz.jp/feed.rss"),
        ("GamesIndustry.biz", "https://www.gamesindustry.biz/feed/news"),
    ]),
}

# RSSのHTMLをそのままブラウザに渡さない。テキストと画像URLだけ抽出。
class FeedHTML(HTMLParser):
    SKIP = {"script", "style", "iframe", "object", "noscript", "svg"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "blockquote", "section"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.images, self.hidden = [], [], []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "img":
            a = dict(attrs)
            url = a.get("data-src") or a.get("data-lazy-src") or a.get("src")
            if url and not tiny_image(a):
                self.images.append(url)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

def tiny_image(attrs):
    for side in ("width", "height"):
        v = str(attrs.get(side, ""))
        if v.isdigit() and int(v) < 40:
            return True
    return False

def html_parts(raw):
    parser = FeedHTML()
    try:
        parser.feed(raw or "")
        parser.close()
    except Exception:
        pass
    lines = [re.sub(r"\s+", " ", line).strip()
             for line in "".join(parser.parts).splitlines()]
    return "\n".join(x for x in lines if x), parser.images

def local_name(tag):
    return tag.rsplit("}", 1)[-1]

def children(element, *names):
    return [x for x in element if local_name(x.tag) in names]

def node_text(element):
    if element is None:
        return ""
    # XHTML型Atomなど、子要素がある場合もHTMLとして扱う。
    if len(element):
        return (element.text or "") + "".join(
            ET.tostring(x, encoding="unicode") for x in element)
    return element.text or ""

def value(element, *names):
    for name in names:
        for node in children(element, name):
            content = node_text(node).strip()
            if content:
                return content
    return ""

def safe_url(raw, base):
    if not raw or not raw.strip():
        return ""
    try:
        url = urljoin(base, raw.strip())
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https") and parsed.hostname and not (
                parsed.username or parsed.password):
            return url
    except ValueError:
        pass
    return ""

def image_url(raw, base):
    if not raw or re.search(r"pixel|spacer|tracking|beacon|gravatar|/ads?/", raw, re.I):
        return ""
    url = safe_url(raw, base)
    if url.startswith("http:"):
        url = "https:" + url[5:]  # HTTPSのPagesで混在コンテンツを避ける
    return url

def timestamp(raw):
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError):
            return 0
    if dt is None:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return 0

def sponsored(item, title):
    if re.match(r"^\s*(?:[【\[（(]\s*(?:PR|広告|AD|Sponsored|求人情報)\s*[】\]）)]|"
                r"(?:PR|広告|Sponsored)\s*[:：])", title, re.I):
        return True
    return any(re.fullmatch(r"PR|広告|Sponsored|Advertisement|Advertorial|求人情報",
                            (x.text or x.get("term") or "").strip(), re.I)
               for x in children(item, "category"))

def parse_feed(data, source, base, visual=False):
    # RSS 2.0 / RSS 1.0 (RDF) / Atom すべてに対応。
    if b"<!DOCTYPE" in data.upper():
        raise ValueError("DOCTYPE付きXMLは処理しません")
    root = ET.fromstring(data)
    if local_name(root.tag).lower() not in ("rss", "rdf", "feed"):
        raise ValueError("RSS/Atomではありません")
    result = []
    entries = [x for x in root.iter() if local_name(x.tag) in ("item", "entry")]
    dated = [(timestamp(value(x, "pubDate", "published", "date", "updated")), x) for x in entries]
    for published, item in sorted(dated, key=lambda pair: pair[0], reverse=True):
        context = safe_url(item.get("{http://www.w3.org/XML/1998/namespace}base"), base) or base
        title = html_parts(value(item, "title"))[0].replace("\n", " ")
        if not title or sponsored(item, title):
            continue

        link = ""
        for node in children(item, "link"):
            if node.get("rel", "alternate") == "alternate":
                link = safe_url(node.get("href") or node.text, context)
                if link:
                    break
        if not link:
            continue

        description = value(item, "description", "summary")
        content = value(item, "encoded", "content")
        summary, thumbs = html_parts(description or content)
        if visual and description and content:
            _, more = html_parts(content)
            thumbs += more
        # 公開リポジトリに全文を保存しない。RSSの要約は最大1000字、
        # 要約がない場合のRSS本文は最大600字の抜粋だけ。
        limit = 1000 if description else 600
        if len(summary) > limit:
            summary = summary[:limit].rstrip() + "…"

        candidates = []
        for node in (item.iter() if visual else []):
            name = local_name(node.tag)
            attrs = node.attrib
            if tiny_image(attrs):
                continue
            if name == "thumbnail" or (name in ("content", "enclosure") and
                (attrs.get("medium") == "image" or
                 attrs.get("type", "").startswith("image/") or
                 re.search(r"\.(?:jpe?g|png|webp|gif|avif)(?:[?#]|$)",
                           attrs.get("url", ""), re.I))):
                candidates.append(attrs.get("url") or attrs.get("href"))
            elif name == "image":
                candidates.append(attrs.get("url") or value(node, "url"))
        image = next((u for raw in (candidates + thumbs if visual else [])
                      if (u := image_url(raw, link))), "")
        result.append({
            "title": title, "link": link, "summary": summary,
            "image": image, "source": source, "published": int(published),
        })
        # 大規模フィードを処理しすぎない。フィルター前の最大80件は前版と同じ。
        if len(result) >= MAX_PER_FEED:
            break
    if entries and not result:
        raise ValueError("RSSに有効な記事がありません")
    return sorted(result, key=lambda a: (-a["published"], a["link"]))


def read_previous(path):
    """前回のdata.jsonを読み取り、配信元URLをキーに戻す。"""
    if not path.is_file():
        return {}, {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema") != SCHEMA_VERSION:
            raise ValueError("不明なデータ形式です")
        previous = {}
        for category in data["categories"]:
            for record in category["sources"]:
                if isinstance(record.get("articles"), list):
                    previous[record["url"]] = record
        return data, previous
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"前回のdata.jsonを読み込めません: {exc}", flush=True)
        return {}, {}


def fetch_source(spec, visual, old):
    """公開RSSを直接取得。失敗しても前の正常な記事を失わない。"""
    source, url = spec[:2]
    articles = None
    last_error = None
    for attempt in range(2):
        try:
            req = Request(url, headers={
                "User-Agent": "Mozilla/5.0 (compatible; PersonalRSSReader/2.0)",
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            })
            with urlopen(req, timeout=15) as response:
                data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError("RSSが大きすぎます")
                articles = parse_feed(data, source, response.geturl(), visual)
            break
        except Exception as exc:
            last_error = exc
            # 403/429や不正なXMLには繰り返しアクセスしない。
            if isinstance(exc, HTTPError) and exc.code not in (408, 500, 502, 503, 504):
                break
            if isinstance(exc, (ET.ParseError, ValueError)):
                break
            if attempt == 0:
                time.sleep(2)

    if articles is None:
        cached = old.get("articles", [])
        print(f"[WARN] {source}: {last_error} / 前回分 {len(cached)}件", flush=True)
        return {
            "name": source, "url": url, "status": "stale" if cached else "error",
            "updated": old.get("updated", 0), "articles": cached,
        }

    if len(spec) > 2:
        articles = [
            a for a in articles
            if re.search(spec[2], a["title"] + " " + a["summary"], re.I)
        ]
    # 同じフィード内の重複を取り除いて、データを安定させる。
    seen = set()
    unique = []
    for article in articles:
        key = article["link"].split("#", 1)[0]
        if key not in seen:
            unique.append(article)
            seen.add(key)
    updated = old.get("updated", 0) if unique == old.get("articles") else int(time.time())
    if not updated:
        updated = int(time.time())
    print(f"[OK] {source}: {len(unique)}件", flush=True)
    return {
        "name": source, "url": url, "status": "ok",
        "updated": updated, "articles": unique,
    }


def build_data(previous, old_by_url):
    """10カテゴリ・22フィードを並列取得してJSONを組み立てる。"""
    tasks = [
        (key, label, visual, spec)
        for key, (label, visual, feeds) in CATEGORIES.items()
        for spec in feeds
    ]
    def load(task):
        _, _, visual, spec = task
        return fetch_source(spec, visual, old_by_url.get(spec[1], {}))

    with ThreadPoolExecutor(max_workers=6) as pool:
        records = list(pool.map(load, tasks))

    categories = []
    cursor = 0
    for key, (label, visual, feeds) in CATEGORIES.items():
        next_cursor = cursor + len(feeds)
        categories.append({
            "id": key, "label": label, "visual": visual,
            "sources": records[cursor:next_cursor],
        })
        cursor = next_cursor
    ok = sum(r["status"] == "ok" for r in records)
    stale = sum(r["status"] == "stale" for r in records)
    print(f"RSS: {ok}/{len(records)}成功、{stale}件は前回分を維持。", flush=True)
    if ok == 0:
        print("::warning::全フィードの取得に失敗しました。前回のデータがあれば保持します。", flush=True)

    # 毎回の取得時刻だけではコミットが増えないよう、記事・状態に
    # 実際の変化があったときだけ全体のupdatedを更新する。
    if previous.get("categories") == categories:
        updated = previous.get("updated", 0) or int(time.time())
    else:
        updated = int(time.time())
    return {"schema": SCHEMA_VERSION, "updated": updated, "categories": categories}


def write_data(path, data):
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    # 変更がなければファイルを書き直さない。
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        print("変更なし: data.jsonは更新しません。", flush=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()
    print(f"保存: {path} ({len(text.encode('utf-8')):,} bytes)", flush=True)


def main():
    parser = argparse.ArgumentParser(description="READ RSSの更新（Python標準ライブラリのみ）")
    parser.add_argument("--output", type=Path, default=DATA_FILE,
                        help="生成先。既存の同じファイルを前回データとして利用します。")
    args = parser.parse_args()
    previous, old_by_url = read_previous(args.output)
    data = build_data(previous, old_by_url)
    write_data(args.output, data)


if __name__ == "__main__":
    main()
