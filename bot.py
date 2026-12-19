"""
Bangladesh news desk for X (free, you tap to post).

Every few minutes: RSS feeds -> group duplicate stories -> score -> pick the best ->
  1) a POST DRAFT in fresh Bangla (written by a free Gemini model, facts checked) with the real article link
     (so X shows the article's picture) and the photo sent along for you,
  2) a REPLY PACK: 3 reply drafts for other people's tweets about the story + a follow-up for your own post
     + a one-tap "find tweets to reply under" search,
and, from reply_targets.txt, REPLY DRAFTS for specific tweets you want to reply to.
You tap to post. No X API needed.
"""
import os, re, json, random, difflib, time, html, datetime as dt
from urllib.parse import quote
from pathlib import Path
import feedparser
import requests

STATE_FILE = Path("state.json")
QUOTES_FILE = Path("quotes.txt")
TARGETS_FILE = Path("reply_targets.txt")
UA = {"User-Agent": "Mozilla/5.0 (compatible; BDNewsDesk/3.0)"}

# ---- tuning (override with env vars / GitHub Actions variables) ----
MAX_PER_RUN = int(os.getenv("MAX_PER_RUN", "1"))
MAX_PER_DAY = int(os.getenv("MAX_PER_DAY", "30"))
MIN_GAP_MIN = int(os.getenv("MIN_GAP_MIN", "40"))             # spread drafts out; breaking news ignores this
MAX_AGE_MIN = int(os.getenv("MAX_AGE_MIN", "180"))
MIN_SCORE = float(os.getenv("MIN_SCORE", "1"))
QUOTE_CHANCE = float(os.getenv("QUOTE_CHANCE", "0.3"))
OUTPUT_LANG = os.getenv("OUTPUT_LANG", "bn")                  # bn | en
REPLY_PACK = os.getenv("REPLY_PACK", "1") == "1"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")   # kept as a later fallback
# Fast models first (the bigger Flash model was too slow and timed out), then fallbacks.
AI_MODELS = [m.strip() for m in os.getenv("AI_MODELS", "gemini-3.5-flash-lite,gemini-3.1-flash-lite").split(",") if m.strip()]
for _m in (GEMINI_MODEL, "gemini-3.6-flash"):
    if _m and _m not in AI_MODELS:
        AI_MODELS.append(_m)
GEMINI_TIMEOUT = int(os.getenv("GEMINI_TIMEOUT", "50"))
LOOP_MINUTES = float(os.getenv("LOOP_MINUTES", "0"))          # >0: keep running this long (see workflow)
LOOP_INTERVAL_MIN = float(os.getenv("LOOP_INTERVAL_MIN", "5"))
QUIET_START, QUIET_END = 0, 6                                 # Bangladesh time; breaking news still sent

# ---- delivery channel ----
CHANNEL = os.getenv("NOTIFY_CHANNEL", "ntfy").lower()          # ntfy | telegram | discord | email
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
# Official YouTube channels (free RSS): ("Name", "https://www.youtube.com/feeds/videos.xml?channel_id=UC...")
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
LONG_URL = 1500


# ------------------------------------------------------------------ state
KEYS = ("posted", "log", "quoted", "replied")
SUFFIX = "_dry" if DRY_RUN else ""      # practice runs keep their own memory and never use up the live limits


def load_state():
    full = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    s = {k: full.setdefault(k + SUFFIX, []) for k in KEYS}
    s["_full"] = full
    return s


def save_state(s):
    full = s["_full"]
    cutoff = time.time() - 3 * 86400
    for k in KEYS:
        items = s[k][-400:]
        if k == "log":
            items = [t for t in items if t > cutoff]
        full[k + SUFFIX] = items
    STATE_FILE.write_text(json.dumps(full, ensure_ascii=False, indent=1))


# ------------------------------------------------------------------ fetching / ranking
def norm(t):
    return re.sub(r"[^\w\s]", "", t.lower()).strip()


