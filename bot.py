"""텔레그램 채널 자동 뉴스 봇.

config.json 에 적힌 RSS 피드에서 새 기사를 가져와
제목 + 짧은 요약 + 원문 링크만 채널에 올립니다 (기사 전문은 복사하지 않음).
이미 올린 기사는 posted.json 에 기록해서 다시 올리지 않습니다.

환경변수(= GitHub Secrets):
  BOT_TOKEN  BotFather 에게 받은 봇 토큰
  CH_ENT, CH_SPORTS, CH_ISSUE  각 채널 주소 (예: @my_channel)
  DRY_RUN=1  실제로 보내지 않고 화면에만 출력 (시험용)
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "posted.json")
KEEP_PER_CHANNEL = 5000  # 채널별로 기억할 최근 기사 수
UA = "Mozilla/5.0 (compatible; news-channel-bot/1.0)"
DRY_RUN = os.environ.get("DRY_RUN") == "1"
COUPANG_DISCLOSURE = "이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다."
GENERIC_DISCLOSURE_EN = "Affiliate link: we may earn a small commission at no extra cost to you."
SOURCE_NAMES = {"www.yna.co.kr": "연합뉴스", "yna.co.kr": "연합뉴스"}
READ_MORE = {"ko": "원문 보기", "en": "Read more"}
PER_CHAT_GAP = 3.0  # 같은 채널에 연달아 보낼 때 최소 간격(초) - 텔레그램 속도 제한 대비


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def clean_text(raw):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def norm_title(title):
    # 같은 기사가 여러 피드에 나올 때 걸러내기 위한 키
    title = re.sub(r"\s+-\s+[^-]+$", "", title)  # 구글뉴스 " - 언론사" 꼬리 제거
    return re.sub(r"[^0-9a-zA-Z가-힣]", "", title).lower()


def parse_feed(data):
    root = ET.fromstring(data)
    items = []
    for it in root.iter("item"):
        title = clean_text(it.findtext("title"))
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        desc = clean_text(it.findtext("description"))
        source = clean_text(it.findtext("source"))
        if not source:
            m = re.search(r"\s+-\s+([^-]+)$", title)
            host = urllib.parse.urlparse(link).netloc
            source = m.group(1).strip() if m else SOURCE_NAMES.get(host, host)
        else:
            title = re.sub(r"\s+-\s+" + re.escape(source) + r"$", "", title)
        # 구글뉴스 설명은 제목 반복뿐이라 요약으로 쓰지 않음
        if "news.google.com" in link or norm_title(desc).startswith(norm_title(title)[:15]):
            desc = ""
        ts = 0.0
        pub = it.findtext("pubDate")
        if pub:
            try:
                ts = parsedate_to_datetime(pub).timestamp()
            except (TypeError, ValueError):
                pass
        image = ""
        for el in it:
            if el.tag.endswith("}content") or el.tag.endswith("}thumbnail") or el.tag == "enclosure":
                if (el.get("type") or "image").startswith("image") and el.get("url"):
                    image = el.get("url")
                    break
        items.append({"title": title, "link": link, "desc": desc, "source": source, "ts": ts, "image": image})
    return items


def shorten(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # 문장 끝에서 자르기
    for sep in (". ", "다. ", "다."):
        i = cut.rfind(sep)
        if i > limit * 0.5:
            return cut[: i + len(sep)].strip()
    return cut.rstrip() + "…"


def link_line(item, lang):
    """원문 주소. 기사 주소를 그대로 보여주되, 구글뉴스 중간 주소는 길고 지저분해서 글자 링크로."""
    e = html.escape
    url = item["link"]
    if "news.google.com" in url or len(url) > 120:
        label = "🔗 " + READ_MORE.get(lang, READ_MORE["en"])
        return f"<a href=\"{e(url, quote=True)}\">{label}</a>"
    return e(url)


def build_compact(ch, item):
    """참고 채널(단독·속보 콜렉터) 형식: [언론사] 제목 + 빈 줄 + 원문 주소. 사진·요약 없음."""
    e = html.escape
    lang = ch.get("lang", "ko")
    src = "블로그" if item.get("blog") and lang == "ko" else ("Blog" if item.get("blog") else item["source"])
    parts = [f"[{e(src)}] {e(item['title'])}", link_line(item, lang)]
    aff = ch.get("affiliate") or {}
    if aff.get("url"):
        label = aff.get("text") or ("오늘의 추천 상품 보러가기" if lang == "ko" else "Today's picks")
        disclosure = aff.get("disclosure") or (COUPANG_DISCLOSURE if lang == "ko" else GENERIC_DISCLOSURE_EN)
        parts.append(f"🛍 <a href=\"{e(aff['url'], quote=True)}\">{e(label)}</a>\n<i>{e(disclosure)}</i>")
    if ch.get("footer"):
        parts.append(ch["footer"])
    return "\n\n".join(parts)


def build_message(ch, item, summary_len):
    e = html.escape
    lang = ch.get("lang", "ko")
    parts = [f"{ch.get('emoji', '📰')} <b>{e(item['title'])}</b>"]
    if item["desc"]:
        parts.append(e(shorten(item["desc"], summary_len)))
    read_more = READ_MORE.get(lang, READ_MORE["en"])
    parts.append(f"📰 {e(item['source'])} · <a href=\"{e(item['link'], quote=True)}\">{read_more}</a>")
    aff = ch.get("affiliate") or {}
    if aff.get("url"):
        default_label = "오늘의 추천 상품 보러가기" if lang == "ko" else "Today's picks"
        label = aff.get("text") or default_label
        disclosure = aff.get("disclosure") or (COUPANG_DISCLOSURE if lang == "ko" else GENERIC_DISCLOSURE_EN)
        parts.append(f"🛍 <a href=\"{e(aff['url'], quote=True)}\">{e(label)}</a>\n<i>{e(disclosure)}</i>")
    if ch.get("footer"):
        parts.append(ch["footer"])  # 제휴 링크 등 (HTML 허용)
    return "\n\n".join(parts)


def build_blog_message(ch, blog, item, summary_len):
    """뉴스 사이사이에 섞어 올리는 내 블로그 글."""
    e = html.escape
    lang = ch.get("lang", "ko")
    parts = [f"📝 <b>{e(item['title'])}</b>"]
    if item["desc"]:
        parts.append(e(shorten(item["desc"], summary_len)))
    cta = blog.get("cta") or ("👉 블로그에서 전체 글 보기" if lang == "ko" else "👉 Read the full post on our blog")
    parts.append(f"<a href=\"{e(item['link'], quote=True)}\">{e(cta)}</a>")
    return "\n\n".join(parts)


def pick_blog_item(items, last, now, min_gap_hours):
    """가장 오래전에 올렸던(또는 아직 안 올린) 블로그 글 하나를 고름. 같은 글은 min_gap 시간 안에 다시 안 올림."""
    ok = [it for it in items if now - last.get(it["link"], 0) >= min_gap_hours * 3600]
    if not ok:
        return None
    return min(ok, key=lambda it: (last.get(it["link"], 0), -it["ts"]))


BANNER_BASE = "https://raw.githubusercontent.com/BelleBelle777/news-bot/main/images/"


def preview_url(key, item):
    """글 위에 크게 보일 미리보기 주소.
    기사 주소를 바로 아는 경우(연합뉴스 등)는 기사 미리보기(대표 사진)를,
    구글뉴스처럼 중간 주소라 사진이 안 나오는 경우는 채널 배너 이미지를 씁니다."""
    if item.get("image"):
        return item["image"]  # 피드에 들어 있는 기사 대표 사진
    if "news.google.com" in item["link"]:
        return BANNER_BASE + key + ".jpg"
    return item["link"]


def send(token, chat_id, text, preview=None, no_preview=False):
    if DRY_RUN:
        print(f"--- [{chat_id}] ---\n{text}\n")
        return True
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": json.dumps(
            {"is_disabled": True} if no_preview else
            {"url": preview, "prefer_large_media": True, "show_above_text": True}
            if preview else {"prefer_large_media": True, "show_above_text": True}
        ),
    }).encode()
    for attempt in range(3):
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r).get("ok", False)
        except urllib.error.HTTPError as err:
            body = err.read().decode(errors="replace")
            if err.code == 429:  # 너무 빠름: 텔레그램이 알려준 시간만큼 쉬고 재시도
                try:
                    wait = json.loads(body)["parameters"]["retry_after"]
                except (ValueError, KeyError):
                    wait = 5
                time.sleep(min(wait, 30) + 1)
                continue
            print(f"  ! 텔레그램 오류 {err.code}: {body}", file=sys.stderr)
            return False
        except Exception as err:  # 일시적인 네트워크 끊김
            print(f"  ! 전송 재시도 ({err})", file=sys.stderr)
            time.sleep(3)
    return False


def fetch_all(urls):
    """모든 피드를 동시에 받아오기 (채널이 많아도 실행 시간이 짧게)."""
    def one(url):
        try:
            return url, parse_feed(fetch(url)), None
        except Exception as err:  # 피드 하나가 죽어도 나머지는 계속
            return url, [], err
    with ThreadPoolExecutor(max_workers=16) as pool:
        return {url: (items, err) for url, items, err in pool.map(one, sorted(set(urls)))}


def main():
    cfg = load_json(CONFIG_PATH, None)
    if not cfg:
        sys.exit("config.json 을 읽을 수 없습니다")
    state = load_json(STATE_PATH, {})
    token = os.environ.get("BOT_TOKEN", "")
    if not token and not DRY_RUN:
        sys.exit("BOT_TOKEN 이 없습니다 (GitHub Secrets 에 넣어 주세요)")
    blocked = cfg.get("blocked_words", [])
    max_posts = cfg.get("max_posts_per_run", 2)
    first_run_cutoff = time.time() - 3 * 3600  # 처음 실행 때는 최근 3시간 기사만
    max_age_cutoff = time.time() - cfg.get("max_age_hours", 12) * 3600
    queue = []
    active = {}
    for key, ch in cfg["channels"].items():
        chat_id = os.environ.get(ch.get("chat_secret", ""), "").strip() or ch.get("chat_id", "")
        if not chat_id:
            print(f"[{key}] 채널 주소가 비어 있어 건너뜁니다")
            continue
        active[key] = (ch, chat_id)
    blogs = cfg.get("blogs", {})
    blog_urls = [blogs[ch["blog"]]["feed"] for ch, _ in active.values()
                 if ch.get("blog") and blogs.get(ch["blog"], {}).get("feed")]
    feeds = fetch_all(list(dict.fromkeys([u for ch, _ in active.values() for u in ch["feeds"]] + blog_urls)))
    blog_state = state.setdefault("_blog", {})
    now = time.time()

    for key, (ch, chat_id) in active.items():
        seen = state.get(key, [])
        seen_set = set(seen)
        first_run = not seen

        items, titles = [], set()
        for url in ch["feeds"]:
            feed_items, err = feeds.get(url, ([], None))
            if err:
                print(f"[{key}] 피드 실패 {url}: {err}", file=sys.stderr)
            for it in feed_items:
                nt = norm_title(it["title"])
                if nt in titles:
                    continue
                titles.add(nt)
                items.append(it)

        fresh = []
        for it in items:
            nt = norm_title(it["title"])
            if nt in seen_set or it["link"] in seen_set:
                continue
            if any(w in it["title"] or w in it["desc"] for w in blocked):
                continue
            if it["ts"] and it["ts"] < max_age_cutoff:
                continue  # 너무 오래된 기사는 속보 채널에 맞지 않아 건너뜀
            if first_run and it["ts"] and it["ts"] < first_run_cutoff:
                seen.append(nt)  # 오래된 기사는 올리지 않고 본 것으로 처리
                seen_set.add(nt)
                continue
            fresh.append(it)

        # 최신 기사 우선, 올릴 때는 오래된 것부터 (채널에서 시간순으로 보이게)
        fresh.sort(key=lambda x: x["ts"], reverse=True)
        to_post = list(reversed(fresh[: ch.get("max_posts_per_run", max_posts)]))

        # 내 블로그 글 섞기: 뉴스 blog_every 개마다 블로그 글 1개
        blog = blogs.get(ch.get("blog", ""), {})
        if blog.get("feed") and to_post:
            meta = blog_state.setdefault(key, {"since": 0, "last": {}})
            meta["since"] += len(to_post)
            if meta["since"] >= ch.get("blog_every", cfg.get("blog_every", 6)):
                b_items, _ = feeds.get(blog["feed"], ([], None))
                pick = pick_blog_item(b_items, meta["last"], now, cfg.get("blog_repeat_hours", 24))
                if pick:
                    to_post.insert(len(to_post) // 2, dict(pick, blog=True))
                    meta["since"] = 0
        queue.append((key, ch, chat_id, seen, to_post, len(fresh)))

    # 채널들을 번갈아 보내서 채널마다 간격을 두면서 전체 실행 시간은 짧게
    posted = {q[0]: 0 for q in queue}
    last_sent = {}
    i = 0
    while any(q[4] for q in queue):
        key, ch, chat_id, seen, items, _ = queue[i % len(queue)]
        i += 1
        if not items:
            continue
        wait = last_sent.get(chat_id, 0) + PER_CHAT_GAP - time.time()
        if wait > 0 and not DRY_RUN:
            time.sleep(wait)
        it = items.pop(0)
        style = ch.get("style", cfg.get("style", "card"))
        if style == "compact":
            text, preview = build_compact(ch, it), None
        elif it.get("blog"):
            blog = blogs[ch["blog"]]
            text, preview = build_blog_message(ch, blog, it, cfg.get("summary_length", 140)), it["link"]
        else:
            text, preview = build_message(ch, it, cfg.get("summary_length", 140)), preview_url(key, it)
        if send(token, chat_id, text, preview, no_preview=(style == "compact")):
            if it.get("blog"):
                blog_state[key]["last"][it["link"]] = time.time()
            else:
                seen.append(norm_title(it["title"]))
            posted[key] += 1
        last_sent[chat_id] = time.time()
        if not DRY_RUN:
            time.sleep(0.1)
    for key, ch, chat_id, seen, _, n_fresh in queue:
        print(f"[{key}] 새 기사 {n_fresh}개 중 {posted[key]}개 게시")
        state[key] = seen[-KEEP_PER_CHANNEL:]

    if not DRY_RUN:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=0)


if __name__ == "__main__":
    main()
