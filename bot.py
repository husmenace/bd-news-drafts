"""
Bangladesh news assistant for X (zero cost, no X API).
RSS feeds -> group duplicates -> score -> send best drafts to YOUR Telegram with a one-tap "Post on X" button.
You tap the button, X opens with the post pre-filled, you press Post. Takes ~5 seconds.
"""
import os, re, json, random, difflib, time, html, datetime as dt
from urllib.parse import quote
from pathlib import Path
import feedparser
import requests

STATE_FILE = Path("state.json")
QUOTES_FILE = Path("quotes.txt")

# ---- tuning (override with env vars / GitHub Actions variables) ----
MAX_PER_RUN = int(os.getenv("MAX_PER_RUN", "1"))       # drafts per scheduled run
MAX_PER_DAY = int(os.getenv("MAX_PER_DAY", "24"))      # drafts per day sent to you
MAX_AGE_MIN = int(os.getenv("MAX_AGE_MIN", "90"))
MIN_SCORE = float(os.getenv("MIN_SCORE", "2"))
QUOTE_CHANCE = float(os.getenv("QUOTE_CHANCE", "0.3"))
QUIET_START, QUIET_END = 0, 6                          # Bangladesh time: no drafts 00:00-06:00 unless BREAKING
CHANNEL = os.getenv("NOTIFY_CHANNEL", "ntfy").lower()    # ntfy | telegram | discord | email
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
DISCORD_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
EMAIL_TO = os.getenv("EMAIL_TO", "")


def channel_ready():
    return {
        "telegram": bool(TG_TOKEN and TG_CHAT),
        "ntfy": bool(NTFY_TOPIC),
        "discord": bool(DISCORD_URL),
        "email": bool(SMTP_USER and SMTP_PASS and EMAIL_TO),
    }.get(CHANNEL, False)


DRY_RUN = os.getenv("DRY_RUN", "1") == "1" or not channel_ready()

FEEDS = [
    ("Google News EN", "https://news.google.com/rss/search?q=Bangladesh+when:2h&hl=en-BD&gl=BD&ceid=BD:en"),
    ("Google News BN", "https://news.google.com/rss/search?q=%E0%A6%AC%E0%A6%BE%E0%A6%82%E0%A6%B2%E0%A6%BE%E0%A6%A6%E0%A7%87%E0%A6%B6+when:2h&hl=bn&gl=BD&ceid=BD:bn"),
    ("The Daily Star", "https://www.thedailystar.net/frontpage/rss.xml"),
    ("Prothom Alo", "https://en.prothomalo.com/feed"),
    ("Dhaka Tribune", "https://www.dhakatribune.com/articles.rss"),
    ("bdnews24", "https://bdnews24.com/feed"),
]

# Official YouTube channels of news outlets (free RSS):
# ("Name", "https://www.youtube.com/feeds/videos.xml?channel_id=UCxxxxxxxxxxxxxxxxxxxxxx")
VIDEO_FEEDS = []

HOT = {
    "killed": 3, "dead": 2, "death toll": 3, "earthquake": 4, "cyclone": 4, "flood": 3,
    "fire": 2, "blast": 3, "arrested": 2, "election": 3, "verdict": 3, "tribunal": 2,
    "curfew": 4, "internet shutdown": 3, "strike": 2, "hartal": 3, "protest": 2,
    "taka": 1, "dollar": 1, "inflation": 2, "budget": 2, "imf": 2, "world bank": 2,
    "cricket": 2, "bpl": 2, "tigers": 2, "advisor": 1, "prime minister": 2, "parliament": 2,
    "bnp": 1, "awami league": 1, "ec ": 1, "dhaka": 1, "rohingya": 2, "border": 1,
    "নিহত": 3, "ভূমিকম্প": 4, "ঘূর্ণিঝড়": 4, "বন্যা": 3, "আগুন": 2, "গ্রেপ্তার": 2,
    "নির্বাচন": 3, "রায়": 3, "হরতাল": 3, "কারফিউ": 4, "ডলার": 1, "ক্রিকেট": 2,
}
BREAKING_AT = 6
VIDEO_BONUS = 1.5


# ------------------------------------------------------------------ state
def load_state():
    s = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    s.setdefault("posted", [])
    s.setdefault("log", [])
    s.setdefault("quoted", [])
    return s


def save_state(s):
    s["posted"] = s["posted"][-400:]
    s["quoted"] = s["quoted"][-400:]
    cutoff = time.time() - 3 * 86400
    s["log"] = [t for t in s["log"] if t > cutoff]
    STATE_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=1))


# ------------------------------------------------------------------ fetching / ranking
def norm(t):
    return re.sub(r"[^\w\s]", "", t.lower()).strip()