def strip_tags(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def clean_title(title, source):
    title = re.sub(r"\s+", " ", title).strip()
    if " - " in title:
        head, tail = title.rsplit(" - ", 1)
        if len(tail) < 40:
            title, source = head, tail
    return title.strip(), source


def entry_image(e):
    for key in ("media_content", "media_thumbnail"):
        for m in e.get(key) or []:
            u = m.get("url", "")
            if u and (m.get("medium") == "image" or re.search(r"\.(jpe?g|png|webp)(\?|$)", u, re.I) or key == "media_thumbnail"):
                return u
    for group in (e.get("enclosures") or [], e.get("links") or []):
        for l in group:
            if str(l.get("type", "")).startswith("image/") and l.get("href"):
                return l["href"]
    body = e.get("summary", "") or ((e.get("content") or [{}])[0].get("value", ""))
    m = re.search(r'<img[^>]+src=["\']([^"\']+)', body or "", re.I)
    return m.group(1) if m else None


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
            summ = strip_tags(e.get("summary", ""))
            if summ.lower().startswith(title.lower()[:40]) or "news.google.com" in e.link:
                summ = ""        # Google News summaries are just link lists
            items.append({"title": title, "source": src, "link": e.link, "ts": ts, "video": is_video,
                          "summary": summ[:500], "image": entry_image(e)})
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
    direct = [i for i in group if "news.google.com" not in i["link"]]
    pool = direct or group
    vids = [i for i in pool if i["video"]]
    return vids[0] if vids else sorted(pool, key=lambda i: len(i["title"]))[0]


# ------------------------------------------------------------------ links and pictures
def resolve_google(url):
    """Best effort: turn a news.google.com redirect link into the publisher's real URL."""
    import base64
    from urllib.parse import urlparse
    try:
        path = urlparse(url).path.split("/")
        gid = path[-1]
        raw = base64.urlsafe_b64decode(gid + "=" * (-len(gid) % 4))
        # legacy format: the URL is embedded in the id
        m = re.search(rb"https?://[\x21-\x7e]+", raw)
        if m and b"AU_yqL" not in raw:
            return m.group(0).decode("ascii", "ignore")
        # new format: ask Google's own endpoint
        page = requests.get(f"https://news.google.com/rss/articles/{gid}", headers=UA, timeout=15).text
        sg = re.search(r'data-n-a-sg="([^"]+)"', page)
        ts = re.search(r'data-n-a-ts="([^"]+)"', page)
        if not (sg and ts):
            return None
        inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                 f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{gid}",{ts.group(1)},"{sg.group(1)}"]')
        req = json.dumps([[["Fbv4je", inner]]])
        r = requests.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                          headers={"content-type": "application/x-www-form-urlencoded;charset=UTF-8", **UA},
                          data="f.req=" + quote(req), timeout=15)
        parsed = json.loads(r.text.split("\n\n")[1][:-2])
        return json.loads(parsed[0][2])[1]
    except Exception as e:
        print("google link resolve failed:", e)
        return None


def real_link(link):
    if "news.google.com" in link:
        return resolve_google(link) or link
    return link


def og_image(url):
    try:
        r = requests.get(url, timeout=12, headers=UA)
        page = r.text[:250000]
        m = (re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', page, re.I)
             or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', page, re.I))
        return html.unescape(m.group(1)) if m else None
    except Exception as e:
        print("og:image fetch failed:", e)
        return None


def find_image(group, item):
    ordered = [item] + [i for i in group if i is not item]
    for i in ordered:
        if i.get("image"):
            return i["image"]
    if "news.google.com" not in item["link"]:
        return og_image(item["link"])
    return None


# ------------------------------------------------------------------ AI writing (free Gemini) + fact guard
BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
             "ten": 10, "eleven": 11, "twelve": 12, "twenty": 20, "thirty": 30, "fifty": 50, "hundred": 100,
             "এক": 1, "দুই": 2, "তিন": 3, "চার": 4, "পাঁচ": 5, "ছয়": 6, "সাত": 7, "আট": 8, "নয়": 9, "দশ": 10}
STYLES = [
    "Lead with the key number or fact.",
    "Lead with the place where it happened.",
    "Lead with the person or institution involved.",
    "Use two short sentences instead of one long one.",
    "Open with what changed, or what happens next.",
    "Start with the consequence for ordinary people.",
]


def nums(s):
    s = (s or "").translate(BN_DIGITS)
    return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,]*\.?\d*", s)}


def allowed_numbers(material):
    ok = nums(material)
    low = material.lower()
    for w, v in NUM_WORDS.items():
        if w in low:
            ok.add(str(v))
    return ok


def bangla_ratio(s):
    letters = re.findall(r"[^\W\d_]", s)
    return (len(re.findall(r"[\u0980-\u09FF]", s)) / len(letters)) if letters else 0


def parse_json(text):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        return json.loads(m.group(0)) if m else None


_dead_models = set()      # models that timed out or do not exist; skipped for the rest of this job
_no_thinking_cfg = set()  # models that rejected the "thinking" setting
LAST_MODEL = [None]


def _gemini_once(model, key, system, user, thinking):
    cfg = {"temperature": 0.85, "maxOutputTokens": 4096, "responseMimeType": "application/json"}
    if thinking:
        cfg["thinkingConfig"] = {"thinkingLevel": "low"}   # faster answers
    body = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": cfg}
    return requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                         json=body, headers={"x-goog-api-key": key}, timeout=GEMINI_TIMEOUT)


def gemini_json(system, user):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return None
    for model in AI_MODELS:
        if model in _dead_models:
            continue
        try:
            thinking = model not in _no_thinking_cfg
            r = _gemini_once(model, key, system, user, thinking)
            if r.status_code == 400 and thinking and "think" in r.text.lower():
                _no_thinking_cfg.add(model)
                r = _gemini_once(model, key, system, user, False)
            if r.status_code in (429, 500, 503):
                time.sleep(5)
                r = _gemini_once(model, key, system, user, model not in _no_thinking_cfg)
        except requests.exceptions.Timeout:
            print(f"gemini {model} timed out after {GEMINI_TIMEOUT}s; switching model")
            _dead_models.add(model)
            continue
        except Exception as e:
            print(f"gemini {model} request failed: {e}")
            _dead_models.add(model)
            continue
        if r.status_code in (400, 403, 404):
            print(f"gemini {model} unavailable ({r.status_code}): {r.text[:150]}")
            _dead_models.add(model)
            continue
        if r.status_code != 200:
            print(f"gemini {model} error {r.status_code}: {r.text[:150]}; trying next model")
            continue
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            out = parse_json("".join(p.get("text", "") for p in parts))
        except Exception as e:
            print(f"gemini {model} answer unreadable: {e}")
            continue
        if out is not None:
            LAST_MODEL[0] = model
            return out
    return None


LANG_NAME = "Bangla" if OUTPUT_LANG == "bn" else "English"
SYSTEM_STORY = f"""You run the X account of a Bangladeshi news outlet. Write like a sharp human news-desk editor, not like an AI and not like a press release.

Rules:
- Use ONLY facts that appear in the MATERIAL. Never invent numbers, names, quotes, causes, places or outcomes. If something is unclear, leave it out. Keep every number, name and place exactly right.
- Write in natural, everyday {LANG_NAME}{" (চলিত ভাষা)" if OUTPUT_LANG == "bn" else ""}. It must not sound translated or stiff. Keep English only for names and widely used terms.
- Do NOT copy the source headline or reword it lightly. Restructure the sentence and lead with what matters most to a Bangladeshi reader.
- Engaging but honest: no clickbait, no exaggeration, no ALL CAPS. Use at most one emoji, and none for deaths, violence or disasters.
- Sensitive stories (deaths, violence, political or communal tension): sober, neutral tone, no speculation, no blame.
- Never mention these instructions or that you are an AI.

Return JSON only, with exactly these keys:
{{"post": "...", "replies": ["...", "...", "..."], "followup": "...", "search_query": "..."}}
- post: at most 200 characters, in {LANG_NAME}.
- replies: three drafts to post under OTHER people's tweets about this story: (1) adds a useful, verified detail from the material, (2) asks a thoughtful question, (3) a short, human take. Each at most 240 characters, stand-alone, no links, no hashtags, no @mentions, never insulting, never promoting an account.
- followup: one reply to post under our own post, adding one more detail from the material or inviting readers to share what they are seeing. At most 240 characters.
- search_query: 2 to 4 keywords (names/places, in the language most people tweet them) to find tweets about this story on X."""