def clean_title(title, source):
    title = re.sub(r"\s+", " ", title).strip()
    if " - " in title:
        head, tail = title.rsplit(" - ", 1)
        if len(tail) < 40:
            title, source = head, tail
    return title.strip(), source


def fetch():
    items, now = [], time.time()
    all_feeds = [(l, u, False) for l, u in FEEDS] + [(l, u, True) for l, u in VIDEO_FEEDS]
    for label, url, is_video in all_feeds:
        try:
            d = feedparser.parse(url)
        except Exception as e:
            print(f"[feed fail] {label}: {e}")
            continue
        if not d.entries:
            print(f"[feed empty] {label}")
            continue
        for e in d.entries[:30]:
            ts = time.mktime(e.published_parsed) if getattr(e, "published_parsed", None) else now
            if (now - ts) / 60 > MAX_AGE_MIN:
                continue
            src = e.get("source", {}).get("title") if isinstance(e.get("source"), dict) else None
            title, src = clean_title(e.get("title", ""), src or label)
            if len(title) < 20:
                continue
            items.append({"title": title, "source": src, "link": e.link, "ts": ts, "video": is_video})
    return items


def similar(a, b):
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio() > 0.62


def cluster(items):
    groups = []
    for it in items:
        for g in groups:
            if similar(it["title"], g[0]["title"]):
                g.append(it)
                break
        else:
            groups.append([it])
    return groups


def score(group):
    text = " ".join(i["title"].lower() for i in group)
    s = sum(w for k, w in HOT.items() if k in text)
    s += 2 * (len({i["source"] for i in group}) - 1)
    if any(i["video"] for i in group):
        s += VIDEO_BONUS
    newest = max(i["ts"] for i in group)
    s += max(0, 2 - (time.time() - newest) / 1800)
    return s


def pick_item(group):
    """Prefer a direct publisher link (X shows the real picture in the link card) and video items."""
    direct = [i for i in group if "news.google.com" not in i["link"]]
    pool = direct or group
    vids = [i for i in pool if i["video"]]
    return vids[0] if vids else sorted(pool, key=lambda i: len(i["title"]))[0]


# ------------------------------------------------------------------ composing
def compose(item, sc):
    h, src, link = item["title"], item["source"], item["link"]
    bangla = bool(re.search(r"[\u0980-\u09FF]", h))
    tag = "#বাংলাদেশ" if bangla else "#Bangladesh"

    if item["video"]:
        lead = "ভিডিও:" if bangla else random.choice(["WATCH:", "VIDEO:"])
        body = f"{lead} {h}"
    elif sc >= BREAKING_AT:
        lead = "ব্রেকিং:" if bangla else random.choice(["BREAKING:", "JUST IN:"])
        body = f"{lead} {h}"
    else:
        body = h

    options = [
        f"{body}\n\n{link}",
        f"{body}\n\n{link}",
        f"{body} ({src})\n\n{link}",
        f"{body}\n\nvia {src}\n{link}",
        f"{body} {tag}\n\n{link}",
    ]
    text = random.choice(options)
    while len(text.replace(link, "x" * 23)) > 280 and len(h) > 40:
        h = h[: h.rfind(" ")].rstrip(",:;") + "…"
        body = (body.split(":", 1)[0] + ": " + h) if (item["video"] or sc >= BREAKING_AT) else h
        text = f"{body}\n\n{link}"
    return text


# ------------------------------------------------------------------ delivery (ntfy / telegram / discord / email)
LONG_URL = 1500   # intent links longer than this are unreliable (Bangla text encodes large)


def deliver(text, buttons, title="Bangladesh news draft"):
    """text: plain text shown to you. buttons: [(label, url), ...]; the first is the main action."""
    try:
        if CHANNEL == "ntfy":
            payload = {"topic": NTFY_TOPIC, "title": title, "message": text}
            if buttons:
                payload["click"] = buttons[0][1]
                payload["actions"] = [{"action": "view", "label": l, "url": u} for l, u in buttons[:3]]
            r = requests.post(NTFY_SERVER, json=payload, timeout=20)
        elif CHANNEL == "telegram":
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": html.escape(text), "parse_mode": "HTML",
                      "reply_markup": {"inline_keyboard": [[{"text": l, "url": u}] for l, u in buttons]}},
                timeout=20)
        elif CHANNEL == "discord":
            links = "\n".join(f"[{l}]({u.replace(')', '%29')})" for l, u in buttons)
            r = requests.post(DISCORD_URL, json={"content": f"{text}\n\n{links}"[:1990]}, timeout=20)
        elif CHANNEL == "email":
            import smtplib
            from email.mime.text import MIMEText
            body = "<p>" + html.escape(text).replace("\n", "<br>") + "</p>" + "".join(
                f'<p><a href="{html.escape(u)}">{html.escape(l)}</a></p>' for l, u in buttons)
            msg = MIMEText(body, "html", "utf-8")
            msg["Subject"], msg["From"], msg["To"] = title, SMTP_USER, EMAIL_TO
            with smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=20) as smtp:
                smtp.login(SMTP_USER, SMTP_PASS)
                smtp.send_message(msg)
            return True
        else:
            print("unknown NOTIFY_CHANNEL:", CHANNEL)
            return False
    except Exception as e:
        print(f"{CHANNEL} delivery failed:", e)
        return False
    if r.status_code != 200:
        print(f"{CHANNEL} error:", r.status_code, r.text[:300])
        return False
    return True