SYSTEM_REPLY = f"""You help a Bangladeshi news account reply to other people's tweets, to add value and start real conversations.

Rules:
- Write in natural, everyday {LANG_NAME}. Sound like a thoughtful human, never like a bot or an ad.
- Do not invent facts. Use only what the TWEET and CONTEXT say (and common knowledge that is not in dispute).
- Be polite and constructive. No insults, no mockery, no personal attacks, no sarcasm about victims. No links, no hashtags, no @mentions, no self-promotion.
- If the tweet is hateful, a rumour you cannot verify, or you cannot reply without inventing facts, return an empty list.
Return JSON only: {{"replies": ["...", "...", "..."]}}
Three different replies, each at most 240 characters: (1) adds context or a useful detail, (2) a thoughtful question, (3) a short human reaction."""


def check_text(s, material, titles, limit):
    """Return None if the text is fine, otherwise the reason it was rejected."""
    if not s:
        return "it was empty"
    if len(s) > limit:
        return f"it was too long ({len(s)} characters, the maximum is {limit})"
    if OUTPUT_LANG == "bn" and bangla_ratio(s) < 0.6:
        return "it must be written mostly in Bangla script"
    extra = nums(s) - allowed_numbers(material)
    if extra:
        return f"it contained numbers that are not in the material: {sorted(extra)}"
    if any(difflib.SequenceMatcher(None, norm(s), norm(t)).ratio() > 0.8 for t in titles):
        return "it was too close to the source headline"
    return None


def material_for(group):
    seen, lines = set(), []
    for i in sorted(group, key=lambda i: i["ts"]):
        if i["source"] in seen:
            continue
        seen.add(i["source"])
        line = f"- [{i['source']}] {i['title']}"
        if i.get("summary"):
            line += f" - {i['summary'][:350]}"
        lines.append(line)
        if len(lines) >= 4:
            break
    return "\n".join(lines)


def llm_story(group, sc):
    material = material_for(group)
    extra = "This is major breaking news; you may start the post with the word for BREAKING." if sc >= BREAKING_AT else \
        "Do not use the word BREAKING."
    base = f"MATERIAL:\n{material}\n\nStyle for this one: {random.choice(STYLES)}\n{extra}"
    titles = [i["title"] for i in group]
    feedback = ""
    for attempt in (1, 2):
        out = gemini_json(SYSTEM_STORY, base + feedback)
        if not isinstance(out, dict):
            print(f"AI attempt {attempt}: no usable answer from Gemini (see 'gemini error' above if any)")
            continue
        post = str(out.get("post", "")).strip()
        reason = check_text(post, material, titles, 230)
        if reason:
            print(f"AI attempt {attempt} rejected: {reason} | {post[:100]}")
            feedback = f"\n\nYour previous post was rejected because {reason}. Write it again and fix exactly that."
            continue
        reps = [str(r).strip() for r in (out.get("replies") or [])
                if check_text(str(r).strip(), material, [], 260) is None]
        fu = str(out.get("followup", "")).strip()
        return {"post": post, "replies": reps[:3],
                "followup": fu if check_text(fu, material, [], 260) is None else "",
                "query": str(out.get("search_query", "")).strip()}
    return None


# ------------------------------------------------------------------ composing
def fallback_compose(item, sc):
    h, src, link = item["title"], item["source"], item["link"]
    bangla = bool(re.search(r"[\u0980-\u09FF]", h))
    tag = "#বাংলাদেশ" if bangla else "#Bangladesh"
    if sc >= BREAKING_AT:
        h = f"{'ব্রেকিং:' if bangla else 'BREAKING:'} {h}"
    fmt = random.choice(["{b}\n\n{l}", "{b} ({s})\n\n{l}", "{b}\n\nvia {s}\n{l}", "{b} {t}\n\n{l}"])
    while True:
        text = fmt.format(b=h, s=src, l=link, t=tag)
        if len(text.replace(link, "x" * 23)) <= 280 or len(h) <= 40:
            return text
        h = h[: h.rfind(" ")].rstrip(",:;") + "…"


def assemble_post(item, post, link):
    credit = "সূত্র" if re.search(r"[\u0980-\u09FF]", post) else "via"
    sep = ": " if credit == "সূত্র" else " "
    text = f"{post}\n\n{credit}{sep}{item['source']}\n{link}"
    while len(text.replace(link, "x" * 23)) > 280:
        if "\n\n" + credit in text:
            text = f"{post}\n\n{link}"
            continue
        post = post[: post.rfind(" ")].rstrip(",:;") + "…"
        text = f"{post}\n\n{link}"
    return text


# ------------------------------------------------------------------ delivery (ntfy / telegram / discord / email)
def deliver(text, buttons, title="Bangladesh news draft", image=None, copyables=None):
    """buttons: [(label, url)], first is the main action. copyables: texts you can copy with one tap."""
    copyables = copyables or []
    try:
        if CHANNEL == "ntfy":
            payload = {"topic": NTFY_TOPIC, "title": title, "message": text}
            if buttons:
                payload["click"] = buttons[0][1]
            if copyables:
                payload["actions"] = [{"action": "copy", "label": f"Copy reply {i+1}", "value": c}
                                      for i, c in enumerate(copyables[:3])]
            elif buttons:
                payload["actions"] = [{"action": "view", "label": l, "url": u} for l, u in buttons[:3]]
            if image:
                payload["attach"] = image
                payload["filename"] = "photo.jpg"
            r = requests.post(NTFY_SERVER, json=payload, timeout=20)
        elif CHANNEL == "telegram":
            body = html.escape(text)
            for c in copyables:
                body += f"\n\n<code>{html.escape(c)}</code>"
            markup = {"inline_keyboard": [[{"text": l, "url": u}] for l, u in buttons]}
            r = None
            if image and len(body) < 1000:
                r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                                  json={"chat_id": TG_CHAT, "photo": image, "caption": body,
                                        "parse_mode": "HTML", "reply_markup": markup}, timeout=30)
            if r is None or r.status_code != 200:
                r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                                  json={"chat_id": TG_CHAT, "text": body[:4000], "parse_mode": "HTML",
                                        "reply_markup": markup}, timeout=20)
        elif CHANNEL == "discord":
            body = text + "".join(f"\n```\n{c}\n```" for c in copyables)
            links = "\n".join(f"[{l}]({u.replace(')', '%29')})" for l, u in buttons)
            payload = {"content": f"**{title}**\n{body}\n\n{links}"[:1990]}
            if image:
                payload["embeds"] = [{"image": {"url": image}}]
            r = requests.post(DISCORD_URL, json=payload, timeout=20)
        elif CHANNEL == "email":
            import smtplib
            from email.mime.text import MIMEText
            body = "<p>" + html.escape(text).replace("\n", "<br>") + "</p>"
            body += "".join(f"<pre>{html.escape(c)}</pre>" for c in copyables)
            if image:
                body += f'<p><img src="{html.escape(image)}" style="max-width:100%"></p>'
            body += "".join(f'<p><a href="{html.escape(u)}">{html.escape(l)}</a></p>' for l, u in buttons)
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


def send_post_draft(text, article_link, image, title):
    intent = "https://x.com/intent/post?text=" + quote(text, safe="")
    if len(intent) <= LONG_URL:
        body, buttons = text, [("✅ Post on X", intent)]
    else:
        body = text + "\n\n(Long post: copy the text above, then paste it in X.)"
        buttons = [("✍️ Open X composer", "https://x.com/compose/post")]
    buttons.append(("🔗 Open article", article_link))
    return deliver(body, buttons, title=title, image=image)