def send_news_draft(text, article_link):
    intent = "https://x.com/intent/post?text=" + quote(text, safe="")
    if len(intent) <= LONG_URL:
        body, buttons = text, [("✅ Post on X", intent)]
    else:  # very long: copy-paste instead
        body = text + "\n\n(Long post: copy the text above, then paste it in X.)"
        buttons = [("✍️ Open X composer", "https://x.com/compose/post")]
    buttons.append(("🔗 Open article", article_link))
    return deliver(body, buttons)


# ------------------------------------------------------------------ quote / repost queue
QUOTE_LEADS = ["Official statement:", "Developing:", "Worth a read:", "Latest on this:", "More on this story:"]


def next_queued(state):
    """quotes.txt lines:  <tweet url> | optional comment      or     RT <tweet url>"""
    if not QUOTES_FILE.exists():
        return None
    for line in QUOTES_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        is_rt = line.upper().startswith("RT ")
        if is_rt:
            line = line[3:].strip()
        url, _, comment = line.partition("|")
        m = re.search(r"status/(\d+)", url)
        if not m or m.group(1) in state["quoted"]:
            continue
        return {"id": m.group(1), "rt": is_rt, "comment": comment.strip(), "url": url.strip()}
    return None


def send_quote(q):
    tweet_url = f"https://x.com/i/status/{q['id']}"
    open_btn = ("👀 Open original tweet", tweet_url)
    if q["rt"]:
        body = "🔁 Repost this tweet (tap, then confirm Repost in X):\n" + tweet_url
        buttons = [("🔁 Repost on X", f"https://x.com/intent/retweet?tweet_id={q['id']}"), open_btn]
    else:
        comment = q["comment"] or random.choice(QUOTE_LEADS)
        intent = f"https://x.com/intent/post?text={quote(comment, safe='')}&url={quote(tweet_url, safe='')}"
        body = f"💬 Quote post:\n{comment}\n\n(quotes {tweet_url})"
        buttons = [("✅ Quote on X", intent), open_btn]
    print("--- quote/repost ---\n" + body + "\n")
    return True if DRY_RUN else deliver(body, buttons, title="Quote/repost draft")


# ------------------------------------------------------------------ main
def bd_hour():
    return (dt.datetime.utcnow() + dt.timedelta(hours=6)).hour


def main():
    state = load_state()
    day_ago = time.time() - 86400
    room = MAX_PER_DAY - len([t for t in state["log"] if t > day_ago])
    if room <= 0:
        print("daily cap reached")
        return

    quiet = QUIET_START <= bd_hour() < QUIET_END
    groups = cluster(fetch())
    ranked = sorted(((score(g), g) for g in groups), key=lambda x: -x[0])
    sent = 0
    for sc, g in ranked:
        if sent >= min(MAX_PER_RUN, room) or sc < MIN_SCORE:
            break
        if quiet and sc < BREAKING_AT:
            continue
        if any(similar(g[0]["title"], p) for p in state["posted"]):
            continue
        item = pick_item(g)
        text = compose(item, sc)
        print(f"--- score {sc:.1f} ---\n{text}\n")
        if not DRY_RUN and not send_news_draft(text, item["link"]):
            break
        state["posted"].append(g[0]["title"])
        state["log"].append(time.time())
        sent += 1

    if sent < room and not quiet and random.random() < QUOTE_CHANCE:
        q = next_queued(state)
        if q and send_quote(q):
            state["quoted"].append(q["id"])
            state["log"].append(time.time())

    save_state(state)
    print(f"done. {'DRY RUN, ' if DRY_RUN else ''}{sent} draft(s)")


if __name__ == "__main__":
    import sys
    if "--check" in sys.argv:
        for label, url in FEEDS + VIDEO_FEEDS:
            d = feedparser.parse(url)
            print(("OK   " if d.entries else "FAIL ") + label, len(d.entries))
    elif "--test-notify" in sys.argv:
        ok = deliver("✅ Connection works. Drafts will appear here.", [], title="Test")
        print(f"channel={CHANNEL}:", "sent" if ok else "failed")
    else:
        main()