def send_reply_pack(ai, post):
    if not ai["replies"] and not ai["followup"]:
        return True
    query = ai["query"] or post[:40]
    search = "https://x.com/search?q=" + quote(query, safe="") + "&src=typed_query&f=top"
    lines = ["Post these under other people's tweets about this story (tap Copy, open the tweet, paste):"]
    for i, r in enumerate(ai["replies"], 1):
        lines.append(f"{i}) {r}")
    if ai["followup"]:
        lines.append("↩️ Follow-up under YOUR OWN post:\n" + ai["followup"])
    text = "\n\n".join(lines)
    print("--- reply pack ---\n" + text + "\n")
    if DRY_RUN:
        return True
    return deliver(text, [("🔎 Find tweets to reply under", search)], title="💬 Reply ideas",
                   copyables=ai["replies"])


# ------------------------------------------------------------------ quote / repost queue + reply desk
QUOTE_LEADS = ["Official statement:", "Developing:", "Worth a read:", "Latest on this:", "More on this story:"]


def next_from_file(path, state_key, state):
    """lines:  <tweet url> | optional comment/context      or     RT <tweet url>"""
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        is_rt = line.upper().startswith("RT ")
        if is_rt:
            line = line[3:].strip()
        url, _, extra = line.partition("|")
        m = re.search(r"status/(\d+)", url)
        if not m or m.group(1) in state[state_key]:
            continue
        return {"id": m.group(1), "rt": is_rt, "comment": extra.strip(), "url": url.strip()}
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


def tweet_text(tweet_url):
    for base in ("https://publish.x.com/oembed", "https://publish.twitter.com/oembed"):
        try:
            r = requests.get(base, params={"url": tweet_url, "omit_script": "1"}, timeout=15, headers=UA)
            if r.status_code == 200:
                j = r.json()
                m = re.search(r"<p[^>]*>(.*?)</p>", j.get("html", ""), re.S)
                if m:
                    return strip_tags(m.group(1)), j.get("author_name", "")
        except Exception as e:
            print("oembed failed:", e)
    return None, ""


def send_reply_desk(t):
    tweet_url = f"https://x.com/i/status/{t['id']}"
    text, author = tweet_text(tweet_url)
    context = t["comment"]
    if not text and not context:
        print(f"could not read tweet {t['id']}; add context after a | in reply_targets.txt")
        return True   # mark as handled so it does not retry forever
    material = f"TWEET{(' by ' + author) if author else ''}: {text or '(unavailable)'}\nCONTEXT: {context or '(none)'}"
    out = gemini_json(SYSTEM_REPLY, material)
    reps = []
    if isinstance(out, dict):
        reps = [str(r).strip() for r in out.get("replies", [])
                if str(r).strip() and len(str(r).strip()) <= 260 and
                (OUTPUT_LANG != "bn" or bangla_ratio(str(r)) >= 0.6)][:3]
    if not reps:
        print(f"no safe reply drafts for tweet {t['id']}")
        return True
    msg = f"↩️ Reply drafts for {author or 'this tweet'}:\n\"{(text or context)[:200]}\"\n\n" + \
          "\n\n".join(f"{i}) {r}" for i, r in enumerate(reps, 1))
    print("--- reply desk ---\n" + msg + "\n")
    if DRY_RUN:
        return True
    buttons = [(f"↩️ Reply {i}", f"https://x.com/intent/post?in_reply_to={t['id']}&text=" + quote(r, safe=""))
               for i, r in enumerate(reps, 1)]
    return deliver(msg, [("👀 Open tweet", tweet_url)] + buttons if CHANNEL != "ntfy" else
                   [("👀 Open tweet", tweet_url)] + buttons[:2], title="↩️ Reply desk")


# ------------------------------------------------------------------ main
def bd_hour():
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=6)).hour


def main():
    state = load_state()
    day_ago = time.time() - 86400
    used = len([t for t in state["log"] if t > day_ago])
    room = MAX_PER_DAY - used
    quiet = QUIET_START <= bd_hour() < QUIET_END

    # reply desk first: replies are the priority
    if not quiet:
        t = next_from_file(TARGETS_FILE, "replied", state)
        if t and send_reply_desk(t):
            state["replied"].append(t["id"])

    if room <= 0:
        print(f"daily cap reached ({used} drafts in the last 24h, cap is {MAX_PER_DAY}). "
              f"Raise it with the MAX_PER_DAY setting or wait.")
        save_state(state)
        return

    items = fetch()
    groups = cluster(items)
    ranked = sorted(((score(g), g) for g in groups), key=lambda x: -x[0])
    print(f"found {len(items)} recent items in {len(groups)} stories | top scores: "
          f"{[round(sc, 1) for sc, _ in ranked[:5]]} | MIN_SCORE={MIN_SCORE} | quiet hours={quiet} | "
          f"already sent={len(state['posted'])}")
    sent = 0
    last_sent = max(state["log"], default=0)
    for sc, g in ranked:
        if sent >= min(MAX_PER_RUN, room) or sc < MIN_SCORE:
            break
        wait = MIN_GAP_MIN * 60 - (time.time() - last_sent)
        if sc < BREAKING_AT and wait > 0:
            print(f"spacing drafts out: next normal draft in about {int(wait / 60) + 1} min (breaking news ignores this)")
            break
        if quiet and sc < BREAKING_AT:
            print("skipped (quiet hours, not breaking):", g[0]["title"][:70])
            continue
        if any(similar(g[0]["title"], p) for p in state["posted"]):
            print("skipped (already sent):", g[0]["title"][:70])
            continue

        item = dict(pick_item(g))
        item["link"] = real_link(item["link"])
        image = find_image(g, item)
        ai = llm_story(g, sc)
        if ai:
            text, title = assemble_post(item, ai["post"], item["link"]), "📰 Post draft"
        else:
            text, title = fallback_compose(item, sc), "📰 Post draft ⚠️ not rewritten"
        print(f"--- score {sc:.1f} | image={'yes' if image else 'no'} | ai={'yes' if ai else 'no'} ---\n{text}\n")
        if not DRY_RUN:
            if not send_post_draft(text, item["link"], image, title):
                break
            if ai and REPLY_PACK:
                send_reply_pack(ai, ai["post"])
        elif ai and REPLY_PACK:
            send_reply_pack(ai, ai["post"])
        state["posted"].append(g[0]["title"])
        state["log"].append(time.time())
        sent += 1

    if sent < room and not quiet and random.random() < QUOTE_CHANCE:
        q = next_from_file(QUOTES_FILE, "quoted", state)
        if q and send_quote(q):
            state["quoted"].append(q["id"])
            state["log"].append(time.time())

    save_state(state)
    print(f"done. {'DRY RUN, ' if DRY_RUN else ''}{sent} draft(s)")


def pull_latest():
    """Pick up edits you made to quotes.txt / reply_targets.txt while the job is running."""
    import subprocess
    try:
        subprocess.run(["git", "pull", "--rebase", "--autostash", "-q"], timeout=60, check=False,
                       capture_output=True)
    except Exception as e:
        print("git pull skipped:", e)


def run_loop():
    end = time.time() + LOOP_MINUTES * 60
    first = True
    while True:
        if not first:
            pull_latest()
        first = False
        try:
            main()
        except Exception as e:
            print("run error:", e)
        if time.time() + LOOP_INTERVAL_MIN * 60 > end:
            break
        time.sleep(LOOP_INTERVAL_MIN * 60)


if __name__ == "__main__":
    import sys
    if "--check" in sys.argv:
        for label, url in FEEDS + VIDEO_FEEDS:
            d = feedparser.parse(url)
            print(("OK   " if d.entries else "FAIL ") + label, len(d.entries))
    elif "--test-notify" in sys.argv:
        ok = deliver("✅ Connection works. Drafts will appear here.", [], title="Test")
        print(f"channel={CHANNEL}:", "sent" if ok else "failed")
        ai = gemini_json('Reply with JSON {"ok": true}', "ping")
        print("gemini:", f"works (model {LAST_MODEL[0]})" if ai else "NOT working (check GEMINI_API_KEY)")
    elif LOOP_MINUTES > 0:
        run_loop()
    else:
        main()
